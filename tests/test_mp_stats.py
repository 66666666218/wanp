"""已发表阅读数据采集（离线）。"""
from __future__ import annotations

import json
import time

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


# ---------------------------------------------------------------------------
# 状态文件路径 & 互动增量补采
# ---------------------------------------------------------------------------
def test_state_path_follows_data_dir(monkeypatch, tmp_path):
    """状态文件必须放数据目录：打包 exe 后 __file__ 在临时解压目录，写完就丢。"""
    from config import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "db_path",
                        str(tmp_path / "gzhzdfw.db"), raising=False)
    assert mp_stats._state_path() == tmp_path / "mp_stats_state.json"


def test_write_state_merges_keys(monkeypatch, tmp_path):
    """阅读导入和互动采集各用各的键，写一个不能把另一个抹掉。"""
    from config import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "db_path",
                        str(tmp_path / "gzhzdfw.db"), raising=False)
    mp_stats._write_state(last_import=111.0, articles=7)
    mp_stats._write_state(last_interactions=222.0, interaction_fetched=3)
    st = mp_stats._read_state()
    assert st["last_import"] == 111.0 and st["articles"] == 7
    assert st["last_interactions"] == 222.0 and st["interaction_fetched"] == 3


class _Acct:
    def __init__(self, aid):
        self.id = aid
        self.label = f"号{aid}"
        self.token = "t"
        self.bizuin = "1"


def _patch_interactions_env(monkeypatch, tmp_path, *, rows_by_acct,
                            done_keys, accts):
    """把 maybe_interactions 的外部依赖全部替身化，并隔离状态/数据库。"""
    from config import settings as settings_mod
    from publishers import mp_store

    monkeypatch.setattr(settings_mod.settings, "db_path",
                        str(tmp_path / "gzhzdfw.db"), raising=False)
    monkeypatch.setattr(mp_store, "list_enabled", lambda: accts)
    monkeypatch.setattr(mp_stats, "fetch_article_stats",
                        lambda acct, days=30, **kw: list(rows_by_acct.get(acct.id, [])))
    monkeypatch.setattr(mp_stats, "_interaction_done_today",
                        lambda aid: set(done_keys.get(int(aid), ())))
    sent = []

    def fake_fetch(acct, rows, limit=0, min_interval=2.0, probe_path=""):
        sent.append((acct.id, [int(r["msg_id"]) for r in rows]))
        return {(int(r["msg_id"]), int(r.get("item_idx") or 1)): {"like": 1}
                for r in rows if r.get("msg_id")}

    monkeypatch.setattr(mp_stats, "fetch_article_interactions", fake_fetch)
    saved = []
    monkeypatch.setattr(mp_stats, "save_interactions",
                        lambda aid, items, meta=None:
                        saved.append((aid, len(items))) or len(items))
    return sent, saved


def test_maybe_interactions_skips_done_and_old(monkeypatch, tmp_path):
    """已采过的篇目、超出天数窗口的旧文都要跳过，不能白打接口。"""
    # ★ ref_date 不能写死日期：写死会被 days 窗口过滤, 到某个日期后必然假失败
    today = time.strftime("%Y/%m/%d")
    today_rows = [{"msg_id": 1, "item_idx": 1, "title": "今天", "ref_date": today},
                  {"msg_id": 2, "item_idx": 1, "title": "采过", "ref_date": today},
                  {"msg_id": 3, "item_idx": 1, "title": "很旧", "ref_date": "2026/01/01"}]
    sent, saved = _patch_interactions_env(
        monkeypatch, tmp_path, rows_by_acct={1: today_rows},
        done_keys={1: {(2, 1)}}, accts=[_Acct(1)])
    res = mp_stats.maybe_interactions(days=3, min_interval=0)
    assert sent == [(1, [1])]          # 只拉没采过且在窗口内的
    assert saved == [(1, 1)]
    assert res["accounts"] == 1 and res["saved"] == 1
    assert mp_stats._read_state().get("last_interactions")


