"""出口 IP 与错误码翻译。

这两块都是"配多账号时必然撞到"的环节：
  1. 第一次投草稿时 40164 —— 用户必须知道要加 IP 白名单，以及**一个 IP 可以给多个号用**；
  2. 加白名单时要填哪个 IP —— 不能让他去百度搜（搜到的是浏览器视角的 IP）。
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from publishers import wechat_draft, wx_errors


class Resp:
    status_code = 200
    headers = {"content-type": "image/jpeg"}
    content = b"\xff\xd8\xff\xd9"

    def __init__(self, data=None, text=""):
        self._d = data if data is not None else {}
        self.text = text

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


# ---------------------------------------------------------------- 错误码翻译

def test_40164_tells_you_it_is_ip_whitelist():
    msg = wx_errors.explain({"errcode": 40164,
                             "errmsg": "invalid ip 1.2.3.4, not in whitelist"})
    assert "IP 白名单" in msg
    assert "每个" in msg          # 必须说清"每个号各填一遍"，否则用户会以为要买多 IP
    assert "40164" in msg


def test_40164_says_one_ip_can_serve_many_accounts():
    msg = wx_errors.explain({"errcode": 40164, "errmsg": "invalid ip"})
    assert "不是「每个号用一个 IP」" in msg


def test_48001_points_at_certification():
    msg = wx_errors.explain({"errcode": 48001, "errmsg": "api unauthorized"})
    assert "认证" in msg


def test_40007_explains_media_id_is_per_account():
    msg = wx_errors.explain({"errcode": 40007, "errmsg": "invalid media_id"})
    assert "账号级" in msg


def test_45009_is_daily_quota():
    msg = wx_errors.explain({"errcode": 45009, "errmsg": "reach max api daily quota limit"})
    assert "次数" in msg


def test_unknown_code_keeps_errcode_for_searching_docs():
    msg = wx_errors.explain({"errcode": 12345, "errmsg": "whatever"})
    assert "[12345]" in msg and "whatever" in msg


def test_non_dict_does_not_crash():
    assert "boom" in wx_errors.explain("boom")
    assert wx_errors.explain(None) == "None"
    assert wx_errors.explain({}) == "{}" or "错误" in wx_errors.explain({})


def test_is_ip_whitelist_detector():
    assert wx_errors.is_ip_whitelist({"errcode": 40164, "errmsg": "invalid ip"})
    assert wx_errors.is_ip_whitelist(
        {"errcode": 0, "errmsg": "invalid ip, not in whitelist"})
    assert not wx_errors.is_ip_whitelist({"errcode": 40001, "errmsg": "invalid credential"})
    assert not wx_errors.is_ip_whitelist("nope")


def test_get_token_raises_human_message_on_40164():
    """真投递时 40164 不该把裸 dict 甩给用户。"""
    from core import accounts

    fake = accounts.Account(id=0, name="测试号", appid="wxT", appsecret="s",
                            author="", source="env")

    class Tmp:
        def exists(self):
            return False

        def write_text(self, *a, **kw):
            pass

        @property
        def parent(self):
            return self

        def mkdir(self, *a, **kw):
            pass

    with patch.object(wechat_draft, "_acct_required", return_value=fake), \
         patch.object(wechat_draft, "_token_file", return_value=Tmp()), \
         patch.object(wechat_draft.requests, "get",
                      return_value=Resp({"errcode": 40164,
                                         "errmsg": "invalid ip 1.1.1.1, not in whitelist"})):
        with pytest.raises(wechat_draft.DraftError) as ei:
            wechat_draft.get_token()

    text = str(ei.value)
    assert "IP 白名单" in text
    assert "errcode" not in text        # 不再是把 dict 直接拼进去


# ---------------------------------------------------------------- 出口 IP

def test_single_outbound_ipv4():
    def fake_get(url, **kw):
        if "ipip" in url:
            return Resp(text="当前 IP：2408:8214:821d::1  来自于：中国 山东 菏泽  联通")
        return Resp(text="203.0.113.9\n")

    with patch.object(wechat_draft.requests, "get", fake_get):
        info = wechat_draft.outbound_ips()

    assert info["ips"] == ["203.0.113.9"]      # 白名单用的必须是 v4
    assert info["ipv6"] == ["2408:8214:821d::1"]   # v6 只作参考
    assert info["consistent"] is True
    assert "每个" in info["hint"]
    assert "任意多个" in info["hint"]


def test_multi_homed_network_reports_all_ips():
    """多线宽带的出口不止一个 —— 只加一个会随机一半请求 40164。"""
    def fake_get(url, **kw):
        if "v4.ident.me" in url:
            return Resp(text="203.0.113.9")
        if "icanhazip" in url:
            return Resp(text="198.51.100.7")
        return Resp(text="2408:8214:821d::1")

    with patch.object(wechat_draft.requests, "get", fake_get):
        info = wechat_draft.outbound_ips()

    assert set(info["ips"]) == {"203.0.113.9", "198.51.100.7"}
    assert info["consistent"] is False
    assert "全部" in info["hint"]
    assert "40164" in info["hint"]


def test_ipv6_only_is_explicitly_rejected():
    """只拿到 v6 时不能假装成功 —— 白名单不支持 v6, 照抄会一直 40164。"""
    def fake_get(url, **kw):
        return Resp(text="当前 IP：2408:8214:821d::1  来自于：中国 山东")

    with patch.object(wechat_draft.requests, "get", fake_get):
        info = wechat_draft.outbound_ips()

    assert info["ips"] == []
    assert info["ipv6"] == ["2408:8214:821d::1"]
    assert "只接受 IPv4" in info["hint"]


def test_offline_does_not_raise():
    def boom(url, **kw):
        raise OSError("no network")

    with patch.object(wechat_draft.requests, "get", boom):
        info = wechat_draft.outbound_ips()

    assert info["ips"] == []
    assert "白名单" in info["hint"]


def test_parse_prefers_ipv4_over_ipv6_in_same_body():
    """正文里同时出现 v4 和 v6 时取 v4。"""
    assert wechat_draft._parse_ip(
        "当前 IP：2408:8214:821d::1 备用 1.2.3.4 来自于：中国") == "1.2.3.4"
    assert wechat_draft._parse_ip("", {"query": "5.6.7.8"}) == "5.6.7.8"


def test_probe_detects_200003_json():
    """回归: 原实现把 "ret.*=.*200003" 当字面量, probe 对 200003 假阳性。"""
    from publishers.mp_session import _looks_invalid_session

    assert _looks_invalid_session('{"base_resp":{"ret":200003}}')
    assert _looks_invalid_session("invalid session")
    assert not _looks_invalid_session('{"base_resp":{"ret":0}}')


def test_editor_page_detection():
    from publishers.mp_session import _looks_editor

    assert _looks_editor('<div class="js_editor">…</div>')
    assert _looks_editor('var appmsg_edit = true;')
    assert not _looks_editor('<h2>请重新<span>登录</span></h2>')
    assert not _looks_editor('')


def test_ip_lookup_is_not_counted_as_wx_api():
    """查 IP 不是微信接口，不能污染 wx_api 计量（用户会以为额度被吃了）。"""
    from core import metrics

    bumped: list[str] = []
    orig = metrics.bump

    def spy(name, *a, **kw):
        bumped.append(name)
        return orig(name, *a, **kw)

    def fake_get(url, **kw):
        return Resp(text="203.0.113.9")

    with patch.object(metrics, "bump", spy), \
         patch.object(wechat_draft.requests, "get", fake_get):
        wechat_draft.outbound_ips()

    assert "wx_api" not in bumped
