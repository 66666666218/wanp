"""已发表阅读数据采集（离线）。"""
from __future__ import annotations

import json

from publishers import mp_stats
from publishers.mp_session import MPAccount


class Resp:
    status_code = 200

    def __init__(self, data):
        self.text = json.dumps(data, ensure_ascii=False)


class FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None, **kw):
        src = int(params["article_source"])
        self.calls.append(src)
        if src == 0:
            items = [{"msg_id": 111, "item_idx": 1, "title": "身高差模拟器 附链接",
                      "ref_date": "2026/10/23", "total_read_uv": 10}]
        elif src == 7:
            items = [{"msg_id": 111, "item_idx": 1, "title": "身高差模拟器 附链接",
                      "ref_date": "2026/10/23", "total_read_uv": 90}]
        elif src == 1:
            items = [{"msg_id": 222, "item_idx": 1, "title": "另一篇",
                      "ref_date": "2026/10/22", "total_read_uv": 5}]
        else:
            items = []
        return Resp({"base_resp": {"ret": 0}, "article_list": items,
                     "next_offset": 0})


def test_fetch_article_stats_aggregates_channels(monkeypatch):
    fake = FakeSession()
    monkeypatch.setattr(mp_stats, "session_from", lambda a: fake)
    monkeypatch.setattr(mp_stats, "fetch_root_token", lambda s: "tok")
    rows = mp_stats.fetch_article_stats(MPAccount(token="t", bizuin="1"), days=30)
    by_title = {r["title"]: r for r in rows}
    assert by_title["身高差模拟器 附链接"]["total"] == 100
    assert by_title["身高差模拟器 附链接"]["channels"] == {0: 10, 7: 90}
    assert by_title["另一篇"]["total"] == 5


def test_channel_summary():
    rows = [{"channels": {0: 10, 7: 90}}, {"channels": {7: 5, 6: 2}}]
    s = mp_stats.channel_summary(rows)
    assert s[7] == 95 and s[0] == 10 and s[6] == 2


class HomeResp:
    status_code = 200
    text = "var data = {total_friend_cnt:'148', other:1};"


class HomeSession:
    def __init__(self):
        self.called = False

    def get(self, url, params=None, timeout=None, **kw):
        self.called = True
        return HomeResp()


def test_fetch_friend_count(monkeypatch):
    hs = HomeSession()
    monkeypatch.setattr(mp_stats, "session_from", lambda a: hs)
    monkeypatch.setattr(mp_stats, "fetch_root_token", lambda s: "tok")
    n = mp_stats.fetch_friend_count(MPAccount(token="t", bizuin="1"))
    assert n == 148
    assert hs.called


def test_fetch_friend_count_returns_none_on_miss(monkeypatch):
    class NoCnt:
        status_code = 200
        text = "<html>请重新登录</html>"

        def get(self, url, params=None, timeout=None, **kw):
            return self

    monkeypatch.setattr(mp_stats, "session_from", lambda a: NoCnt())
    monkeypatch.setattr(mp_stats, "fetch_root_token", lambda s: "tok")
    assert mp_stats.fetch_friend_count(MPAccount(token="t", bizuin="1")) is None