def test_maybe_interactions_reuses_rows_without_refetch(monkeypatch, tmp_path):
    """传入 rows_by_acct 时必须完全复用，不能再打一遍渠道接口（13 号×7 次）。"""
    sent, saved = _patch_interactions_env(
        monkeypatch, tmp_path, rows_by_acct={1: []}, done_keys={}, accts=[_Acct(1)])
    called = []

    def boom(acct, days=30, **kw):
        called.append(acct.id)
        raise AssertionError("不应该再拉一次文章列表")

    monkeypatch.setattr(mp_stats, "fetch_article_stats", boom)
    reuse = {1: [{"msg_id": 9, "item_idx": 1, "title": "t",
                  "ref_date": time.strftime("%Y/%m/%d"), "total": 5, "channels": {}}]}
    res = mp_stats.maybe_interactions(days=3, min_interval=0, rows_by_acct=reuse)
    assert called == []
    assert sent == [(1, [9])]
    assert res["accounts"] == 1 and res["saved"] == 1


def test_maybe_interactions_respects_max_age(monkeypatch, tmp_path):
    """距上次不到 max_age_h 就直接返回 None，一次接口都不打。"""
    from config import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "db_path",
                        str(tmp_path / "gzhzdfw.db"), raising=False)
    mp_stats._write_state(last_interactions=mp_stats.time.time())
    sent, _saved = _patch_interactions_env(
        monkeypatch, tmp_path, rows_by_acct={1: []}, done_keys={}, accts=[_Acct(1)])
    assert mp_stats.maybe_interactions(days=3, max_age_h=20) is None
    assert sent == []


def test_maybe_interactions_no_state_when_all_fail(monkeypatch, tmp_path):
    """一个号都没拉到（全失败）时不写状态，下轮 cron 会自动重试。"""
    def boom(acct, days=30, **kw):
        raise RuntimeError("freq control")

    sent, _saved = _patch_interactions_env(
        monkeypatch, tmp_path, rows_by_acct={1: []}, done_keys={}, accts=[_Acct(1)])
    monkeypatch.setattr(mp_stats, "fetch_article_stats", boom)
    res = mp_stats.maybe_interactions(days=3, min_interval=0)
    assert res == {"accounts": 0, "fetched": 0, "saved": 0}
    assert not mp_stats._read_state().get("last_interactions")


# ---------------------------------------------------------------------------
# 快照写入的列保全（2026-11-23 实测过三个会把数据改坏的坑）
# ---------------------------------------------------------------------------
def _iso_db(tmp_path, monkeypatch):
    from config import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "db_path",
                        str(tmp_path / "gzhzdfw.db"), raising=False)
    from pipeline import memory

    return memory._conn()


_ROWS = [{"msg_id": 1, "item_idx": 1, "title": "标题", "ref_date": "2026/11/23",
          "total": 100, "channels": {0: 100}}]


def test_snapshot_upsert_keeps_interaction_columns(tmp_path, monkeypatch):
    """先采互动、后跑普通 stats 时，已采到的互动列不能被 REPLACE 抹成 NULL。

    真实触发路径：cron 先 maybe_import（写阅读快照），再 maybe_interactions；
    或者反过来 —— 用户手动先跑 `stats --interactions` 再跑普通 `stats`。
    """
    with _iso_db(tmp_path, monkeypatch) as _:
        pass
    mp_stats.save_interactions(1, {(1, 1): {"like": 5, "zaikan": 1, "share": 2, "comment": 0}})
    mp_stats.save_snapshots({1: _ROWS}, {1: 12})
    from pipeline import memory

    row = memory._conn().execute(
        "SELECT total_reads,like_cnt,share_cnt,total_friend_cnt FROM read_snapshots"
    ).fetchone()
    assert row["total_reads"] == 100      # 阅读更新了
    assert row["like_cnt"] == 5           # 互动没被抹掉
    assert row["share_cnt"] == 2
    assert row["total_friend_cnt"] == 12


