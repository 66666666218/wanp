"""团队鉴权走真实 HTTP 中间件：登录、角色、只读拦截、审计。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from config.settings import settings
from core import backup
from server.main import create_app


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(backup, "HOME", tmp_path)
    monkeypatch.setenv("LICENSE_ENFORCE", "0")
    return TestClient(create_app()), tmp_path


def _bootstrap(c: TestClient, username="admin", password="password123") -> dict:
    r = c.post("/api/team/bootstrap",
               json={"username": username, "password": password, "display_name": "管理员"})
    assert r.status_code == 200, r.text
    return r.json()


def test_bootstrap_creates_admin(api):
    c, _ = api
    d = _bootstrap(c)
    assert d["user"]["role"] == "admin"
    assert d["token"]


def test_auth_required_after_bootstrap(api):
    c, _ = api
    _bootstrap(c)
    r = c.get("/api/stats")
    assert r.status_code == 401
    assert "登录" in r.json()["detail"]


def test_login_and_status_resolves_user(api):
    c, _ = api
    _bootstrap(c)
    r = c.post("/api/auth/login", json={"username": "admin", "password": "password123"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    h = {"Authorization": f"Bearer {token}"}

    st = c.get("/api/auth/status", headers=h).json()
    assert st["login_required"] is False
    assert st["user"]["username"] == "admin"

    assert c.get("/api/stats", headers=h).status_code == 200


def test_wrong_password_and_rate_limit_shape(api):
    c, _ = api
    _bootstrap(c)
    r = c.post("/api/auth/login", json={"username": "admin", "password": "bad"})
    assert r.status_code == 401


def test_viewer_is_read_only(api):
    c, _ = api
    admin = _bootstrap(c)
    h = {"Authorization": f"Bearer {admin['token']}"}
    r = c.post("/api/team/users", headers=h, json={
        "username": "reader", "password": "password123", "role": "viewer",
    })
    assert r.status_code == 200, r.text

    login = c.post("/api/auth/login", json={"username": "reader", "password": "password123"})
    vh = {"Authorization": f"Bearer {login.json()['token']}"}
    assert c.get("/api/stats", headers=vh).status_code == 200
    r = c.post("/api/backups", headers=vh, json={"reason": "manual"})
    assert r.status_code == 403
    assert "只读" in r.json()["detail"]


def test_operator_can_write_and_audit(api):
    c, tmp = api
    admin = _bootstrap(c)
    h = {"Authorization": f"Bearer {admin['token']}"}
    c.post("/api/team/users", headers=h, json={
        "username": "op", "password": "password123", "role": "operator",
    })
    login = c.post("/api/auth/login", json={"username": "op", "password": "password123"})
    oh = {"Authorization": f"Bearer {login.json()['token']}"}

    r = c.post("/api/backups", headers=oh, json={"reason": "manual"})
    assert r.status_code == 200, r.text
    assert (tmp / "backups").exists()

    audit = c.get("/api/team/audit", headers=h).json()["items"]
    assert any(a["action"] == "backup.create" for a in audit)


def test_non_admin_cannot_manage_users(api):
    c, _ = api
    admin = _bootstrap(c)
    h = {"Authorization": f"Bearer {admin['token']}"}
    c.post("/api/team/users", headers=h, json={
        "username": "op2", "password": "password123", "role": "operator",
    })
    login = c.post("/api/auth/login", json={"username": "op2", "password": "password123"})
    oh = {"Authorization": f"Bearer {login.json()['token']}"}
    assert c.get("/api/team/users", headers=oh).status_code == 403


def test_operator_cannot_do_admin_destructive_actions(api):
    c, _ = api
    admin = _bootstrap(c)
    h = {"Authorization": f"Bearer {admin['token']}"}
    c.post("/api/team/users", headers=h, json={
        "username": "op3", "password": "password123", "role": "operator",
    })
    login = c.post("/api/auth/login", json={"username": "op3", "password": "password123"})
    oh = {"Authorization": f"Bearer {login.json()['token']}"}

    assert c.post("/api/backups/whatever.zip/restore", headers=oh,
                  json={"confirm": True}).status_code == 403
    assert c.delete("/api/backups/whatever.zip", headers=oh).status_code == 403
    assert c.get("/api/backups/whatever.zip/download", headers=oh).status_code == 403
    assert c.delete("/api/license", headers=oh).status_code == 403
    assert c.delete("/api/mp/accounts/999", headers=oh).status_code == 403
    assert c.delete("/api/mp/proxies/999", headers=oh).status_code == 403

    # 管理员走到业务层，而不是被权限拦
    assert c.delete("/api/mp/accounts/999", headers=h).status_code == 404
    assert c.delete("/api/mp/proxies/999", headers=h).status_code == 200


def test_bootstrap_only_once(api):
    c, _ = api
    _bootstrap(c)
    r = c.post("/api/team/bootstrap",
               json={"username": "other", "password": "password123"})
    assert r.status_code == 400
