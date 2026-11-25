"""自有稿的反馈闭环（2026-11-25）。

这一层锁住三件事 —— 它们全都是**静默失效**过的：

1. `register_ours()` 从 `rewrite_tasks` 登记（`decisions` 是空表，靠不住）；
2. 登记时基线取当前扩散状态，不能写 0（否则首采把历史增量算成今天新增）；
3. `import_stats` 的阅读数必须回流到 `trend_watch.ours_read`（以前完全没有写入点）。
"""
from __future__ import annotations

import time

import pytest

from pipeline import trend
from pipeline.trend import Snap


@pytest.fixture(autouse=True)
def _tmpdb(tmp_path, monkeypatch):
    import config.settings as cs
    monkeypatch.setattr(cs.settings, "db_path", str(tmp_path / "t.db"))
    yield


@pytest.fixture
def fake_signals(monkeypatch):
    state = {"snaps": {}, "xianyu": 0}
    monkeypatch.setattr(trend, "snapshots", lambda: state["snaps"])
    monkeypatch.setattr(trend, "_xianyu_n", lambda title: state["xianyu"])
    return state


def _seed_task(article_id: int, title: str, res_key: str = "rk1",
               score: float = 88.0, age_h: float = 1.0,
               account_id: int = 0, variant_no: int = 0) -> int:
    """插一条洗稿记录。variant_no 留 0 = 自动取该 article 的下一个变体号。"""
    from core import db
    now = time.time()
    with db.connect() as c:
        if not variant_no:
            r = c.execute("SELECT COALESCE(MAX(variant_no),0)+1 FROM rewrite_tasks "
                          "WHERE article_id=?", (article_id,)).fetchone()
            variant_no = int(r[0])
        cur = c.execute(
            """INSERT INTO rewrite_tasks (article_id, variant_no, new_title, res_key,
                 orig_score, account_id, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,'drafted',?,?)""",
            (article_id, variant_no, title, res_key, score, account_id,
             now - age_h * 3600, now - age_h * 3600))
        c.commit()
        return int(cur.lastrowid)


# ---------- 登记 ----------

def test_register_ours_picks_up_rewrite_tasks(fake_signals):
    _seed_task(2598, "麦穗与羊 原稿")
    _seed_task(2599, "后会有期人格测试")

    ids = trend.register_ours()

    assert sorted(ids) == [2598, 2599]
    rows = {r["article_id"]: r for r in trend.listing(limit=10)}
    assert rows[2598]["title"] == "麦穗与羊 原稿"
    assert rows[2598]["score"] == 88.0
    assert rows[2598]["band"] == "A"


def test_register_ours_uses_current_state_as_baseline(fake_signals):
    """基线必须是**当前**扩散状态 —— 写 0 会把几十篇历史算成今天新增。"""
    fake_signals["snaps"] = {"rk1": Snap(res_key="rk1", posts=41, authors=9)}
    fake_signals["xianyu"] = 7
    _seed_task(2598, "麦穗与羊 原稿")

    trend.register_ours()

    row = trend.listing(limit=1)[0]
    assert (row["base_posts"], row["base_authors"], row["base_xianyu"]) == (41, 9, 7)


def test_register_ours_skips_nurture_rows(fake_signals):
    """养号稿 article_id<=0，没有资源身份，不进趋势台账。"""
    _seed_task(0, "养号稿")
    _seed_task(-12, "另一种养号稿")
    _seed_task(2598, "真资源稿")

    assert trend.register_ours() == [2598]


def test_register_ours_skips_empty_titles(fake_signals):
    _seed_task(2598, "   ")
    assert trend.register_ours() == []


def test_register_ours_respects_days_window(fake_signals):
    _seed_task(1, "很老的稿子", age_h=24 * 60)
    _seed_task(2, "新稿子", age_h=1)

    assert trend.register_ours(days=30) == [2]


