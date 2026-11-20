"""出稿引擎统一云端：发行版禁止切自配 Key，开发模式仍可切。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from config.settings import settings
from server.main import create_app
from server.routers import llm as llm_router


def _client(tmp_path, monkeypatch, enforce: bool) -> TestClient:
    monkeypatch.setattr(settings, "license_enforce", enforce)
    monkeypatch.setattr(settings, "llm_via_license_server", not enforce)
    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(llm_router, "HOME", str(tmp_path))
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    return TestClient(create_app())


def test_engine_locked_when_enforced(tmp_path, monkeypatch):
    api = _client(tmp_path, monkeypatch, enforce=True)
    body = api.get("/api/llm/engine").json()
    assert body["locked"] is True
    assert body["mode"] == "cloud"


def test_self_mode_rejected_when_enforced(tmp_path, monkeypatch):
    api = _client(tmp_path, monkeypatch, enforce=True)
    r = api.post("/api/llm/engine",
                 json={"mode": "self", "api_key": "sk-abc123456789"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert "云端" in body["error"]
    # 不能写 .env —— 否则用户一个请求就绕开了云端代理
    assert not (tmp_path / ".env").exists()


def test_self_mode_allowed_in_dev(tmp_path, monkeypatch):
    api = _client(tmp_path, monkeypatch, enforce=False)
    body = api.get("/api/llm/engine").json()
    assert body["locked"] is False

    r = api.post("/api/llm/engine",
                 json={"mode": "self", "api_key": "sk-abc123456789"})
    assert r.json()["ok"] is True
    assert (tmp_path / ".env").exists()
    assert "LLM_VIA_LICENSE_SERVER=0" in (tmp_path / ".env").read_text(encoding="utf-8")
