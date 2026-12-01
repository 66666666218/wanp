"""进程内「每日出稿」调度器（server/generation_scheduler.py）。

★ 它是安装版默认开启的唯一「会自动烧云端 LLM」的线程，写错的代价是双向的：
  - 该跑不跑 → 客户端当天没有稿，合并/发表/养号全部空转，闭环断掉；
  - 该停不停 → 同一天反复洗稿，token 白烧，还可能和 CLI cron 抢同一批候选。
这里钉住：开关与到点判定、当天只跑一轮（重启也不重跑）、与 CLI 抢锁时让路
不记账、多号聚合、单号异常不拖垮其它号。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings
from core import db
from server import generation_scheduler as mod
from server.generation_scheduler import GenerationScheduler


@pytest.fixture()
def state(tmp_path, monkeypatch):
    """把「上次跑完的本地日」挪到临时目录，绝不碰真实 data/。"""
    def _path() -> Path:
        return tmp_path / "generation_state.json"

    monkeypatch.setattr(db, "_gen_state_path", _path)
    return tmp_path


@pytest.fixture()
def wired(monkeypatch):
    """全离线接线：不洗稿、不投草稿、不写告警、不抢真实文件锁。"""
    from pipeline import scheduler as pipe_scheduler

    calls: list[dict] = []
    monkeypatch.setattr(settings, "generation_auto", True)
    monkeypatch.setattr(settings, "generation_at", "06:00")
    monkeypatch.setattr(settings, "auto_limit", 3)
    monkeypatch.setattr(settings, "auto_variants", 3)
    monkeypatch.setattr(settings, "auto_push", False)
    monkeypatch.setattr(mod, "_prep_once", lambda: None)
    monkeypatch.setattr(mod, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_log", lambda *a, **k: None)
    # ★ 绝不能碰真实 data/scheduler.lock：真服务正在跑，acquire_lock 会返回
    #   False 让本轮直接跳过，用例就成了假绿。
    monkeypatch.setattr(pipe_scheduler, "acquire_lock", lambda: True)
    monkeypatch.setattr(pipe_scheduler, "release_lock", lambda: None)
    monkeypatch.setattr(pipe_scheduler, "rotation_targets", lambda *a, **k: [6, 7])

    def fake_round(**kwargs):
        calls.append(kwargs)
        return 2

    monkeypatch.setattr(pipe_scheduler, "run_round", fake_round)
    return calls


def _tomorrow_noon() -> float:
    """今天 06:00 肯定已过；用它绕过 not_yet，专心测后续闸门。"""
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 23, 59, 0, 0, 0, -1))


# ---------------------------------------------------------------- 开关 / 到点
def test_disabled_skips_everything(monkeypatch, state):
    monkeypatch.setattr(settings, "generation_auto", False)
    res = GenerationScheduler().run_once()
    assert res["ok"] is True
    assert res["skipped"] == "disabled"
    assert res["results"] == []


def test_not_yet_before_generation_at(monkeypatch, state):
    monkeypatch.setattr(settings, "generation_auto", True)
    monkeypatch.setattr(settings, "generation_at", "23:59")
    monkeypatch.setattr(settings, "generation_scan_sec", 300)
    # 把「现在」挪到 00:01，一定早于 23:59
    now = time.localtime()
    just_after_midnight = time.mktime(
        (now.tm_year, now.tm_mon, now.tm_mday, 0, 1, 0, 0, 0, -1))
    monkeypatch.setattr(mod.time, "time", lambda: just_after_midnight)
    res = GenerationScheduler().run_once()
    assert res["skipped"] == "not_yet"
    assert res["generation_at"] == "23:59"


def test_parse_hhmm_falls_back_on_garbage(monkeypatch):
    monkeypatch.setattr(settings, "generation_at", "25:99")
    assert mod.generation_at() == (6, 0)
    monkeypatch.setattr(settings, "generation_at", "")
    assert mod.generation_at() == (6, 0)
    monkeypatch.setattr(settings, "generation_at", "7:5")
    assert mod.generation_at() == (7, 5)


def test_default_is_enabled(monkeypatch):
    """安装版要闭环：没配 GENERATION_AUTO 时缺省必须是「开」。

    ★ conftest 为隔离显式设了 GENERATION_AUTO=0，所以这里临时删掉环境变量
      再跑字段的 default_factory，否则测到的永远是 conftest 的 0。
    """
    from config import settings as settings_mod

    monkeypatch.delenv("GENERATION_AUTO", raising=False)
    default_fn = settings_mod.Settings.__dataclass_fields__["generation_auto"].default_factory
    assert default_fn() is True


# ---------------------------------------------------------------- 幂等
def test_runs_one_round_per_account(wired, state):
    sch = GenerationScheduler()
    sch.run_once()
    assert [c["account_id"] for c in wired] == [6, 7]
    assert wired[0]["days"] == 2
    assert wired[0]["limit"] == 3
    assert wired[0]["push"] is False
    assert wired[0]["agent"] is True
    assert sch.status()["last_result"]["tasks"] == 4
    assert sch.status()["last_result"]["targets"] == 2


def test_done_today_is_idempotent_across_restart(wired, state):
    """进程重启后同一天不能再跑一轮 —— 当天已跑写在库旁的 JSON 里。"""
    day = time.strftime("%Y-%m-%d", time.localtime())
    db.set_generation_last_day(day)
    n_calls = len(wired)
    res = GenerationScheduler().run_once()
    assert res["skipped"] == "done_today"
    assert res["day"] == day
    assert len(wired) == n_calls


def test_records_day_only_after_success(wired, state):
    day = time.strftime("%Y-%m-%d", time.localtime())
    GenerationScheduler().run_once()
    assert db.generation_last_day() == day


def test_force_ignores_done_today(wired, state):
    day = time.strftime("%Y-%m-%d", time.localtime())
    db.set_generation_last_day(day)
    res = GenerationScheduler().run_once(force=True)
    assert res.get("skipped") is None
    assert res["ok"] is True
    assert len(wired) == 2


# ---------------------------------------------------------------- 与 CLI 抢锁
def test_cli_lock_lets_cli_run_and_does_not_mark_day(wired, state, monkeypatch):
    """CLI 常驻 cron 正在跑 → 本线程让路，且**不能**记当天已完成。"""
    from pipeline import scheduler as pipe_scheduler

    monkeypatch.setattr(pipe_scheduler, "acquire_lock", lambda: False)
    monkeypatch.setattr(pipe_scheduler, "release_lock", lambda: None)
    res = GenerationScheduler().run_once()
    assert res["ok"] is False
    assert res["skipped"] == "cli_lock"
    assert db.generation_last_day() == ""
    assert wired == []


# ---------------------------------------------------------------- 容错
def test_one_account_failure_does_not_abort_others(wired, state, monkeypatch):
    from pipeline import scheduler as pipe_scheduler

    def flaky(**kwargs):
        wired.append(kwargs)
        if kwargs["account_id"] == 6:
            raise RuntimeError("号 6 网络炸了")
        return 1

    monkeypatch.setattr(pipe_scheduler, "run_round", flaky)
    res = GenerationScheduler().run_once()
    assert res["ok"] is True
    rows = res["results"]
    assert rows[0]["ok"] is False and "号 6" in rows[0]["error"]
    assert rows[1]["ok"] is True and rows[1]["tasks"] == 1
    # 单号失败不阻止记账：整体这轮算跑过了，否则重启后会无限重试
    assert db.generation_last_day() != ""


def test_release_lock_on_exception(wired, state, monkeypatch):
    """run_round 抛异常时也必须释放 pipeline 锁，否则 CLI cron 永远拿不到。"""
    from pipeline import scheduler as pipe_scheduler

    released: list[bool] = []
    monkeypatch.setattr(pipe_scheduler, "release_lock", lambda: released.append(True))

    def boom(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(pipe_scheduler, "run_round", boom)
    GenerationScheduler().run_once()
    assert released == [True]


def test_no_targets_marks_day_and_skips_notify(wired, state, monkeypatch, tmp_path):
    from pipeline import scheduler as pipe_scheduler

    monkeypatch.setattr(pipe_scheduler, "rotation_targets", lambda *a, **k: [])
    notified: list[tuple] = []
    monkeypatch.setattr(mod, "_notify", lambda *a, **k: notified.append(a))
    res = GenerationScheduler().run_once()
    assert res["targets"] == 0
    assert notified, "没有可用号时要提示用户去扫码"
    assert db.generation_last_day() != ""


# ---------------------------------------------------------------- 状态 / 生命周期
def test_status_reports_config(monkeypatch):
    monkeypatch.setattr(settings, "generation_auto", True)
    monkeypatch.setattr(settings, "generation_at", "06:30")
    monkeypatch.setattr(settings, "auto_limit", 5)
    monkeypatch.setattr(settings, "auto_variants", 2)
    monkeypatch.setattr(settings, "auto_push", True)
    st = GenerationScheduler().status()
    assert st["enabled"] is True
    assert st["generation_at"] == "06:30"
    assert st["limit"] == 5
    assert st["variants"] == 2
    assert st["push"] is True
    assert st["all_accounts"] is True
    assert st["thread_alive"] is False
    assert "06:30" in st["note"]


def test_start_noop_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "generation_auto", False)
    sch = GenerationScheduler()
    assert sch.start() is False
    assert sch._thread is None


def test_start_and_stop_thread(monkeypatch):
    """start() 真的起线程（但用一个永不满足的到点时间，避免真的洗稿）。"""
    monkeypatch.setattr(settings, "generation_auto", True)
    monkeypatch.setattr(settings, "generation_at", "00:00")
    monkeypatch.setattr(settings, "generation_scan_sec", 60)
    sch = GenerationScheduler()
    ran: list[int] = []
    monkeypatch.setattr(sch, "run_once",
                        lambda **k: ran.append(1) or {"ok": True, "skipped": "done_today"})
    assert sch.start() is True
    assert sch.status()["thread_alive"] is True
    sch.stop(timeout=2)
    assert sch.status()["thread_alive"] is False
    assert ran, "线程第一拍就该调 run_once"
