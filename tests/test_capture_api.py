# -*- coding: utf-8 -*-
"""控制台扫码登录接口:不弹浏览器、不碰生产库,验证 job 状态机与失败出口。"""
from __future__ import annotations

import types

import pytest
from fastapi import HTTPException

import app.api.capture as cap


class _FakeDB:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        return None

    def __init__(self, row=None):
        self.row = row

    def get(self, model, key):
        return self.row


@pytest.fixture(autouse=True)
def _clean_jobs():
    cap._JOBS.clear()
    cap._ACTIVE = ""
    yield
    cap._JOBS.clear()
    cap._ACTIVE = ""


def test_status_unknown_is_404():
    with pytest.raises(HTTPException) as e:
        cap.capture_status("no-such-job")
    assert e.value.status_code == 404


def test_only_one_capture_at_a_time():
    cap._new_job("first")
    with pytest.raises(HTTPException) as e:
        cap._new_job("second")
    assert e.value.status_code == 409


def test_account_capture_success(monkeypatch):
    import app.infra.tools_bridge as tb
    import app.infra.egress as eg

    monkeypatch.setattr(
        cap, "get_session_factory",
        lambda: lambda: _FakeDB(types.SimpleNamespace(id=7, platform="weibo")))
    monkeypatch.setattr(eg, "proxy_of", lambda db, aid: None)
    monkeypatch.setattr(tb, "capture", lambda *a, **kw: {
        "cookies": [], "ua": "UA", "ip": "1.2.3.4", "probe": ""}, raising=False)
    monkeypatch.setattr(tb, "filter_cookies", lambda p, c: c, raising=False)
    monkeypatch.setattr(tb, "extract_value", lambda p, c: "SUB=x; XSRF-TOKEN=y",
                        raising=False)
    monkeypatch.setattr(tb, "validate", lambda p, v: (True, ""), raising=False)
    monkeypatch.setattr(tb, "apply_to_db", lambda *a, **kw: {
        "ok": True, "account_id": 7, "whoami": {"name": "小号", "uid": "42"},
        "duplicate_of": []}, raising=False)

    jid = cap._new_job("账号 #7")
    cap._run_account(jid, 7, 30)
    job = cap._JOBS[jid]
    assert job["state"] == "ok", job["text"]
    assert "小号" in job["text"]
    assert job["result"]["account_id"] == 7
    # 凭据一个字符都不该出现在 job 里(短值连脱敏预览都会露前缀)
    assert "SUB=x" not in str(job)
    assert job["result"]["cookie_len"] == 19


def test_account_capture_bad_cookie_fails_clean(monkeypatch):
    import app.infra.tools_bridge as tb
    import app.infra.egress as eg

    monkeypatch.setattr(
        cap, "get_session_factory",
        lambda: lambda: _FakeDB(types.SimpleNamespace(id=8, platform="weibo")))
    monkeypatch.setattr(eg, "proxy_of", lambda db, aid: None)
    monkeypatch.setattr(tb, "capture", lambda *a, **kw: {
        "cookies": [], "ua": "UA", "ip": "", "probe": ""}, raising=False)
    monkeypatch.setattr(tb, "filter_cookies", lambda p, c: c, raising=False)
    monkeypatch.setattr(tb, "extract_value", lambda p, c: "SUB=x", raising=False)
    monkeypatch.setattr(tb, "validate",
                        lambda p, v: (False, "cookie 缺 XSRF-TOKEN"),
                        raising=False)

    jid = cap._new_job("账号 #8")
    cap._run_account(jid, 8, 30)
    job = cap._JOBS[jid]
    assert job["state"] == "fail"
    assert "XSRF-TOKEN" in job["text"]


def test_new_account_capture_is_one_step(monkeypatch):
    import app.infra.tools_bridge as tb

    monkeypatch.setattr(tb, "capture", lambda *a, **kw: {
        "cookies": [], "ua": "UA", "ip": "1.2.3.4", "probe": ""}, raising=False)
    monkeypatch.setattr(tb, "filter_cookies", lambda p, c: c, raising=False)
    monkeypatch.setattr(tb, "extract_value", lambda p, c: "SUB=x; XSRF-TOKEN=y",
                        raising=False)
    monkeypatch.setattr(tb, "validate", lambda p, v: (True, ""), raising=False)
    monkeypatch.setattr(tb, "apply_to_db", lambda *a, **kw: {
        "ok": True, "account_id": 12, "created": True,
        "whoami": {"name": "微博2", "uid": "99"}, "duplicate_of": []},
        raising=False)

    jid = cap._new_job("新号 weibo/微博2")
    cap._run_new_account(jid, "weibo", "微博2", "漫剧", "", 30)
    job = cap._JOBS[jid]
    assert job["state"] == "ok", job["text"]
    assert job["result"]["account_id"] == 12
    assert "SUB=x" not in str(job)


def test_new_account_requires_domain(monkeypatch):
    with pytest.raises(HTTPException) as e:
        cap.start_new_account_capture(
            cap.NewAccountCaptureIn(platform="weibo", label="微博3"),
            db=_FakeDB())
    assert e.value.status_code == 400


def test_pan_capture_validates_before_adding(monkeypatch):
    import app.infra.tools_bridge as tb
    import app.services.pan_accounts as pa

    monkeypatch.setattr(tb, "capture", lambda *a, **kw: {
        "cookies": [], "ua": "UA", "ip": "", "probe": ""}, raising=False)
    monkeypatch.setattr(tb, "filter_cookies", lambda p, c: c, raising=False)
    monkeypatch.setattr(tb, "cookie_header", lambda c: "BDUSS=abc", raising=False)
    monkeypatch.setattr(tb, "check_baidu",
                        lambda v, list_root=False: (True, "可用"), raising=False)
    monkeypatch.setattr(cap, "get_session_factory", lambda: lambda: _FakeDB())
    monkeypatch.setattr(pa, "add", lambda db, kind, ck, label="": (
        types.SimpleNamespace(id=11), False))

    jid = cap._new_job("网盘 baidu")
    cap._run_pan(jid, "baidu", "百度一号", 30)
    job = cap._JOBS[jid]
    assert job["state"] == "ok", job["text"]
    assert job["result"]["id"] == 11
