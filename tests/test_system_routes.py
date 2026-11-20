"""系统路由（server/routers/system.py）—— 首页/设置页/自检页的数据来源。

这个文件里大部分接口是**只读且不联网**的，是断网时唯一还能打开的页面；
唯一的例外是 `/check` 和 `/wx/outbound-ip`，它们会真的打外网，所以拆得很清楚。
这里钉住四件事：

1. `/config` 绝不回显密钥明文（只回"是否配置"），否则截图/日志就泄了；
2. 只读接口在数据源缺文件、账号 id 不存在时**仍要返回 200** ——
   设置页崩掉用户就没法修配置，等于把自己锁在门外；
3. `/check` 在没配凭证时**不发起任何联网请求**；
4. 出口 IP 接口是辅助功能，联网失败也必须 200。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings
from server.main import create_app


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(settings, "api_token", "")  # 本机免登录
    return TestClient(create_app())


# ---------------------------------------------------------------- 免登录辅助

def test_health_reports_frontend_and_auth(client, monkeypatch):
    d = client.get("/api/health").json()
    assert d["ok"] is True
    assert isinstance(d["version"], str) and d["version"]
    assert set(d) >= {"version", "frontend_built", "auth_required"}
    monkeypatch.setattr(settings, "api_token", "tok")
    assert client.get("/api/health").json()["auth_required"] is True


# ---------------------------------------------------------------- /stats

def test_stats_keys_and_types(client):
    """前端按字段名取数，少一个就是一块空白卡片。"""
    d = client.get("/api/stats").json()
    for k in ("candidates", "swapped", "pending", "total_articles", "rewritten",
              "drafted", "failed", "picked", "tokens", "cost", "quota_used",
              "quota_cap", "drafted_today", "scope", "account_id"):
        assert k in d, k
    assert d["candidates"] >= 0, "候选数不能是负数"
    assert isinstance(d["quota_cap"], int)
    assert d["cost"].startswith("≈¥")
    assert d["scope"] in ("global", "account")


def test_stats_unknown_account_falls_back_to_default(client):
    """不存在的 account_id 不能 500 —— 账号被删后前端还缓存着旧 id。"""
    r = client.get("/api/stats?account_id=999999")
    assert r.status_code == 200
    assert r.json()["account_id"] == 999999


def test_stats_negative_account_rejected(client):
    assert client.get("/api/stats?account_id=-1").status_code == 422


def test_stats_delegates_to_db(client, monkeypatch):
    """聚合口径来自 db 层，路由只做拼装 —— 钉住它没被改成全表扫。"""
    from server.routers import system as sysmod

    calls: list[object] = []
    monkeypatch.setattr(sysmod.db, "stats",
                        lambda: {"rewritten": 7, "drafted": 3, "failed": 1,
                                 "picked": 2, "tokens": 1_000_000})
    monkeypatch.setattr(sysmod.db, "processed_ids",
                        lambda acct: calls.append(acct) or set())
    monkeypatch.setattr(sysmod.db, "advanced_today", lambda acct: 4)
    monkeypatch.setattr(sysmod.db, "drafted_today", lambda acct: 5)
    monkeypatch.setattr(sysmod, "redian_source",
                        type("R", (), {"counts": staticmethod(
                            lambda days=90: {"swapped": 100, "pending": 9, "total": 109})}))
    d = client.get("/api/stats").json()
    assert d["candidates"] == 100
    assert d["rewritten"] == 7 and d["drafted"] == 3
    assert d["tokens"] == 1_000_000
    assert d["quota_used"] == 4 and d["drafted_today"] == 5
    assert calls == [None], "未指定账号且非按号进度时, 应该按全局(nil)算已处理"


# ---------------------------------------------------------------- /quota

def test_quota_items_and_facts(client):
    d = client.get("/api/quota").json()
    assert {i["key"] for i in d["items"]} == {"fetch", "image", "wx_api", "llm"}
    for it in d["items"]:
        assert {"call", "cache", "fail"} <= set(it)
    assert d["wx"]["draft_limit"] > 0
    assert d["wx"]["material_limit"] == 5000
    assert any("不消耗公众号接口额度" in f for f in d["facts"])


def test_quota_is_offline(client, monkeypatch):
    """额度页必须离线可用 —— 调用外部计量服务或在网上查数的改动要在这里炸。"""
    import requests

    def forbid(*a, **kw):
        raise AssertionError("/api/quota 不该联网")

    monkeypatch.setattr(requests, "get", forbid)
    monkeypatch.setattr(requests, "post", forbid)
    assert client.get("/api/quota").status_code == 200


# ---------------------------------------------------------------- /config

def test_config_never_returns_secrets(client, monkeypatch):
    monkeypatch.setattr(settings, "wx_appid", "wxABCDEF1234567890")
    monkeypatch.setattr(settings, "wx_appsecret", "SECRET-XYZ-42")
    monkeypatch.setattr(settings, "llm_api_key", "sk-leak-me-please")
    body = client.get("/api/config").text
    for leak in ("SECRET-XYZ-42", "sk-leak-me-please", "wxABCDEF1234567890"):
        assert leak not in body, f"{leak} 泄漏到 /config 响应里"
    d = client.get("/api/config").json()
    assert d["llm"]["api_key_set"] is True
    assert d["wx"]["secret_set"] is True
    assert d["wx"]["appid_tail"] == "7890", "只允许露后 4 位用于核对"


def test_config_sections_present(client):
    d = client.get("/api/config").json()
    for sec in ("llm", "wx", "multi_account", "nurture", "agent", "paths",
                "server", "usage", "scope"):
        assert sec in d, sec
    for k in ("daily_quota", "cooldown_days", "demand_days", "pass_line",
              "hold_line", "pool"):
        assert k in d["agent"], k
    assert d["paths"]["db"] and d["paths"]["outputs"]


def test_config_is_offline(client, monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("/api/config 不该联网")))
    assert client.get("/api/config").status_code == 200


def test_config_unknown_account_falls_back(client):
    r = client.get("/api/config?account_id=999999")
    assert r.status_code == 200


# ---------------------------------------------------------------- /check

def test_check_without_credentials_makes_no_network_call(client, monkeypatch):
    """没配 AppID/Secret 时 /check 只读本地, 一次网络都不该发。"""
    import requests

    monkeypatch.setattr(settings, "wx_appid", "")
    monkeypatch.setattr(settings, "wx_appsecret", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("未配凭证时 /check 不该联网")))
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("未配凭证时 /check 不该联网")))
    d = client.post("/api/check").json()
    assert set(d) >= {"redian", "llm", "wx"}
    assert d["llm"]["ok"] is False
    assert d["wx"]["ok"] is False


def test_check_reports_redian_missing_without_crashing(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "redian_db", str(tmp_path / "nope.db"))
    d = client.post("/api/check").json()
    assert d["redian"]["ok"] is False
    assert "不存在" in d["redian"]["message"]


def test_check_llm_ok_does_not_call_out(client, monkeypatch):
    """llm 那段只看 key 在不在, 不该真的发一次请求烧钱。"""
    import requests

    monkeypatch.setattr(settings, "llm_api_key", "sk-present")
    monkeypatch.setattr(settings, "wx_appid", "")
    monkeypatch.setattr(settings, "wx_appsecret", "")
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("自检不该真的调 LLM")))
    d = client.post("/api/check").json()
    assert d["llm"]["ok"] is True
    assert settings.llm_model in d["llm"]["message"]


# ---------------------------------------------------------------- 出口 IP

def test_outbound_ip_survives_offline(client, monkeypatch):
    """查 IP 失败不能让设置页崩 —— 它只是配白名单的辅助信息。"""
    from publishers import wechat_draft

    monkeypatch.setattr(wechat_draft, "outbound_ips", lambda timeout=6.0: {
        "ipv4": "", "ipv6": "", "ips": [], "by_source": {"a": ""},
        "consistent": False, "hint": "全部源都取不到, 可能没网"})
    r = client.get("/api/wx/outbound-ip")
    assert r.status_code == 200
    d = r.json()
    assert d["ips"] == []
    assert "多 IP" in d["multi_account_note"]


def test_outbound_ip_passthrough(client, monkeypatch):
    from publishers import wechat_draft

    monkeypatch.setattr(wechat_draft, "outbound_ips", lambda timeout=6.0: {
        "ipv4": "1.2.3.4", "ipv6": "", "ips": ["1.2.3.4"],
        "by_source": {"x": "1.2.3.4"}, "consistent": True, "hint": ""})
    d = client.get("/api/wx/outbound-ip").json()
    assert d["ips"] == ["1.2.3.4"] and d["consistent"] is True


# ---------------------------------------------------------------- 数据源体检

def test_source_health_bounds(client):
    assert client.get("/api/source/health?days=0").status_code == 422
    assert client.get("/api/source/health?days=91").status_code == 422
    assert client.get("/api/source/health?days=7").status_code == 200


def test_source_health_shape(client, monkeypatch):
    from sources import extra

    monkeypatch.setattr(extra, "health", lambda: [
        {"key": "x", "label": "外部源", "db": "d", "ok": True, "rows": 3, "error": ""}])
    d = client.get("/api/source/health?days=7").json()
    assert d["extra"][0]["rows"] == 3
    for k in ("ok", "rows"):
        assert k in d["extra"][0]


def test_source_health_extra_failure_is_contained(client, monkeypatch):
    """第二数据源炸了不能拖垮整个体检页。"""
    from sources import extra

    def boom():
        raise RuntimeError("db locked")

    monkeypatch.setattr(extra, "health", boom)
    d = client.get("/api/source/health?days=7").json()
    assert d["extra"][0]["ok"] is False
    assert "db locked" in d["extra"][0]["error"]
