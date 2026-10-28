"""趋势观测层的离线测试(不碰 redian、不联网)。"""
from __future__ import annotations

import time

import pytest

from pipeline import trend
from pipeline.trend import Snap, band_of, spearman


@pytest.fixture(autouse=True)
def _tmpdb(tmp_path, monkeypatch):
    import config.settings as cs
    monkeypatch.setattr(cs.settings, "db_path", str(tmp_path / "t.db"))
    yield


@pytest.fixture
def fake_signals(monkeypatch):
    """可控信号源: 改 state 就能模拟"扩散了/没扩散"。"""
    state = {"snaps": {}, "xianyu": 0}

    monkeypatch.setattr(trend, "snapshots", lambda: state["snaps"])
    monkeypatch.setattr(trend, "_xianyu_n", lambda title: state["xianyu"])
    return state


def _seed_decision(aid: int, score: float, res_key: str = "abc") -> None:
    from core import db
    with db.connect() as c:
        c.execute("""INSERT INTO decisions (article_id, account_id, title, res_key,
                     score, action, created_at) VALUES (?,0,?,?,?,'publish',?)""",
                  (aid, f"标题{aid}", res_key, score, time.time()))
        c.commit()


# ---------- 档位切分 ----------

@pytest.mark.parametrize("score,expect", [
    (100, "A"), (80.0, "A"), (79.9, "B"), (70.0, "B"), (69.9, "C"),
    (62, "C"), (0, "C"), (None, "C"),
])
def test_band_of(score, expect):
    assert band_of(score) == expect


# ---------- 秩相关 ----------

def test_spearman_perfect_positive():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)


def test_spearman_perfect_negative():
    assert spearman([1, 2, 3, 4], [40, 30, 20, 10]) == pytest.approx(-1.0)


def test_spearman_too_few_is_zero():
    assert spearman([1, 2], [5, 6]) == 0.0
    assert spearman([], []) == 0.0


def test_spearman_handles_ties():
    """并列取平均秩 —— 不能除零, 也不能给出荒谬值。"""
    v = spearman([1, 1, 2], [5, 5, 9])
    assert -1.0 <= v <= 1.0


# ---------- 登记 ----------

def test_register_uses_current_state_as_baseline(fake_signals):
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=14, authors=2, read_max=12)}
    fake_signals["xianyu"] = 33
    _seed_decision(2598, 85.0)

    ids = trend.register(limit=5)

    assert ids == [2598]
    row = trend.listing(limit=5)[0]
    assert row["base_posts"] == 14
    assert row["base_authors"] == 2
    assert row["base_xianyu"] == 33
    assert row["band"] == "A", "85 分应当是 A 档"


def test_register_is_idempotent_and_refreshes_band(fake_signals):
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=3)}
    _seed_decision(2598, 65.0)
    trend.register(limit=5)
    assert trend.listing(limit=5)[0]["band"] == "C"

    # 同一篇又被判了一次、分数变高 → 档位要跟着更新, 不能多出一行
    _seed_decision(2598, 88.0)
    trend.register(limit=5)
    rows = trend.listing(limit=5)
    assert len(rows) == 1
    assert rows[0]["band"] == "A"


def test_register_respects_min_score(fake_signals):
    _seed_decision(1, 40.0)
    _seed_decision(2, 90.0)
    ids = trend.register(limit=10, min_score=80)
    assert ids == [2]


# ---------- 采样 ----------

def test_sample_reports_delta_against_baseline(fake_signals):
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=10, authors=1)}
    _seed_decision(1, 85.0)
    trend.register(limit=5)

    # 扩散了: 多了 4 篇文章、1 个号
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=14, authors=2)}
    n = trend.sample()
    assert n == 1

    from core import db
    with db.connect() as c:
        s = c.execute("SELECT * FROM trend_samples").fetchone()
    assert s["new_posts"] == 4
    assert s["new_authors"] == 1


def test_sample_rate_is_zero_when_window_too_short(fake_signals):
    """观察窗不足 1 小时必须给 0 —— 分母趋零会把噪声放大成天文数字。"""
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=1)}
    _seed_decision(1, 85.0)
    trend.register(limit=5)

    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=9)}
    trend.sample()      # 紧接着采第二次, 间隔秒级

    from core import db
    with db.connect() as c:
        s = c.execute("SELECT * FROM trend_samples ORDER BY id DESC LIMIT 1").fetchone()
    assert s["new_posts"] == 8
    assert s["rate"] == 0.0, "窗口太短时不许给速率"


