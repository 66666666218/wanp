"""云端卡密心跳调度器。

它是 `LICENSE_ENFORCE=1` 安装版里**唯一**会周期联网的组件，写错的两个后果都很贵：
  - 该启动时没启动 → 卡密被吊销/过期后客户端仍以为自己有效，继续用云端 AI；
  - 失败时每轮都打日志 → 网络断了以后日志每分钟涨一条，30 天保留期照样撑爆。
所以这里钉住：开关判定、失败只记一次、恢复时报一次、循环能被 stop 叫停。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings
from core import cloud_license
from server import cloud_license_scheduler as mod
from server.cloud_license_scheduler import CloudLicenseScheduler


@pytest.fixture()
def logs(monkeypatch):
    """收集调度器自己的日志，同时确保不落盘、不挤控制台。"""
    lines: list[str] = []
    monkeypatch.setattr(mod, "_log", lines.append)
    return lines


@pytest.fixture()
def enforce(monkeypatch):
    monkeypatch.setattr(settings, "license_enforce", True)
    monkeypatch.setattr(settings, "llm_via_license_server", False)
    monkeypatch.setattr(settings, "license_heartbeat_min", 10)


def _ok_status() -> cloud_license.CloudStatus:
    return cloud_license.CloudStatus(
        active=True, valid=True, expires_at="2027-01-01 00:00:00", days_left=41.0)


def test_enabled_when_either_switch_on(monkeypatch):
    monkeypatch.setattr(settings, "license_enforce", False)
    monkeypatch.setattr(settings, "llm_via_license_server", False)
    assert CloudLicenseScheduler().enabled() is False
    monkeypatch.setattr(settings, "license_enforce", True)
    assert CloudLicenseScheduler().enabled() is True
    monkeypatch.setattr(settings, "license_enforce", False)
    monkeypatch.setattr(settings, "llm_via_license_server", True)
    assert CloudLicenseScheduler().enabled() is True


def test_start_is_noop_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "license_enforce", False)
    monkeypatch.setattr(settings, "llm_via_license_server", False)
    sch = CloudLicenseScheduler()
    sch.start()
    assert sch.status()["running"] is False
    assert sch._thread is None


def test_run_once_success_updates_last_ok(logs, monkeypatch):
    monkeypatch.setattr(cloud_license, "heartbeat", _ok_status)
    sch = CloudLicenseScheduler()
    out = sch.run_once()
    assert out == {"ok": True, "expires_at": "2027-01-01 00:00:00", "days_left": 41.0}
    assert sch._last_ok > 0 and sch._last_try > 0
    assert logs == []


def test_network_failure_is_logged_only_once(logs, monkeypatch):
    """断网时每分钟一条日志会撑爆保留期 —— 同一原因只报第一次。"""
    def boom():
        raise cloud_license.CloudLicenseError("连接授权服务器失败: timed out")

    monkeypatch.setattr(cloud_license, "heartbeat", boom)
    sch = CloudLicenseScheduler()
    for _ in range(3):
        out = sch.run_once()
        assert out == {"ok": False, "reason": "连接授权服务器失败: timed out"}
    assert len(logs) == 1, f"同一失败原因只该记一次, 实际 {len(logs)} 次"
    assert "云端卡密心跳失败" in logs[0]


def test_invalid_status_is_reported(logs, monkeypatch):
    """服务端明确说"无效"(吊销/过期)时走的是另一条分支, 不抛异常。"""
    monkeypatch.setattr(
        cloud_license, "heartbeat",
        lambda: cloud_license.CloudStatus(active=True, valid=False, reason="卡密已过期"))
    sch = CloudLicenseScheduler()
    out = sch.run_once()
    assert out == {"ok": False, "reason": "卡密已过期"}
    assert sch._last_ok == 0, "无效状态下不该更新 last_ok"
    assert len(logs) == 1 and "云端卡密不可用" in logs[0]


def test_recovery_clears_reason_and_logs_once(logs, monkeypatch):
    monkeypatch.setattr(
        cloud_license, "heartbeat",
        lambda: cloud_license.CloudStatus(active=True, valid=False, reason="卡密已过期"))
    sch = CloudLicenseScheduler()
    sch.run_once()
    monkeypatch.setattr(cloud_license, "heartbeat", _ok_status)
    assert sch.run_once()["ok"] is True
    assert sch._last_reason == ""
    assert any("已恢复" in x for x in logs)
    # 再成功一次不该重复报"已恢复"
    assert sch.run_once()["ok"] is True
    assert sum("已恢复" in x for x in logs) == 1


def test_reason_change_is_logged_again(logs, monkeypatch):
    reasons = iter(["卡密已过期", "机器码不匹配"])

    def changing():
        return cloud_license.CloudStatus(active=True, valid=False, reason=next(reasons))

    monkeypatch.setattr(cloud_license, "heartbeat", changing)
    sch = CloudLicenseScheduler()
    sch.run_once()
    sch.run_once()
    assert len(logs) == 2, "原因变了要重新报, 否则用户看到的是过时信息"


def test_status_shape(monkeypatch):
    monkeypatch.setattr(settings, "license_enforce", True)
    monkeypatch.setattr(settings, "license_heartbeat_min", 7)
    sch = CloudLicenseScheduler()
    st = sch.status()
    assert set(st) == {"enabled", "running", "last_try", "last_ok",
                       "last_error", "interval_min"}
    assert st["enabled"] is True and st["running"] is False
    assert st["interval_min"] == 7


def test_start_and_stop_thread(monkeypatch, enforce):
    """start() 要真的起线程, stop() 必须能把 15 秒的首次等待打断。"""
    monkeypatch.setattr(cloud_license, "heartbeat", _ok_status)
    sch = CloudLicenseScheduler()
    sch.start()
    assert sch.status()["running"] is True
    # 重复 start 不该再起一个线程
    first = sch._thread
    sch.start()
    assert sch._thread is first
    sch.stop()
    assert sch.status()["running"] is False
    assert sch._thread is None