def test_register_ours_is_idempotent(fake_signals):
    _seed_task(2598, "麦穗与羊 原稿")
    trend.register_ours()
    fake_signals["snaps"] = {"rk1": Snap(res_key="rk1", posts=5, authors=2)}
    trend.register_ours()

    rows = trend.listing(limit=10)
    assert len(rows) == 1, "重复登记不能多出一行"
    assert rows[0]["base_posts"] == 5, "基线要在再次登记时刷新"


def test_register_ours_keeps_existing_score_when_new_is_lower(fake_signals):
    """同一篇先有高分再有低分（换了变体），分数不能被打低。"""
    _seed_task(2598, "麦穗与羊 原稿", score=95.0)
    trend.register_ours()
    _seed_task(2598, "麦穗与羊 原稿", score=60.0)
    trend.register_ours()

    assert trend.listing(limit=1)[0]["score"] == 95.0


def test_register_ours_keeps_res_key_when_new_row_has_none(fake_signals):
    _seed_task(2598, "麦穗与羊 原稿", res_key="rk-good")
    trend.register_ours()
    _seed_task(2598, "麦穗与羊 原稿", res_key="")
    trend.register_ours()

    assert trend.listing(limit=1)[0]["res_key"] == "rk-good"


# ---------- 采样轮转 ----------

def test_pending_orders_by_least_recently_sampled(fake_signals):
    """采样必须轮转 —— 只按分数取头部会让尾部永远采不到。"""
    _seed_task(1, "高分稿", score=99.0)
    _seed_task(2, "低分稿", score=61.0)
    trend.register_ours()

    from core import db
    with db.connect() as c:
        c.execute("UPDATE trend_watch SET last_sampled_at=? WHERE article_id=1",
                  (time.time(),))
        c.commit()

    assert [r["article_id"] for r in trend.pending(limit=5)] == [2, 1]


def test_last_sample_at_is_global_not_from_top_n(fake_signals):
    """只看前 N 条会得出"刚采过 → 整体跳过"，让尾部永远僵死。"""
    _seed_task(1, "高分稿", score=99.0)
    _seed_task(2, "低分稿", score=61.0)
    trend.register_ours()

    assert trend.last_sample_at() == 0.0, "登记后还没采过"

    from core import db
    with db.connect() as c:
        c.execute("UPDATE trend_watch SET last_sampled_at=? WHERE article_id=2",
                  (time.time(),))
        c.commit()

    assert trend.last_sample_at() > 0, "低分那篇采过也算采过"


# ---------- redian 读失败 ----------

def test_sample_skips_entire_round_when_redian_unreadable(fake_signals, monkeypatch):
    """redian 读失败必须整轮不采 —— 否则每条都记成大负数增量并清零基线。

    实测过的破坏链：读失败 → snapshots 空 → new_posts = 0 - 历史篇数（负数）
    → base_posts 被重置成 0 → 下一轮成功采样产生等量假暴涨。
    整条时间序列被污染，报告层完全看不出来源。
    """
    _seed_task(2598, "麦穗与羊 原稿", res_key="rk1")
    fake_signals["snaps"] = {"rk1": Snap(res_key="rk1", posts=30, authors=8)}
    trend.register_ours()

    # 模拟 redian 读失败
    monkeypatch.setattr(trend, "snapshots", lambda: None)
    assert trend.sample() == 0

    from core import db
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM trend_samples").fetchone()[0] == 0
        # 基线不能被清零
        assert c.execute("SELECT base_posts FROM trend_watch").fetchone()[0] == 30


def test_register_ours_does_not_clobber_baseline_when_redian_unreadable(
        fake_signals, monkeypatch):
    _seed_task(2598, "麦穗与羊 原稿", res_key="rk1")
    fake_signals["snaps"] = {"rk1": Snap(res_key="rk1", posts=30)}
    trend.register_ours()

    monkeypatch.setattr(trend, "snapshots", lambda: None)
    trend.register_ours()

    assert trend.listing(limit=1)[0]["base_posts"] == 30