def test_sample_updates_baseline_so_deltas_dont_double_count(fake_signals):
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=10)}
    _seed_decision(1, 85.0)
    trend.register(limit=5)
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=12)}
    trend.sample()
    trend.sample()      # 状态没变, 第二次增量必须是 0

    from core import db
    with db.connect() as c:
        rows = list(c.execute("SELECT new_posts FROM trend_samples ORDER BY id"))
    assert [r["new_posts"] for r in rows] == [2, 0]
    assert trend.listing(limit=1)[0]["base_posts"] == 12


# ---------- 报告 ----------

def test_report_says_too_early_when_no_second_sample(fake_signals):
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=5)}
    _seed_decision(1, 85.0)
    trend.register(limit=5)

    rep = trend.report()
    assert rep.ready == 0
    assert "为时过早" in rep.note
    assert rep.rho == 0.0


def test_report_computes_rho_and_bands(fake_signals, monkeypatch):
    """三条样本、间隔足够 → 该给相关系数。"""
    fake_signals["snaps"] = {f"r{i}": Snap(res_key=f"r{i}", posts=0) for i in range(3)}
    for i, score in enumerate((90.0, 75.0, 63.0)):
        _seed_decision(i + 1, score, res_key=f"r{i}")
    trend.register(limit=10)

    # 分数越高, 实际扩散越快 → ρ 应当接近 +1
    gains = {0: 9, 1: 4, 2: 1}
    from core import db
    now = time.time()
    with db.connect() as c:
        for i in range(3):
            w = c.execute("SELECT id FROM trend_watch WHERE article_id=?",
                          (i + 1,)).fetchone()
            g = gains[i]
            # 首采
            c.execute("""INSERT INTO trend_samples (watch_id, posts, authors, xianyu,
                         new_posts, new_authors, d_xianyu, hours, rate, sampled_at)
                         VALUES (?,0,0,0,0,0,0,0,0,?)""", (w["id"], now - 86400))
            # 末采(24h 后, 增量 g 篇)
            c.execute("""INSERT INTO trend_samples (watch_id, posts, authors, xianyu,
                         new_posts, new_authors, d_xianyu, hours, rate, sampled_at)
                         VALUES (?,?,0,0,?,0,0,24,?,?)""",
                      (w["id"], g, g, g / 1.0, now))
        c.commit()

    rep = trend.report(min_hours=6)
    assert rep.ready == 3
    assert rep.rho == pytest.approx(1.0)
    assert [b.band for b in rep.bands] == ["A", "B", "C"]
    a = next(b for b in rep.bands if b.band == "A")
    c_ = next(b for b in rep.bands if b.band == "C")
    assert a.posts_gain > c_.posts_gain


def test_report_low_sample_warns_but_still_reports(fake_signals):
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=0)}
    _seed_decision(1, 85.0)
    trend.register(limit=5)
    from core import db
    now = time.time()
    with db.connect() as c:
        w = c.execute("SELECT id FROM trend_watch").fetchone()
        for ts in (now - 86400, now):
            c.execute("""INSERT INTO trend_samples (watch_id, posts, new_posts,
                         hours, rate, sampled_at) VALUES (?,0,0,24,0,?)""",
                      (w["id"], ts))
        c.commit()

    rep = trend.report(min_hours=6)
    assert rep.ready == 1
    assert "样本" in rep.note


# ---------- 我们自己的阅读数(闭环那一格) ----------

def test_ingest_own_read_roundtrip(fake_signals):
    fake_signals["snaps"] = {"abc": Snap(res_key="abc", posts=3)}
    _seed_decision(2598, 85.0)
    trend.register(limit=5)

    assert trend.ingest_own_read(2598, 87) is True
    assert trend.listing(limit=5)[0]["ours_read"] == 87
    assert trend.ingest_own_read(999999, 1) is False


def test_trend_repo_never_touches_redian_for_writes():
    """铁律: 趋势层对 redian 只读。"""
    import inspect
    src = inspect.getsource(trend)
    for bad in ("INSERT INTO wechat", "UPDATE wechat", "DELETE FROM wechat",
                "DROP TABLE wechat"):
        assert bad not in src
