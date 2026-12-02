# -*- coding: utf-8 -*-
"""知乎登录态探针：判据 + 出口收口。

## 钉住的两件事（2026-11-25）

1. **必须走 `request_via`，不许裸 requests**。裸 requests 的 JA3 与存档里的
   Chrome 指纹对不上，知乎 WAF 在握手后直接 RST —— 实测
   `ConnectionError: ConnectionResetError(10054)`。后果不是报错那么轻：
   `login_state` 恒 `unknown`，而 unknown 按纪律永不等于 lost ⇒ 登录态检查
   整条链路形同虚设，号真掉线也发现不了。改完实测 #5 从 unknown 变
   `ok, uid=m8u93`。
2. **403 里的 unhuman 不能判 LOST**。unhuman 说的是"读侧被拦"，
   cookie 往往完好；判 LOST 会把发帖一起停掉（Gate 只认 healthy）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services import login_probe as lp  # noqa: E402


class _Resp:
    def __init__(self, code, payload=None, text=""):
        self.status_code = code
        self._p = payload
        self.text = text or (str(payload) if payload is not None else "")

    def json(self):
        if self._p is None:
            raise ValueError("no json")
        return self._p


def _acc():
    return SimpleNamespace(id=5, platform="zhihu", nickname="小满上岸笔记")


def _patch(monkeypatch, resp, *, calls=None, block_kind=""):
    import app.infra.http as http_mod

    def _request_via(ctx, method, url, **kw):
        if calls is not None:
            calls.append(url)
        return resp

    monkeypatch.setattr(http_mod, "request_via", _request_via)
    # 桩掉 ctx：真实 ctx 要读 Account 的代理/指纹字段，SimpleNamespace 没有
    monkeypatch.setattr("app.adapters.zhihu.ZhihuAdapter.ctx",
                        staticmethod(lambda *a, **kw: object()))
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda acc, kind: "z_c0=fake; d_c0=fake")
    # ★ 必须桩掉台账读取(2026-11-30):默认实现会开 session 查**生产库**的
    #   AccountEvent,而库里真有一条 `read_block_kind=imfrozen` ⇒ 测试结果
    #   取决于生产数据,跑一次绿一次红。测试不许直连生产库。
    monkeypatch.setattr(lp, "_read_block_kind_of", lambda acc: block_kind)


def test_ok_when_me_returns_identity(monkeypatch):
    _patch(monkeypatch, _Resp(200, {"id": "abc", "url_token": "m8u93"}))
    state, detail = lp._zhihu(_acc(), 10)
    assert state == lp.OK and "m8u93" in detail


def test_unhuman_403_is_not_lost(monkeypatch):
    """读侧 unhuman 的 403 必须留 unknown —— 判 LOST 会连发帖一起停。"""
    body = {"error": {"need_login": False,
                      "redirect": "https://www.zhihu.com/account/unhuman"}}
    _patch(monkeypatch, _Resp(403, body))
    state, detail = lp._zhihu(_acc(), 10)
    assert state == lp.UNKNOWN, f"unhuman 被误判为 {state}"
    assert "unhuman" in detail


def test_401_with_error_is_lost(monkeypatch):
    _patch(monkeypatch, _Resp(401, {"error": {"code": 10001}}))
    state, _ = lp._zhihu(_acc(), 10)
    assert state == lp.LOST


def test_401_under_imfrozen_is_not_lost(monkeypatch):
    """★ imfrozen(异常流量)期间 `/api/v4/me` 回 401 而不是 403 unhuman。

    实测 2026-11-30:#5 彩排 L2 判「HTTP 401 未登录」,而同一时刻
    `zhihu_unhuman.py --get` 的 `captcha_appeal` 仍 200(凭据有效)、
    之后再探 `/api/v4/me` 直接回 `ok, uid=m8u93` ⇒ 那是读侧被冻,不是掉登录。
    判 LOST 会把好号抬去重扫码,而写侧本来就没事。
    """
    _patch(monkeypatch, _Resp(401, {"error": {"code": 10001}}), block_kind="imfrozen")
    state, detail = lp._zhihu(_acc(), 10)
    assert state == lp.UNKNOWN, f"imfrozen 被误判为 {state}"
    assert "imfrozen" in detail


def test_403_non_json_is_unknown(monkeypatch):
    _patch(monkeypatch, _Resp(403, None, text="<html>challenge</html>"))
    state, _ = lp._zhihu(_acc(), 10)
    assert state == lp.UNKNOWN


def test_network_error_is_unknown_not_lost(monkeypatch):
    import app.infra.http as http_mod

    def _boom(*_a, **_kw):
        raise ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。")

    monkeypatch.setattr(http_mod, "request_via", _boom)
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda acc, kind: "z_c0=fake")
    state, detail = lp._zhihu(_acc(), 10)
    assert state == lp.UNKNOWN
    assert "探测异常" in detail


def test_does_not_use_bare_requests(monkeypatch):
    """裸 requests 在知乎必然被 RST —— 这条防的是"改回去"。"""
    import requests

    def _forbidden(*_a, **_kw):
        raise AssertionError("知乎登录态探针不许再用裸 requests（会被 RST）")

    monkeypatch.setattr(requests, "get", _forbidden)
    calls: list[str] = []
    _patch(monkeypatch, _Resp(200, {"id": "x"}), calls=calls)
    state, _ = lp._zhihu(_acc(), 10)
    assert state == lp.OK
    assert calls and calls[0].endswith("/api/v4/me")