def test_snapshot_upsert_keeps_friends_when_fetch_fails(tmp_path, monkeypatch):
    """粉丝数这次拉失败（None）时，保留上次采到的值，不能覆盖成 NULL。"""
    with _iso_db(tmp_path, monkeypatch) as _:
        pass
    mp_stats.save_snapshots({1: _ROWS}, {1: 148})
    mp_stats.save_snapshots({1: _ROWS}, {})          # 这次没拉到粉丝数
    from pipeline import memory

    assert memory._conn().execute(
        "SELECT total_friend_cnt FROM read_snapshots").fetchone()[0] == 148


def test_snapshot_real_zero_overwrites_previous_value(tmp_path, monkeypatch):
    """新采到真实的 0 必须能覆盖旧值 —— 0 不是 NULL，COALESCE 不能把它挡住。"""
    with _iso_db(tmp_path, monkeypatch) as _:
        pass
    mp_stats.save_interactions(1, {(1, 1): {"like": 5, "zaikan": 3}})
    mp_stats.save_snapshots({1: _ROWS}, {1: 12},
                            interactions={1: {(1, 1): {"like": 0, "zaikan": 0}}})
    from pipeline import memory

    row = memory._conn().execute(
        "SELECT like_cnt,zaikan_cnt FROM read_snapshots").fetchone()
    assert row["like_cnt"] == 0 and row["zaikan_cnt"] == 0


