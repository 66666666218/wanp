"""云端卡密客户端：激活/心跳/签名校验/过期与换机。"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings
from core import cloud_license

CARD = "a" * 20


class _Resp:
    def __init__(self, status_code: int, data: dict):
        self.status_code = status_code
        self._data = data
        self.text = json.dumps(data)

    def json(self):
        return self._data


@pytest.fixture()
def cloud(tmp_path, monkeypatch):
    sk = Ed25519PrivateKey.generate()
    monkeypatch.setattr(cloud_license, "_pubkey", lambda: sk.public_key())
    monkeypatch.setattr(cloud_license, "_state_path", lambda: tmp_path / "cloud.json")
    monkeypatch.setattr(cloud_license, "_machine_code", lambda: "MC-TEST")
    monkeypatch.setattr(settings, "license_server_url", "https://fake.example")
    monkeypatch.setattr(settings, "license_product", "gzhzdfw")
    return sk


def _sign(sk, msg: str) -> str:
    return sk.sign(msg.encode()).hex()


def _fake_post(sk, expires: str):
    TS = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def post(url, json=None, timeout=0):
        card = (json or {}).get("card_key", "")
        mc = (json or {}).get("machine_code", "")
        if url.endswith("/activate"):
            return _Resp(200, {"expires_at": expires, "ts": TS,
                               "sig": _sign(sk, f"{card}|{mc}|{expires}|{TS}")})
        if url.endswith("/heartbeat"):
            return _Resp(200, {"ok": True, "expires_at": expires, "ts": TS,
                               "sig": _sign(sk, f"{card}|{mc}|{expires}|{TS}")})
        if url.endswith("/action_token"):
            action = (json or {}).get("action", "publish")
            return _Resp(200, {"ok": True, "ts": TS,
                               "sig": _sign(sk, f"action|{action}|{card}|{mc}|{TS}")})
        if url.endswith("/llm/generate"):
            return _Resp(200, {"content": '{"title":"T","digest":"D","sections":[]}',
                               "model": "m", "tokens": 7})
        if url.endswith("/data/candidates"):
            return _Resp(200, {"items": [{"article_id": 7, "title": "候选",
                                         "content": "正文", "res_key": "abc"}],
                               "count": 1})
        if url.endswith("/publish/authorize"):
            title = (json or {}).get("title", "")
            content = (json or {}).get("content", "")
            aid = int((json or {}).get("article_id") or 0)
            sha = hashlib.sha256((title + "\n" + content).encode()).hexdigest()
            verdict = "allow"
            nonce = "n" * 24
            msg = f"publish|publish|{card}|{mc}|{aid}|{sha}|{verdict}|{TS}|{nonce}"
            payload = {"v": 1, "action": "publish", "article_id": aid,
                       "content_sha": sha, "verdict": verdict,
                       "ts": TS, "nonce": nonce}
            raw = __import__("json").dumps(payload, separators=(",", ":")).encode()
            token = base64.urlsafe_b64encode(raw).decode().rstrip("=") + "." + _sign(sk, msg)
            return _Resp(200, {"ok": True, "verdict": verdict, "reasons": [],
                               "token": token, "content_sha": sha, "ts": TS})
        return _Resp(404, {"detail": "not found"})

    return post


def test_status_without_state(cloud):
    st = cloud_license.status()
    assert st.valid is False
    assert "未激活" in st.reason


def test_activate_heartbeat_action_llm(cloud, monkeypatch):
    expires = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(cloud_license.requests, "post", _fake_post(cloud, expires))

    st = cloud_license.activate(CARD)
    assert st.valid and st.card_tail == CARD[-4:]
    assert st.days_left and st.days_left > 29

    assert cloud_license.status().valid
    assert cloud_license.heartbeat().valid
    assert len(cloud_license.action_token("publish")) == 128

    base, token = cloud_license.llm_credentials()
    assert base == "https://fake.example"
    assert token == f"{CARD}|MC-TEST"


def test_activate_rejects_bad_card_format(cloud):
    with pytest.raises(cloud_license.CloudLicenseError):
        cloud_license.activate("short")


def test_activate_rejects_bad_signature(cloud, monkeypatch):
    expires = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")

    def bad(url, json=None, timeout=0):
        return _Resp(200, {"expires_at": expires, "ts": "2026-01-01 00:00:00",
                           "sig": "00" * 64})

    monkeypatch.setattr(cloud_license.requests, "post", bad)
    with pytest.raises(cloud_license.CloudLicenseError):
        cloud_license.activate(CARD)


def test_expired_state_is_invalid(cloud, monkeypatch):
    expires = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(cloud_license.requests, "post", _fake_post(cloud, expires))
    cloud_license.activate(CARD)
    st = cloud_license.status()
    assert st.valid is False and "过期" in st.reason


def test_machine_mismatch_is_invalid(cloud, monkeypatch):
    expires = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(cloud_license.requests, "post", _fake_post(cloud, expires))
    cloud_license.activate(CARD)
    monkeypatch.setattr(cloud_license, "_machine_code", lambda: "OTHER")
    st = cloud_license.status()
    assert st.valid is False and "机器码" in st.reason


def test_generate_rewrite_uses_structured_endpoint(cloud, monkeypatch):
    expires = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    sent = {}

    def post(url, json=None, timeout=0):  # noqa: A002
        sent.update({"url": url, "body": json or {}})
        return _fake_post(cloud, expires)(url, json=json, timeout=timeout)

    monkeypatch.setattr(cloud_license.requests, "post", post)
    cloud_license.activate(CARD)
    content, model, tokens = cloud_license.generate_rewrite(
        {"mode": "expand", "title": "t", "content": "c"})
    assert content.startswith("{") and model == "m" and tokens == 7
    assert sent["url"].endswith("/llm/generate")
    assert sent["body"]["card_key"] == CARD
    assert sent["body"]["machine_code"] == "MC-TEST"
    assert sent["body"]["product"] == "gzhzdfw"


def test_publish_authorize_signs_and_binds_content(cloud, monkeypatch):
    expires = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    sent = {}

    def post(url, json=None, timeout=0):  # noqa: A002
        sent.update({"url": url, "body": json or {}})
        return _fake_post(cloud, expires)(url, json=json, timeout=timeout)

    monkeypatch.setattr(cloud_license.requests, "post", post)
    monkeypatch.setattr(settings, "license_enforce", True)
    cloud_license.activate(CARD)
    token = cloud_license.publish_authorize("标题", "<p>正文</p>", article_id=9, account_id=2)
    assert token and sent["url"].endswith("/publish/authorize")
    assert sent["body"]["article_id"] == 9
    assert sent["body"]["client_version"]


def test_publish_authorize_deny_raises(cloud, monkeypatch):
    expires = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(cloud_license.requests, "post", _fake_post(cloud, expires))
    monkeypatch.setattr(settings, "license_enforce", True)
    cloud_license.activate(CARD)
    monkeypatch.setattr(cloud_license, "_post", lambda *a, **k: {
        "ok": False, "verdict": "deny", "reasons": ["内容红线"], "token": ""})
    with pytest.raises(cloud_license.CloudLicenseError):
        cloud_license.publish_authorize("标题", "<p>正文</p>")


def test_publish_authorize_skips_in_dev(cloud, monkeypatch):
    monkeypatch.setattr(settings, "license_enforce", False)
    assert cloud_license.publish_authorize("标题", "<p>正文</p>") == ""


def test_cloud_candidates_returns_items(cloud, monkeypatch):
    expires = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    sent = {}

    def post(url, json=None, timeout=0):  # noqa: A002
        sent.update({"url": url, "body": json or {}})
        return _fake_post(cloud, expires)(url, json=json, timeout=timeout)

    monkeypatch.setattr(cloud_license.requests, "post", post)
    monkeypatch.setattr(settings, "cloud_candidates", True)
    monkeypatch.setattr(settings, "license_enforce", True)
    cloud_license.activate(CARD)
    items = cloud_license.candidates(days=7, limit=30, exclude_ids={1, 2})
    assert items and items[0]["article_id"] == 7
    assert sent["url"].endswith("/data/candidates")
    assert sent["body"]["exclude_ids"] == [1, 2]
    assert sent["body"]["client_version"]


def test_cloud_candidates_disabled_returns_none(cloud, monkeypatch):
    monkeypatch.setattr(settings, "cloud_candidates", False)
    assert cloud_license.candidates() is None
