"""mp 运营增强接口：标签、批量、防关联、代理导入/到期。"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from config.settings import settings
from core import db
from publishers import mp_session, mp_store
from publishers.mp_session import MPAccount
from server.main import create_app


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(mp_session, "_KEY", Fernet.generate_key())
    return TestClient(create_app())


def _add(name: str, bizuin: str, **kw) -> int:
    a = MPAccount(name=name, bizuin=bizuin, nickname=name, **kw)
    return mp_store.save(a)


def test_tags_and_filter(api):
    a = _add("A", "1")
    b = _add("B", "2")
    assert api.get("/api/mp/tags").json()["items"] == []

    r = api.post(f"/api/mp/accounts/{a}/tags", json={"tags": "项目A,重点"})
    assert r.status_code == 200, r.text
    assert r.json()["tags"] == "项目A,重点"

    items = api.get("/api/mp/accounts?tag=项目A").json()["items"]
    assert [x["id"] for x in items] == [a]

    r = api.post("/api/mp/accounts/bulk", json={
        "ids": [a, b], "add_tags": "矩阵1", "enabled": False,
    })
    assert r.json()["changed"] == 2
    for acct in mp_store.list_all():
        assert "矩阵1" in acct.tags
        assert not acct.enabled

    tags = {x["tag"] for x in api.get("/api/mp/tags").json()["items"]}
    assert {"项目A", "重点", "矩阵1"} <= tags


def test_isolation_api_finds_duplicates(api):
    profile = json.dumps({
        "viewport": {"width": 1920, "height": 1080},
        "hardware_concurrency": 8,
        "device_memory": 8,
        "canvas_noise": 3,
        "audio_noise": 0.0001,
        "webgl_renderer": "ANGLE",
        "geolocation": {"latitude": 31.2, "longitude": 121.4},
    }, ensure_ascii=False)
    _add("A", "1", fingerprint="fp", ua="ua", proxy="socks5://u:p@1.1.1.1:1",
         browser_profile=profile)
    _add("B", "2", fingerprint="fp", ua="ua", proxy="socks5://u:p@1.1.1.1:1",
         browser_profile=profile)
    res = api.get("/api/mp/isolation").json()
    assert res["summary"]["high"] == 2
    assert res["pairs"][0]["score"] >= 60


def test_proxy_import_and_expiry(api):
    r = api.post("/api/mp/proxies/import", json={
        "text": "上海,socks5://u:p@1.1.1.1:1080,项目A\nhttp://2.2.2.2:8080\nbad",
        "group": "",
    })
    body = r.json()
    assert body["created"] == 2
    assert body["skipped"] == 1
    assert body["errors"]

    items = api.get("/api/mp/proxies").json()["items"]
    assert len(items) == 2
    assert all("u:p" not in x["url"] for x in items)  # 掩码后不能泄露密码
    pid = items[0]["id"]

    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    r = api.patch(f"/api/mp/proxies/{pid}", json={
        "expires_on": tomorrow,
        "extract_url": "https://provider.example/extract?token=SECRET",
    })
    assert r.status_code == 200, r.text
    row = next(x for x in api.get("/api/mp/proxies").json()["items"] if x["id"] == pid)
    assert row["expires_on"] == tomorrow
    assert row["days_left"] == 1
    assert row["has_extract_url"] is True
    assert "SECRET" not in r.text
    assert "SECRET" not in api.get("/api/mp/proxies").text


def test_proxy_bad_expiry(api):
    api.post("/api/mp/proxies", json={"label": "A", "url": "socks5://1.1.1.1:1"})
    pid = api.get("/api/mp/proxies").json()["items"][0]["id"]
    r = api.patch(f"/api/mp/proxies/{pid}", json={"expires_on": "2026-13-99"})
    assert r.status_code == 400
