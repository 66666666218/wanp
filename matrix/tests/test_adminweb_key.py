# -*- coding: utf-8 -*-
"""服务商网页后台的 AI key 板块(2026-12-03)。

复用 /adminweb 已有的登录会话 + CSRF + 限流,不另起鉴权:
  - 未登录访问 /adminweb 只看到登录页,不发 key
  - 登录后签发 AI key,key 明文一次性展示,库里落 wpk_ 行
  - 列表能看到 key 和额度,停用后状态变 revoked
  - CSRF 不对时签发/停用都拒绝

★ 绝不碰生产 licenses.db:先设 LICENSE_DB 到 tmp 再 import。
"""
from __future__ import annotations

import importlib
import re
import sys

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def srv(monkeypatch, tmp_path):
    monkeypatch.setenv("LICENSE_DB", str(tmp_path / "licenses.db"))
    monkeypatch.setenv("LICENSE_ADMIN_KEY", "adm-web-test")
    sys.modules.pop("license_server.app", None)
    mod = importlib.import_module("license_server.app")
    client = TestClient(mod.app)
    yield mod, client
    sys.modules.pop("license_server.app", None)


def _login(srv):
    mod, c = srv
    r = c.post("/adminweb/login", data={"key": "adm-web-test"},
               follow_redirects=False)
    assert r.status_code in (200, 302), r.text
    return mod, c


def _csrf(html: str) -> str:
    m = re.search(r'name=csrf value="([^"]+)"', html)
    assert m, "后台页面里应有 csrf 隐藏字段"
    return m.group(1)


def test_dashboard_has_ai_key_panel(srv):
    mod, c = _login(srv)
    r = c.get("/adminweb")
    assert r.status_code == 200, r.text
    assert "发 AI key" in r.text and "/adminweb/key/issue" in r.text
    assert "_aw_key_table" not in r.text  # 只渲染结果,不漏函数名
    assert "LLM_KEY=wpk_" in r.text       # 客户用法写在页面上


def test_login_required_for_key_actions(srv):
    _, c = srv
    r = c.post("/adminweb/key/issue",
               data={"n": 1, "quota": 100, "days": 30})
    assert r.status_code in (200, 401)
    assert "管理后台登录" in r.text
    assert "wpk_" not in r.text


def test_web_issue_list_revoke(srv):
    mod, c = _login(srv)
    csrf = _csrf(c.get("/adminweb").text)

    r = c.post("/adminweb/key/issue", data={
        "csrf": csrf, "n": 2, "quota": 1000000, "days": 30,
        "note": "网页发的客户"})
    assert r.status_code == 200, r.text
    assert "发 AI key 成功" in r.text
    keys = re.findall(r"wpk_[A-Za-z0-9_\-]+", r.text)
    assert len(set(keys)) == 2, keys

    page = c.get("/adminweb").text
    for k in keys:
        assert k in page, f"列表里应有 {k}"
    assert "网页发的客户" in page
    assert "1,000,000" in page or "1000000" in page

    csrf = _csrf(page)
    r = c.post("/adminweb/key/revoke",
               data={"csrf": csrf, "key": keys[0]})
    assert r.status_code == 200 and "已停用" in r.text, r.text
    page = c.get("/adminweb").text
    assert "已停用" in page and keys[0] in page

    # 库里状态确实变了(不是只改页面)
    with mod._db() as conn:
        row = conn.execute("SELECT status FROM api_keys WHERE key=?",
                           (keys[0],)).fetchone()
    assert row["status"] == "revoked"


def test_csrf_blocks_key_actions(srv):
    mod, c = _login(srv)
    r = c.post("/adminweb/key/issue",
               data={"csrf": "wrong", "n": 1, "quota": 100, "days": 30})
    assert r.status_code == 400 and "页面已过期" in r.text, r.text
    with mod._db() as conn:
        n = conn.execute("SELECT count(*) FROM api_keys").fetchone()[0]
    assert n == 0, "CSRF 不对时不许落库"


def test_web_issued_key_works_with_bearer(srv):
    """网页发的 key 能被 /llm/chat/completions 接受(完整闭环)。"""
    mod, c = _login(srv)
    csrf = _csrf(c.get("/adminweb").text)
    r = c.post("/adminweb/key/issue", data={
        "csrf": csrf, "n": 1, "quota": 500, "days": 30})
    key = re.search(r"wpk_[A-Za-z0-9_\-]+", r.text).group(0)

    r = c.post("/llm/chat/completions",
               headers={"Authorization": f"Bearer {key}"},
               json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    with mod._db() as conn:
        used = conn.execute("SELECT used FROM api_keys WHERE key=?",
                            (key,)).fetchone()["used"]
    assert used > 0, "网页发的 key 调用后应扣额度"
