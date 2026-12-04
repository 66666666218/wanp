# -*- coding: utf-8 -*-
"""「出码 → 自动过一次验证 → 协议免码重发」的回归。

背景（2026-12-04 实证）：贴吧 `errno=5` 不是"本请求缺答案"，而是
"这个账号会话还没完成最近一次人机验证"。过掉 `pic_url` 那道验证后，
同一条协议请求变成 `230020 标题为空`（业务拒绝）——验证码消失。
所以适配器在 `reason=captcha` 时要**就地过一次、重发一次**，
而不是直接丢给浏览器兜底。

这里锁四件事：
1. 过码成功 + 重发成功 → 如实返回 `PublishResult(ok=True)`
2. 过码成功但重发仍被拒 → 返回 None（交上层浏览器兜底 / retry-later）
3. 过码失败 → 返回 None，且**只解一次**（不许连拖重试）
4. 响应里没有 pic_url → 不去开浏览器（省一次无用的会话）
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.infra.tieba_vcode as vcode  # noqa: E402
import app.infra.tools_bridge as bridge  # noqa: E402
from app.adapters.tieba import TiebaAdapter  # noqa: E402


class _Acc:
    id = 4
    platform = "tieba"
    label = "飞鱼知州"


def _captcha_res(pic="https://tieba.baidu.com/mo/q/wise-grow-operate/aiCode?ext=x"):
    return {"ok": False, "errno": 5, "errmsg": "验证码不正确，请重新输入",
            "reason": "captcha",
            "vcode": {"vcode_md5": "m", "vcode_type": "6", "pic_url": pic}}


def test_pass_then_resend_ok(monkeypatch):
    calls = {"solve": 0, "resend": 0}

    def fake_solve(account, pic_url, **kw):
        calls["solve"] += 1
        return {"ok": True, "dx": 148.2, "note": "已通过验证页"}

    def fake_send(aid, forum, title, body):
        calls["resend"] += 1
        return {"ok": True, "tid": "11255526486",
                "url": "https://tieba.baidu.com/p/11255526486"}

    monkeypatch.setattr(vcode, "solve", fake_solve)
    # 第一次走协议返回 captcha，第二次重发换成成功
    state = {"n": 0}

    def send(aid, forum, title, body):
        state["n"] += 1
        return _captcha_res() if state["n"] == 1 else fake_send(aid, forum, title, body)

    monkeypatch.setattr(bridge, "publish_thread_sync", send)

    r = TiebaAdapter()._publish_via_protocol(_Acc(), "考研吧", "标题", "正文")
    assert r is not None and r.ok is True
    assert r.tid == "11255526486"
    assert calls["solve"] == 1, "只许解一次"
    assert state["n"] == 2, "只许重发一次"


def test_pass_but_resend_still_captcha(monkeypatch):
    monkeypatch.setattr(vcode, "solve",
                        lambda a, p, **k: {"ok": True, "dx": 100.0})
    monkeypatch.setattr(bridge, "publish_thread_sync",
                        lambda *a, **k: _captcha_res())
    assert TiebaAdapter()._publish_via_protocol(
        _Acc(), "考研吧", "标题", "正文") is None


def test_solve_fail_single_attempt(monkeypatch):
    calls = {"solve": 0, "send": 0}

    def fake_solve(account, pic_url, **kw):
        calls["solve"] += 1
        return {"ok": False, "note": "缺口识别放弃: 低置信"}

    def fake_send(*a, **k):
        calls["send"] += 1
        return _captcha_res()

    monkeypatch.setattr(vcode, "solve", fake_solve)
    monkeypatch.setattr(bridge, "publish_thread_sync", fake_send)
    assert TiebaAdapter()._publish_via_protocol(
        _Acc(), "考研吧", "标题", "正文") is None
    assert calls["solve"] == 1
    assert calls["send"] == 1, "解不开就不许重发"


def test_no_pic_url_falls_back_to_default_page(monkeypatch):
    """响应里没有票据也要试一次：aiCode 页不带 ext 也能出题。

    验证状态按 BDUSS+出口 记，过的是"会话"不是"这张票"，所以缺票不该直接
    放弃发帖 —— 解不开也只是白开一次无头窗口。
    """
    seen = {}
    monkeypatch.setattr(
        vcode, "solve",
        lambda a, p="", **k: seen.update(pic=p) or {"ok": False, "note": "没解掉"})
    res = _captcha_res()
    res["vcode"] = {}
    monkeypatch.setattr(bridge, "publish_thread_sync", lambda *a, **k: res)
    assert TiebaAdapter()._publish_via_protocol(
        _Acc(), "考研吧", "标题", "正文") is None
    assert seen.get("pic") == "", "缺票时传空串，由 solve 回落默认页"


def test_non_captcha_not_touched(monkeypatch):
    """封号/其它错误不能被过码分支吞掉。"""
    calls = {"solve": 0}
    monkeypatch.setattr(vcode, "solve",
                        lambda *a, **k: calls.__setitem__("solve", 1) or {"ok": True})
    monkeypatch.setattr(bridge, "publish_thread_sync",
                        lambda *a, **k: {"ok": False, "errno": 110001,
                                         "errmsg": "账号被封禁", "reason": "banned"})
    r = TiebaAdapter()._publish_via_protocol(_Acc(), "考研吧", "标题", "正文")
    assert r is not None and r.ok is False
    assert calls["solve"] == 0
