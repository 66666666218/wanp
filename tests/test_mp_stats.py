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


# ---------------------------------------------------------------------------
# 互动数据解析（结构取自 2026-11-23 实测的 detailpage 真实页面，已裁短）
# ---------------------------------------------------------------------------
_REAL_HTML = """
<script>
  window.wx.cgiData = {
    trendSource: '',
    articleData:
          {"title":"4款手机证件照工具","msgid":"2247483713_1",
           "article_data_new":{"avg_article_read_time":38,
             "finished_read_pv_ratio":0.733333349228,"follow_after_read_uv":2,
             "zaikan_cnt":0,"like_cnt":1,"praise_money":0,"comment_cnt":3,
             "listen_pv":0,"read_uv":105,"share_uv":8,"collection_uv":3,
             "listen_uv":0},
           "subs_transform":{"send_uv":0,"read_pv":0}},
        articleSummaryData:
          {"list":[{"ref_date":"2026-10-23","scene":9999,"read_user":20,
                    "share_user":4},
                   {"ref_date":"2026-10-24","scene":9999,"read_user":80,
                    "share_user":4},
                   {"ref_date":"2026-10-23","scene":6,"read_user":20,
                    "share_user":0}]},
        detailData:
          {"ages":[],"genders":[],"regions":[]},
  };
</script>
"""


def test_parse_interactions_real_page():
    r = mp_stats.parse_interactions(_REAL_HTML)
    assert r["like"] == 1
    assert r["zaikan"] == 0        # 真实的 0，要保留成 0，不能变 None
    assert r["share"] == 8
    assert r["comment"] == 3
    assert r["read_uv"] == 105
    assert r["collection"] == 3
    assert r["follow_after_read"] == 2
    assert r["finish_ratio"] == 0.7333
    assert r["raw"]["title"] == "4款手机证件照工具"
    assert len(r["daily"]) == 3


def test_parse_interactions_missing_returns_none():
    """没有数据块时必须是 None，不能伪造成 0（否则分不清"没采到"和"真的没人赞"）。"""
    r = mp_stats.parse_interactions("<html>请重新登录</html>")
    assert r["like"] is None
    assert r["zaikan"] is None
    assert r["share"] is None
    assert r["comment"] is None
    assert r["daily"] == []


def test_parse_interactions_malformed_json_degrades():
    r = mp_stats.parse_interactions('cgiData = { articleData: {"a": 1,,} }')
    assert r["like"] is None


def test_aggregate_daily_only_counts_scene_9999():
    """scene=9999 是"全部渠道"汇总，和各来源行重复计数，只取它。"""
    r = mp_stats.parse_interactions(_REAL_HTML)
    d = mp_stats.aggregate_daily(r["daily"])
    assert d == {"2026-10-23": 20, "2026-10-24": 80}


def test_aggregate_daily_falls_back_to_all_when_no_total():
    rows = [{"date": "2026-10-23", "scene": 6, "read": 5, "share": 0},
            {"date": "2026-10-23", "scene": 7, "read": 3, "share": 0}]
    assert mp_stats.aggregate_daily(rows) == {"2026-10-23": 8}


def test_detailpage_url():
    u = mp_stats.detailpage_url(2247483713, 2, "2026/10/23")
    assert "action=detailpage" in u
    assert "msgid=2247483713_2" in u
    assert "publish_date=2026-10-23" in u   # 斜杠要换成横杠
    assert "pageVersion=1" in u


class _TextResp:
    status_code = 200

    def __init__(self, text):
        self.text = text


class _DetailSession:
    def __init__(self, html):
        self.html = html
        self.urls = []

    def get(self, url, params=None, timeout=None, **kw):
        self.urls.append(url)
        return _TextResp(self.html)


def test_fetch_article_interactions_stops_on_session_invalid(monkeypatch):
    """遇到 200003 必须立刻中止，不能把剩下的几十篇全打成无效请求。"""
    sess = _DetailSession('<html>{"ret":200003,"err_msg":"invalid session"}</html>')
    monkeypatch.setattr(mp_stats, "session_from", lambda a: sess)
    monkeypatch.setattr(mp_stats, "fetch_root_token", lambda s: "tok")
    rows = [{"msg_id": 1, "item_idx": 1, "title": "a", "ref_date": "2026/10/23"},
            {"msg_id": 2, "item_idx": 1, "title": "b", "ref_date": "2026/10/23"}]
    out = mp_stats.fetch_article_interactions(
        MPAccount(token="t", bizuin="1"), rows, limit=2, min_interval=0)
    assert out == {}
    assert len(sess.urls) == 1      # 第一篇就中止


def test_fetch_article_interactions_respects_limit(monkeypatch):
    sess = _DetailSession(_REAL_HTML)
    monkeypatch.setattr(mp_stats, "session_from", lambda a: sess)
    monkeypatch.setattr(mp_stats, "fetch_root_token", lambda s: "tok")
    rows = [{"msg_id": i, "item_idx": 1, "title": f"t{i}",
             "ref_date": "2026/10/23"} for i in range(1, 6)]
    out = mp_stats.fetch_article_interactions(
        MPAccount(token="t", bizuin="1"), rows, limit=2, min_interval=0)
    assert len(out) == 2 and len(sess.urls) == 2
