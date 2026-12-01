"""走 FastAPI 中间件的开关接口（安装版卡密闸门 + 鉴权）。

★ 单测 `test_switches.py` 直接调函数，绕过了 `server/main.py::_license_block`：
  POST /api/switches 会授权本机到点真的发表，安装版（`LICENSE_ENFORCE=1`）
  没有有效卡密时必须 403 —— 这条只能从 HTTP 层验。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from config.settings import settings
from server import main as server_main
from server.routers import switches as switches_router


def _client(tmp_path, monkeypatch, *, enforce: bool, token: str = "") -> TestClient:
    monkeypatch.setattr(settings, "api_token", token)
    monkeypatch.setattr(settings, "license_enforce", enforce)
    monkeypatch.setattr(switches_router, "HOME", tmp_path)
    return TestClient(server_main.create_app())


def test_switches_read_is_open(tmp_path, monkeypatch):
    api = _client(tmp_path, monkeypatch, enforce=False)
    r = api.get("/api/switches")
    assert r.status_code == 200
    body = r.json()
    # conftest 显式设 GENERATION_AUTO=0 做隔离，所以这里只验字段齐全、可读。
    assert set(body["switches"]) == {
        "wx_freepublish", "publish_mass", "merge", "nurture_publish", "generation"}
    assert set(body["threads"]) == {
        "generation", "publish", "merge", "nurture_publish"}


def test_write_blocked_without_license_when_enforced(tmp_path, monkeypatch):
    import core.cloud_license as cl

    class FakeStatus:
        valid = False
        reason = "未激活"

    monkeypatch.setattr(cl, "status", lambda refresh=False: FakeStatus())
    api = _client(tmp_path, monkeypatch, enforce=True)
    r = api.post("/api/switches", json={"wx_freepublish": True, "confirm": True})
    assert r.status_code == 403
    assert "卡密" in r.json()["detail"]
    # 被拦住时不能写任何配置
    assert not (tmp_path / ".env").exists()


def test_write_allowed_with_valid_license(tmp_path, monkeypatch):
    import core.cloud_license as cl

    class FakeStatus:
        valid = True
        reason = ""

    monkeypatch.setattr(cl, "status", lambda refresh=False: FakeStatus())
    api = _client(tmp_path, monkeypatch, enforce=True)
    r = api.post("/api/switches", json={"generation": True})
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_api_token_required_when_set(tmp_path, monkeypatch):
    api = _client(tmp_path, monkeypatch, enforce=False, token="s3cret")
    r = api.get("/api/switches")
    assert r.status_code == 401
    r = api.get("/api/switches", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200


def test_generation_run_gated_by_license(tmp_path, monkeypatch):
    import core.cloud_license as cl

    class FakeStatus:
        valid = False
        reason = "已过期"

    monkeypatch.setattr(cl, "status", lambda refresh=False: FakeStatus())
    api = _client(tmp_path, monkeypatch, enforce=True)
    r = api.post("/api/generation/run?force=true")
    assert r.status_code == 403

    r = api.get("/api/generation/status")
    assert r.status_code == 200, "只读状态不该被卡密闸门拦住"