# ---------- 报告的稀释 ----------

def test_report_bands_ignore_samples_without_observation_window(fake_signals):
    """刚登记、只采过 1 次的条目增量恒为 0，不能混进分档均值把结论稀释掉。

    实测踩过：183 条 A 档里 22 条可评估，被其余 161 条 0 增量稀释后
    A 档"新增文章 1.2"，看起来像分数方向打反了，其实只是还没采第二轮。
    """
    from core import db

    _seed_task(1, "真的扩散了", res_key="ra", score=90.0)
    _seed_task(2, "刚登记还没第二轮", res_key="rb", score=90.0)
    trend.register_ours()

    now = time.time()
    with db.connect() as c:
        wa = c.execute("SELECT id FROM trend_watch WHERE article_id=1").fetchone()["id"]
        for ts, posts in ((now - 86400, 0), (now, 30)):
            c.execute("""INSERT INTO trend_samples (watch_id, posts, authors, xianyu,
                         new_posts, new_authors, d_xianyu, hours, rate, sampled_at)
                         VALUES (?,?,0,0,0,0,0,24,0,?)""", (wa, posts, ts))
        wb = c.execute("SELECT id FROM trend_watch WHERE article_id=2").fetchone()["id"]
        c.execute("""INSERT INTO trend_samples (watch_id, posts, authors, xianyu,
                     new_posts, new_authors, d_xianyu, hours, rate, sampled_at)
                     VALUES (?,0,0,0,0,0,0,0,0,?)""", (wb, now))
        c.commit()

    rep = trend.report(min_hours=6)
    a = next(b for b in rep.bands if b.band == "A")
    assert a.n == 1, "只有凑够观察窗的那条参与分档统计"
    assert a.posts_gain == 30.0


# ---------- 阅读数回流 ----------

def _watch(article_id: int, title: str) -> None:
    from core import db
    with db.connect() as c:
        c.execute(
            """INSERT INTO trend_watch (article_id, res_key, title, author, score,
                 band, base_posts, base_authors, base_xianyu, base_read, samples,
                 registered_at, last_sampled_at)
               VALUES (?,?,?,'',0,'',0,0,0,0,0,?,0)""",
            (article_id, "rk1", title, time.time()))
        c.commit()


def test_backfill_ours_read_writes_article_id():
    from publishers.mp_stats import _backfill_ours_read

    _watch(2598, "麦穗与羊 原稿")
    assert _backfill_ours_read([(2598, 87)]) == 1
    assert trend.listing(limit=1)[0]["ours_read"] == 87


def test_backfill_ours_read_keeps_the_max():
    """同一篇被多号发过，取最高 —— 问的是"最好能跑到多少"。"""
    from publishers.mp_stats import _backfill_ours_read

    _watch(2598, "麦穗与羊 原稿")
    _backfill_ours_read([(2598, 87)])
    _backfill_ours_read([(2598, 12)])

    assert trend.listing(limit=1)[0]["ours_read"] == 87


def test_backfill_ours_read_counts_only_real_changes():
    from publishers.mp_stats import _backfill_ours_read

    _watch(2598, "麦穗与羊 原稿")
    assert _backfill_ours_read([(2598, 87)]) == 1
    assert _backfill_ours_read([(2598, 87)]) == 0, "没变高就不该报更新"
    assert _backfill_ours_read([(2598, 120)]) == 1


def test_backfill_ours_read_ignores_unknown_articles():
    from publishers.mp_stats import _backfill_ours_read

    _watch(2598, "麦穗与羊 原稿")
    assert _backfill_ours_read([(999999, 500)]) == 0


def test_backfill_ours_read_empty_is_safe():
    from publishers.mp_stats import _backfill_ours_read

    assert _backfill_ours_read([]) == 0
