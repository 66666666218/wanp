# -*- coding: utf-8 -*-
"""网页表单回帖通道（`/f/commit/post/add`）的降级逻辑回归。

背景（2026-11-28 实证）：App protobuf 回帖 `cmd=309731` 出 AIcode 验证码时，
verify 通过拿到的 `stk` 填 `vcode`(13) 服务端不认（docs §23，9 组排除）；
而网页表单这条走网页 cookie + tbs，实测 `{"no":0,"err_code":0,"need_vcode":0}`
直接发成功、楼层可见。所以协议路判 `captcha` 时必须**先降级网页表单**，
不能直接记 retry-later 把一条本来能发的回帖丢掉。

这里锁三件事：
1. 网页表单成功 → `PublishResult(ok=True)`（不能被当成失败）
2. 网页表单自己也要验证码 / 抛异常 → 返回 None（交上层原逻辑），
   **绝不能**把"要验证码"误判成"发成功"
3. 协议路 captcha → 确实走到了网页表单降级
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.infra.tools_bridge as bridge  # noqa: E402
from app.adapters.tieba import TiebaAdapter  # noqa: E402


class _Acc:
    id = 4
    platform = "tieba"


def test_web_form_ok(monkeypatch):
    monkeypatch.setattr(bridge, "reply_via_web_sync",
                        lambda aid, tid, text: {"ok": True, "no": 0, "pid": 123})
    r = TiebaAdapter()._reply_via_web_form(_Acc(), "11235719941", "hi")
    assert r is not None and r.ok is True


def test_web_form_need_vcode_returns_none(monkeypatch):
    monkeypatch.setattr(bridge, "reply_via_web_sync",
                        lambda aid, tid, text: {"ok": False, "need_vcode": 1,
                                                "vcode_md5": "xx"})
    assert TiebaAdapter()._reply_via_web_form(_Acc(), "1", "hi") is None


def test_web_form_exception_returns_none(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("net down")

    monkeypatch.setattr(bridge, "reply_via_web_sync", boom)
    assert TiebaAdapter()._reply_via_web_form(_Acc(), "1", "hi") is None


def test_protocol_captcha_degrades_to_web_form(monkeypatch):
    """协议路 captcha 时必须落网页表单，且网页表单成功要如实返回成功。"""
    called = {"web": 0}

    monkeypatch.setattr(
        bridge, "reply_sync",
        lambda aid, tid, text: {"ok": False, "errno": 5, "errmsg": "验证码不正确"})
    monkeypatch.setattr(bridge, "classify_protocol_error",
                        lambda errno, msg: "captcha")

    def _web(aid, tid, text):
        called["web"] += 1
        return {"ok": True, "no": 0}

    monkeypatch.setattr(bridge, "reply_via_web_sync", _web)

    r = TiebaAdapter()._reply_via_protocol(_Acc(), "11235719941", "hi")
    assert called["web"] == 1, "captcha 分支没有降级到网页表单"
    assert r is not None and r.ok is True


def test_protocol_captcha_and_web_need_vcode_keeps_retry_later(monkeypatch):
    """网页表单自己也要验证码时，不能冒充成功，要落回 retry-later 语义。"""
    monkeypatch.setattr(
        bridge, "reply_sync",
        lambda aid, tid, text: {"ok": False, "errno": 5, "errmsg": "验证码不正确"})
    monkeypatch.setattr(bridge, "classify_protocol_error",
                        lambda errno, msg: "captcha")
    monkeypatch.setattr(bridge, "reply_via_web_sync",
                        lambda aid, tid, text: {"ok": False, "need_vcode": 1})

    r = TiebaAdapter()._reply_via_protocol(_Acc(), "11235719941", "hi")
    assert r is not None and r.ok is False
    assert "retry-later" in (r.error or "")


# ---------------------------------------------------------------------------
# 回帖正文闸（2026-11-30）
# ---------------------------------------------------------------------------
def test_reply_body_guard_ok():
    from app.adapters.tieba import _reply_body_guard
    assert _reply_body_guard("这份真题我按章节理了一遍，先保存再下") == ""


def test_reply_body_guard_rejects_short():
    from app.adapters.tieba import _reply_body_guard
    assert "下限" in _reply_body_guard("顶")


def test_reply_body_guard_rejects_long():
    from app.adapters.tieba import _reply_body_guard
    assert "上限" in _reply_body_guard("字" * 401)


def test_reply_body_guard_rejects_link():
    from app.adapters.tieba import _reply_body_guard
    assert "外链" in _reply_body_guard("自取 https://pan.baidu.com/s/1abc")


def test_comment_guard_blocks_before_any_network(monkeypatch):
    """正文闸必须在任何网络/协议调用之前挡下，且**不罚号**。"""
    called = []
    monkeypatch.setattr("app.adapters.tieba.TiebaAdapter._bduss",
                        lambda self, acc: "bduss=fake")
    monkeypatch.setattr("app.adapters.tieba.TiebaAdapter._reply_via_protocol",
                        lambda self, *a, **k: called.append("proto"))

    r = TiebaAdapter().comment(_Acc(), "11235719941", "顶")
    assert r.ok is False and "reply-body" in (r.error or "")
    assert r.needs_human is False
    assert not called, "正文闸没挡住，走到了协议路"