def test_interaction_report_dedupes_by_article(tmp_path, monkeypatch):
    """同一篇每天落一行快照，报表必须只算一次（取最近一次采到互动的）。"""
    c = _iso_db(tmp_path, monkeypatch)
    for d, reads, likes in (("2026-11-21", 50, 2), ("2026-11-22", 80, 4),
                            ("2026-11-23", 105, 5)):
        c.execute(
            "INSERT INTO read_snapshots(snap_date,account_id,msg_id,item_idx,title,"
            "ref_date,total_reads,like_cnt,zaikan_cnt,share_cnt,comment_cnt) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (d, 1, 111, 1, "同一篇", "2026/11/20", reads, likes, 0, 1, 0))
    c.commit()
    rep = mp_stats.interaction_report(account_id=1, days=30)
    assert len(rep) == 1
    assert rep[0]["reads"] == 105 and rep[0]["like"] == 5   # 最新快照


def test_interaction_report_skips_rows_without_reads(tmp_path, monkeypatch):
    """只知道互动、不知道阅读的行算不出互动率，不能混进排行。"""
    with _iso_db(tmp_path, monkeypatch) as _:
        pass
    mp_stats.save_interactions(1, {(9, 2): {"like": 3, "share": 1}},
                               meta={(9, 2): {"title": "真实标题",
                                              "ref_date": "2026/11/22"}})
    assert mp_stats.interaction_report(account_id=1, days=30) == []
    # 后续落阅读快照时，UPSERT 把阅读补上，报表就出来了
    mp_stats.save_snapshots({1: [{"msg_id": 9, "item_idx": 2, "title": "真实标题",
                                  "ref_date": "2026/11/22", "total": 50,
                                  "channels": {7: 50}}]})
    rep = mp_stats.interaction_report(account_id=1, days=30)
    assert len(rep) == 1 and rep[0]["reads"] == 50 and rep[0]["rate"] == 0.08


def test_daily_reads_persisted_and_decay_profile(tmp_path, monkeypatch):
    """单篇每日序列必须落库，否则"一次请求得完整衰减曲线"这句是空话。"""
    c = _iso_db(tmp_path, monkeypatch)
    it = {"like": 1, "daily": [
        {"date": "2026-11-20", "scene": 9999, "read": 20},
        {"date": "2026-11-21", "scene": 9999, "read": 80},
        {"date": "2026-11-20", "scene": 0, "read": 5},      # 渠道行要忽略
    ]}
    rows = [{"msg_id": 1, "item_idx": 1, "title": "t",
             "ref_date": "2026/11/20", "total": 100, "channels": {}}]
    mp_stats.save_snapshots({1: rows}, {1: 3}, interactions={1: {(1, 1): it}})
    raw = c.execute("SELECT daily_reads FROM read_snapshots").fetchone()[0]
    assert json.loads(raw) == {"2026-11-20": 20, "2026-11-21": 80}
    prof = mp_stats.decay_profile(account_id=1, days=30)
    assert prof["samples"] == 1
    assert prof["by_day"] == {0: 20, 1: 80}
    assert prof["peak_day"] == {1: 1}


def test_decay_profile_median_across_articles(tmp_path, monkeypatch):
    """多篇时每一天取中位数，而不是求和 —— 求和会被高阅读篇带偏。"""
    c = _iso_db(tmp_path, monkeypatch)
    for mid, daily in ((101, {"2026-11-20": 7, "2026-11-21": 57}),
                       (102, {"2026-11-20": 20, "2026-11-21": 80}),
                       (103, {"2026-11-20": 50, "2026-11-21": 40})):
        c.execute(
            "INSERT INTO read_snapshots(snap_date,account_id,msg_id,item_idx,"
            "title,ref_date,total_reads,daily_reads) VALUES (?,?,?,?,?,?,?,?)",
            ("2026-11-23", 1, mid, 1, f"文{mid}", "2026/11/20",
             sum(daily.values()), json.dumps(daily)))
    c.commit()
    # 坏数据（ref_date 无法解析）算不出第几天，不能计入 samples
    c.execute(
        "INSERT INTO read_snapshots(snap_date,account_id,msg_id,item_idx,"
        "title,ref_date,total_reads,daily_reads) VALUES (?,?,?,?,?,?,?,?)",
        ("2026-11-23", 1, 104, 1, "坏文", "", 100, json.dumps(daily)))
    c.commit()
    prof = mp_stats.decay_profile(account_id=1, days=30)
    assert prof["samples"] == 3
    assert prof["by_day"] == {0: 20, 1: 57}   # 中位，不是 77/177
    # 101/102 峰值在 Day1（57/80 都大于各自 Day0）；103 的峰值在 Day0（50>40）
    assert prof["peak_day"] == {0: 1, 1: 2}


def test_interaction_report_carries_quality_fields(tmp_path, monkeypatch):
    """报表要带完读率/收藏/涨粉/粉丝数——只给互动率会得出错误结论。"""
    c = _iso_db(tmp_path, monkeypatch)
    raw = {"article_data_new": {"finished_read_pv_ratio": 0.7333,
                                "collection_uv": 3, "follow_after_read_uv": 2,
                                "avg_article_read_time": 38}}
    c.execute(
        "INSERT INTO read_snapshots(snap_date,account_id,msg_id,item_idx,title,"
        "ref_date,total_reads,total_friend_cnt,like_cnt,zaikan_cnt,share_cnt,"
        "comment_cnt,interaction_raw) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("2026-11-23", 1, 7, 1, "t", "2026/11/20", 100, 150, 1, 0, 8, 0,
         json.dumps(raw)))
    c.commit()
    r = mp_stats.interaction_report(account_id=1, days=30)[0]
    assert r["finish_ratio"] == 0.733
    assert r["collection"] == 3 and r["follow_after"] == 2
    assert r["avg_read_time"] == 38 and r["friends"] == 150
    assert r["rate"] == 0.09


def test_save_interactions_fills_title_on_missing_row(tmp_path, monkeypatch):
    """当天还没落阅读快照时，用 meta 补 title/ref_date，避免空标题幽灵行。"""
    with _iso_db(tmp_path, monkeypatch) as _:
        pass
    mp_stats.save_interactions(1, {(9, 2): {"like": 3}},
                               meta={(9, 2): {"title": "真实标题",
                                              "ref_date": "2026/11/22"}})
    from pipeline import memory

    row = memory._conn().execute(
        "SELECT title,ref_date,total_reads FROM read_snapshots").fetchone()
    assert row["title"] == "真实标题" and row["ref_date"] == "2026/11/22"
    assert row["total_reads"] is None    # 不知道阅读数就写 NULL，不写 0
