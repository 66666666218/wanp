# -*- coding: utf-8 -*-
"""独立 AI key(2026-12-03):只买 AI 额度的客户,不占软件卡。

两半都要验:
  1. 服务端 api_keys 与 `wpk_` Bearer —— 签发/鉴权/额度/禁用/过期,
     并且**老路径 `卡密|机器码` 完全不受影响**;
  2. 客户端 llm_credentials() —— 填了 LLM_KEY 就优先用它,没填走老路径。

★ 测试绝不碰生产 licenses.db:先设 LICENSE_DB 到 tmp 再 import 模块。
"""
from __future__ import annotations

import importlib
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ADMIN = {"X-Admin-Key": "adm-test"}
BODY = {"messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def srv(monkeypatch, tmp_path):
    monkeypatch.setenv("LICENSE_DB", str(tmp_path / "licenses.db"))
    monkeypatch.setenv("LICENSE_ADMIN_KEY", "adm-test")
    monkeypatch.setenv("LICENSE_LLM_URL", "https://upstream.example/v1")
    monkeypatch.setenv("LICENSE_LLM_KEY", "upstream-secret")
    sys.modules.pop("license_server.app", None)
    mod = importlib.import_module("license_server.app")
    # 不真打上游:固定回 100 tokens,便于验证计量
    monkeypatch.setattr(
        mod, "_llm_forward",
        lambda up, body: (200, b'{"choices":[],"usage":{"total_tokens":100}}'))
    client = TestClient(mod.app)
    yield mod, client
    sys.modules.pop("license_server.app", None)


def test_issue_list_revoke_key(srv):
    _, c = srv
    r = c.post("/admin/key/issue", headers=ADMIN,
               json={"n": 2, "quota": 1000, "days": 30, "note": "AI客户A"})
    assert r.status_code == 200, r.text
    keys = r.json()["keys"]
    assert len(keys) == 2 and all(k.startswith("wpk_") for k in keys)
    assert r.json()["quota"] == 1000 and r.json()["expires_at"]

    rows = c.get("/admin/key/list", headers=ADMIN).json()["keys"]
    assert {x["key"] for x in rows} == set(keys)
    assert all(x["status"] == "active" and x["quota"] == 1000 for x in rows)

    assert c.post("/admin/key/revoke", headers=ADMIN,
                  json={"key": keys[0]}).json()["revoked"] is True
    rows = c.get("/admin/key/list", headers=ADMIN).json()["keys"]
    assert [x["status"] for x in rows if x["key"] == keys[0]] == ["revoked"]
    assert [x["status"] for x in rows if x["key"] == keys[1]] == ["active"]


def test_key_needs_no_machine_code_and_meters_usage(srv):
    mod, c = srv
    key = c.post("/admin/key/issue", headers=ADMIN,
                 json={"quota": 1000, "note": "AI客户"}).json()["keys"][0]
    r = c.post("/llm/chat/completions", headers={"Authorization": f"Bearer {key}"},
               json=BODY)
    assert r.status_code == 200, r.text
    assert r.headers["X-LLM-Quota"] == "1000"
    assert r.headers["X-LLM-Used"] == "100"
    with mod._db() as conn:
        row = conn.execute("SELECT used,period FROM api_keys WHERE key=?",
                           (key,)).fetchone()
    assert row["used"] == 100 and row["period"] == mod._now()[:7]
    # 审计落在 events,卡密列记的是独立 key
    with mod._db() as conn:
        ev = conn.execute("SELECT kind FROM events WHERE card_key=?", (key,)).fetchone()
    assert ev["kind"] == "llm_key"


def test_key_denied_when_missing_revoked_or_expired(srv):
    mod, c = srv
    r = c.post("/llm/chat/completions",
               headers={"Authorization": "Bearer wpk_notexist"}, json=BODY)
    assert r.status_code == 403 and "不存在" in r.text

    key = c.post("/admin/key/issue", headers=ADMIN, json={}).json()["keys"][0]
    c.post("/admin/key/revoke", headers=ADMIN, json={"key": key})
    r = c.post("/llm/chat/completions", headers={"Authorization": key}, json=BODY)
    assert r.status_code == 403 and "被禁用" in r.text

    key2 = c.post("/admin/key/issue", headers=ADMIN, json={}).json()["keys"][0]
    with mod._lock, mod._db() as conn:
        conn.execute("UPDATE api_keys SET expires_at='2020-01-01 00:00:00'"
                     " WHERE key=?", (key2,))
    r = c.post("/llm/chat/completions", headers={"Authorization": key2}, json=BODY)
    assert r.status_code == 403 and "已过期" in r.text


def test_key_quota_exhausted(srv):
    mod, c = srv
    key = c.post("/admin/key/issue", headers=ADMIN,
                 json={"quota": 50}).json()["keys"][0]
    with mod._lock, mod._db() as conn:
        conn.execute("UPDATE api_keys SET used=50,period=? WHERE key=?",
                     (mod._now()[:7], key))
    r = c.post("/llm/chat/completions", headers={"Authorization": key}, json=BODY)
    assert r.status_code == 429 and "额度已用完" in r.text
    assert r.headers["X-LLM-Quota"] == "50"


def test_legacy_card_path_untouched(srv):
    """老客户仍用 `卡密|机器码`,不查 api_keys,也不改用新表计量。"""
    mod, c = srv
    card = mod._issue_cards("matrix", 1, 30, "老客户", llm_quota=1000)[0]
    mc = "MC-LEGACY"
    act = c.post("/activate", json={"card_key": card, "machine_code": mc,
                                    "product": "matrix"})
    assert act.status_code == 200, act.text
    r = c.post("/llm/chat/completions",
               headers={"Authorization": f"Bearer {card}|{mc}"}, json=BODY)
    assert r.status_code == 200, r.text
    with mod._db() as conn:
        row = conn.execute("SELECT llm_used FROM cards WHERE key=?", (card,)).fetchone()
    assert row["llm_used"] == 100


def test_client_prefers_llm_key(monkeypatch):
    from app.infra import license as lic

    st = SimpleNamespace(llm_via_license_server=True,
                         license_server_url="https://wanp.example",
                         llm_key="wpk_client_test")
    assert lic.llm_credentials(st) == ("https://wanp.example/llm",
                                       "wpk_client_test")

    # 没填 key → 老路径:卡密|机器码
    monkeypatch.setattr(lic, "_load", lambda: {"card_key": "CARD123"})
    monkeypatch.setattr(lic, "machine_code", lambda: "MC1")
    st2 = SimpleNamespace(llm_via_license_server=True,
                          license_server_url="https://wanp.example/",
                          llm_key="")
    assert lic.llm_credentials(st2) == ("https://wanp.example/llm",
                                        "CARD123|MC1")

    # 关掉云代理 → 返回 None,调用方回落自配 key
    st3 = SimpleNamespace(llm_via_license_server=False,
                          license_server_url="https://wanp.example",
                          llm_key="wpk_client_test")
    assert lic.llm_credentials(st3) is None
