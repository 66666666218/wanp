"""题材级热度聚合（2026-11-24 麦穗事故）。

背景：`heat.measure()` 按盘链算，一个热点被 15 个号追发时每个号各用自己的
盘链 → 每条链 authors=1 → 拥挤度惩罚 `1/(1+0.30*max(0,authors-2))` 永远满值
→ 全库都在追的过气题材在盘链层被判"加速期"，系统继续出稿。

这些用例锁住三件事：
1. 标题变体必须并回同一个题材键（本地走 entity_key，云端自带抽取）；
2. 前缀回卷不能把 `2026` 这类纯年份键当父键（中文门槛）；
3. `topic_over` 三条判据缺一不可，且采集塌方时不给结论。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from pipeline import heat
from server.cloud_data import heat as cloud_heat

NOW = datetime(2026, 11, 24, 12, 0, 0)

#: 实测来自 redian 的 5 个标题变体，全部属于「麦穗与羊」
MAISUI_TITLES = [
    "麦穗与羊 原稿 【可下载】",
    "麦穗与羊｜原稿未删版，看哭了多少人【入口自取】",
    "近期超火《麦穗与羊》原稿（可下载）",
    "麦穗与羊原稿PDF哪里找？未删版自取入口在这",
    "麦穗与羊｜吾愿：我和你，都是自由的。  【自取】",
]


@pytest.fixture(autouse=True)
def _clean():
    heat.clear_cache()
    cloud_heat.clear_cache()
    yield
    heat.clear_cache()
    cloud_heat.clear_cache()


def _feed_topic(posts_by_key: dict[str, list[datetime]],
                resolve: dict[str, str] | None = None):
    """把题材索引塞进模块缓存，绕过 redian（与 test_heat._feed 同思路）。"""
    idx = {k: [(t, f"号{i}") for i, t in enumerate(v)]
           for k, v in posts_by_key.items()}
    allt = sorted(t for v in posts_by_key.values() for t in v)
    heat._CACHE["topic"] = (float("inf"), idx, resolve or {})
    heat._CACHE["idx"] = (float("inf"), {})
    heat._CACHE["all"] = (float("inf"), allt * 40)


def _corpus_healthy(now: datetime, per_day: int = 60) -> list[datetime]:
    out = []
    for d in range(14):
        base = now - timedelta(days=d, hours=1)
        out.extend(base - timedelta(minutes=i * 3) for i in range(per_day))
    return out


# ---------- 1. 题材键归并 ----------

@pytest.mark.parametrize("title", MAISUI_TITLES)
def test_local_topic_key_merges_maisui_variants(title):
    """本地走实体台账，5 个变体必须归到「麦穗与羊」(回卷前的前缀)。"""
    k = heat.topic_key(title)
    assert k.startswith("麦穗与羊"), k


@pytest.mark.parametrize("title", MAISUI_TITLES)
def test_cloud_topic_key_merges_maisui_variants(title):
    """云端不能 import pipeline.entity，自带的抽取必须给出同样的前缀。"""
    k = cloud_heat.topic_key(title)
    assert k.startswith("麦穗与羊"), k


def test_cloud_variants_rollup_into_one_topic():
    """101 篇的实测分布：所有碎片键回卷成同一个题材键。"""
    raw = {k: [NOW] * n for k, n in (
        ("麦穗与羊", 28), ("麦穗与羊看哭了多少人", 14),
        ("麦穗与羊视频看哭了多少人", 12), ("麦穗与羊和视频看哭了多少人", 12),
        ("麦穗与羊看哭了多少人看完爆哭", 11), ("麦穗与羊看哭了", 8),
        ("麦穗与羊原文", 3), ("麦穗与羊来了", 2),
    )}
    resolve = cloud_heat._rollup(raw)
    assert set(resolve.values()) == {"麦穗与羊"}


def test_local_rollup_merges_fragments():
    raw = {"麦穗与羊": [NOW] * 75, "麦穗与羊原稿": [NOW] * 10,
           "麦穗与羊原稿未删版视频": [NOW] * 12}
    resolve = heat._rollup(raw)
    assert set(resolve.values()) == {"麦穗与羊"}


def test_rollup_rejects_pure_year_parent():
    """`2026` 这种纯年份键在全库有几千篇，不能当父键吞掉整个库。"""
    raw = {"2026": [NOW] * 3000, "2026教资备考资料": [NOW] * 3}
    for mod in (heat, cloud_heat):
        resolve = mod._rollup(raw)
        assert resolve["2026教资备考资料"] == "2026教资备考资料"
        assert resolve["2026"] == "2026"


def test_short_topic_key_is_rejected():
    for mod in (heat, cloud_heat):
        assert mod.topic_key("资料") == ""
        assert mod.topic_key("") == ""


# ---------- 1b. 云端抽取的两个漏网（2026-11-25）----------

def test_cloud_book_title_with_only_generic_words_falls_back_to_outside():
    """书名号里全是通用词时，资源名在书名号**外面**，不能返回空串。

    ★ 原实现直接 `return ""` → 归不到题材 → 没有题材就没有 `topic_over` 拦截。
      实测「花少2人格测试《直达免费链接入口》」是我们阅读 1457 的爆款，
      云端因此完全漏拦。
    """
    k = cloud_heat.topic_key("花少2人格测试《直达免费链接入口》")
    assert k.startswith("花少2人格测试"), k


def test_cloud_topic_key_strips_date_version_tail():
    """`…9.13` 这类版本号必须剥掉，否则同一题材被切碎成 1 篇 1 条。

    碎片永远够不到 `posts >= TOPIC_OVER_POSTS`，拦截会**静默失效**。
    ★ 必须在归一（去标点）之前剥：`_TOPIC_NOISE` 会把 `9.13` 的点去掉变成
      `913`，粘在键尾就再也分不出来了。
    """
    a = cloud_heat.topic_key("星火外卖骑手端…9.13")
    b = cloud_heat.topic_key("星火外卖骑手端…9.12")
    assert a == b, (a, b)
    assert a.startswith("星火外卖骑手端"), a
    assert "9" not in a, "日期版本号不能粘在键尾"


def test_cloud_topic_key_strips_tail_noise():
    """语气词在去标点之后剥 —— 它们本身是汉字，`_TOPIC_NOISE` 吃不掉。"""
    assert cloud_heat.topic_key("情侣默契问卷入口来啦") == "情侣默契问卷"


# ---------- 2. 公式一致性 ----------

def test_measure_topic_uses_same_formula_as_measure():
    """同一份时间表，题材口径与盘链口径必须算出同样的分数。"""
    posts = [NOW - timedelta(days=6), NOW - timedelta(days=5, hours=3),
             NOW - timedelta(hours=20), NOW - timedelta(hours=4)]
    _feed_topic({"麦穗与羊": posts})
    th = heat.measure_topic("《麦穗与羊》原稿（可下载保存）", now=NOW)
    heat._CACHE["idx"] = (float("inf"), {"rk": [(t, f"号{i}") for i, t in enumerate(posts)]})
    rh = heat.measure("rk", now=NOW)
    assert th.posts == rh.posts == 4
    assert th.authors == rh.authors == 4
    assert (th.accel, th.remaining, th.score) == (rh.accel, rh.remaining, rh.score)
    assert "题材" in th.note and "题材" not in rh.note


def test_measure_topic_unknown_title_returns_empty():
    _feed_topic({"麦穗与羊": [NOW]})
    assert not heat.measure_topic("完全没出现过的标题", now=NOW)


# ---------- 3. 过气判据 ----------

def _over_heat(*, authors: int, posts: int, accel: float, conf: float = 1.0) -> heat.Heat:
    """直接构造 Heat —— 过气判据是纯函数，不该依赖时间表造数据。"""
    return heat.Heat(res_key="麦穗与羊", posts=posts, authors=authors,
                     accel=accel, conf=conf, score=1.1)


def test_topic_over_blocks_when_all_three_hold():
    h = _over_heat(authors=15, posts=101, accel=0.59)
    assert "吃尾气" in heat.topic_over("麦穗与羊", h)


@pytest.mark.parametrize("authors,posts,accel", [
    (7, 101, 0.59),     # 号数不足 → 少数号试水不算过气
    (15, 19, 0.59),     # 篇数不足 → 加速比没有统计意义
    (15, 101, 0.70),    # 加速比正好到门槛 → 还没停
    (15, 101, 1.8),     # 仍在加速
])
def test_topic_over_needs_all_three(authors, posts, accel):
    h = _over_heat(authors=authors, posts=posts, accel=accel)
    assert heat.topic_over("麦穗与羊", h) == ""


def test_topic_over_silent_when_collection_broken():
    """采集塌方时"近48h新增少"可能是没采到，不是没人发 —— 不给结论。"""
    h = _over_heat(authors=15, posts=101, accel=0.1, conf=0.0)
    assert heat.topic_over("麦穗与羊", h) == ""


def test_fresh_topic_is_not_blocked():
    """刚起势的题材（2 篇、2 个号）不该被拦。"""
    _feed_topic({"新出炉测试": [NOW - timedelta(hours=3), NOW - timedelta(hours=1)]})
    h = heat.measure_topic("新出炉测试入口", now=NOW)
    assert h.authors == 2 and h.posts == 2
    assert heat.topic_over("新出炉测试入口", h) == ""


def test_cloud_topic_over_matches_local_thresholds():
    assert cloud_heat.TOPIC_OVER_AUTHORS == heat.TOPIC_OVER_AUTHORS
    assert cloud_heat.TOPIC_OVER_POSTS == heat.TOPIC_OVER_POSTS
    assert cloud_heat.TOPIC_OVER_ACCEL == heat.TOPIC_OVER_ACCEL
    assert cloud_heat.MIN_PARENT_POSTS == heat.MIN_PARENT_POSTS
    assert cloud_heat.MIN_PARENT_CJK == heat.MIN_PARENT_CJK


# ---------- 4. 接入决策链 ----------

def _cloud_db_with_maisui(tmp_path, monkeypatch):
    """造一个「麦穗与羊被 15 个号追了 101 篇、已经减速」的 redian 快照。

    ★ 时间基准必须取**运行时**当前整点，不能钉死某个日期：`factors_from_raw`
      内部调 `cloud_heat` 时不给 `now`，用的是真实 `datetime.now()`。原先写死
      `2026-11-24 12:00` 的数据在 11-26 之后落到 48h 窗口之外，整库样本被判
      「采集塌方」(conf=0) → 不给题材结论 → 用例假失败（2026-11-26 实际踩到）。
      返回 `now`，调用方断言时用同一个基准。
    """
    import sqlite3

    p = tmp_path / "redian.db"
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    fmt = "%Y-%m-%d %H:%M:%S"
    titles = ["麦穗与羊", "麦穗与羊 原稿", "麦穗与羊原稿PDF哪里找",
              "《麦穗与羊》原稿（可下载）", "麦穗与羊看哭了多少人"]
    with sqlite3.connect(p) as c:
        c.executescript("""
        CREATE TABLE wechat_articles(
          id INTEGER PRIMARY KEY, title TEXT, publish_at TEXT,
          author TEXT, created_at TEXT);
        CREATE TABLE wechat_pan_links(article_id INTEGER, pan_url TEXT);
        """)
        aid = 0
        # 前 5 天密集（60 篇），近 2 天几乎停（6 篇）→ 加速比 < 0.7
        for i in range(66):
            aid += 1
            age_h = 24 * 5 if i < 60 else 24 * 5 + (i - 59) * 6
            ts = (now - timedelta(hours=age_h)).strftime(fmt)
            c.execute("INSERT INTO wechat_articles VALUES(?,?,?,?,?)",
                      (aid, titles[i % len(titles)], ts, f"号{i % 15}", ts))
            c.execute("INSERT INTO wechat_pan_links VALUES(?,?)",
                      (aid, f"https://pan.baidu.com/s/m{i}"))
        # 全库补充近期样本，避免被判成"采集塌方"
        for i in range(400):
            aid += 1
            ts = (now - timedelta(hours=i % 40)).strftime(fmt)
            c.execute("INSERT INTO wechat_articles VALUES(?,?,?,?,?)",
                      (aid, f"其它资源{i}", ts, f"号{i % 20}", ts))
            c.execute("INSERT INTO wechat_pan_links VALUES(?,?)",
                      (aid, f"https://pan.baidu.com/s/o{i}"))
    monkeypatch.setenv("REDIAN_DB", str(p))
    monkeypatch.delenv("CLOUD_DATA", raising=False)
    cloud_heat.clear_cache()
    return now


def test_cloud_heat_prefers_topic_over_res_key(tmp_path, monkeypatch):
    """盘链层每条链 authors=1（看不穿换链洗稿），题材层才能还原真实拥挤度。"""
    now = _cloud_db_with_maisui(tmp_path, monkeypatch)
    th = cloud_heat.measure_topic("麦穗与羊 原稿", now=now)
    assert th.authors == 15 and th.posts == 66
    rh = cloud_heat.measure("m0", now=now)
    assert rh.authors == 1
    assert cloud_heat.topic_over("麦穗与羊 原稿", th)


def test_factors_from_raw_blocks_over_topic_without_signal(tmp_path, monkeypatch):
    """安装版客户端本地没有 redian，题材拦截只能由云端给出，且必须是硬拦截。

    heat 权重只有 0.07：39.4→1.1 只拉低 2.7 分，被 supply/bench 一顶照样
    publish（实测麦穗 72.1 分放行）。所以它必须进 hard，而不是只降分。

    ★ 这个用例**故意不给 now**（`factors_from_raw` 也就拿不到），
      所以 fixture 必须按运行时当前时间造数 —— 详见 `_cloud_db_with_maisui`。
    """
    now = _cloud_db_with_maisui(tmp_path, monkeypatch)
    from server import factor_rules

    raw = {
        "title": "麦穗与羊 原稿", "content": "正文" * 200,
        "res_repost": 12, "repost": 12, "read_num": 0, "peer_read": 0,
        "my_pan_urls": ["https://pan.baidu.com/s/mine"],
        "pan_urls": ["https://pan.baidu.com/s/m0"], "res_key": "m0",
        "publish_at": (now - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S"),
        "history_titles": [],
        "signals": {},
    }
    factors, hard = factor_rules.factors_from_raw(raw, lambda t, c: ("allow", []))
    assert any("吃尾气" in b for b in hard), hard
    by = {f["key"]: f for f in factors}
    assert "题材「麦穗与羊」" in by["heat"]["note"]
