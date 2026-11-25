"""热度窗口测试(离线: 直接喂发布时间表, 不碰 redian)。"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from pipeline import heat
from pipeline.heat import Heat, cum_ratio, score_of, stage_of, verdict

NOW = datetime(2026, 10, 21, 12, 0, 0)


@pytest.fixture(autouse=True)
def _clean():
    heat.clear_cache()
    yield
    heat.clear_cache()


def _feed(monkeypatch, posts_by_res: dict[str, list[datetime]],
          corpus: list[datetime] | None = None):
    """把发布时间表塞进模块缓存, 绕过 redian。"""
    idx = {k: [(t, f"号{i}") for i, t in enumerate(v)] for k, v in posts_by_res.items()}
    allt = [t for v in posts_by_res.values() for t in v] + (corpus or [])
    allt.sort()
    heat._CACHE["idx"] = (float("inf"), idx)     # ttl 巨大 = 永不过期
    heat._CACHE["all"] = (float("inf"), allt)


def _corpus_healthy(now: datetime, per_day: int = 60) -> list[datetime]:
    """造一个"采集正常"的全库: 近 14 天每天 per_day 篇。"""
    out = []
    for d in range(14):
        base = now - timedelta(days=d, hours=1)
        for i in range(per_day):
            out.append(base - timedelta(minutes=i * 3))
    return out


# ---------- 生命周期曲线 ----------

@pytest.mark.parametrize("age,lo,hi", [
    (0, 0.0, 0.15), (1, 0.20, 0.30), (4, 0.45, 0.55), (10, 0.80, 0.90), (14, 0.99, 1.0),
    (30, 1.0, 1.0), (-5, 0.0, 0.15),
])
def test_cum_ratio_interpolates(age, lo, hi):
    assert lo <= cum_ratio(age) <= hi


def test_cum_ratio_is_monotonic():
    prev = -1
    for a in [x / 2 for x in range(0, 40)]:
        v = cum_ratio(a)
        assert v >= prev - 1e-9
        prev = v


# ---------- 公式 ----------

def test_score_peaks_for_fresh_accelerating():
    fresh = Heat(remaining=0.74, accel=2.0, authors=1, demand_n=1.0)
    stale = Heat(remaining=0.05, accel=0.2, authors=6, demand_n=0.2)
    assert score_of(fresh) > score_of(stale)
    assert score_of(fresh) >= 60


def test_score_penalises_crowding():
    """拥挤度看的是"多少号在发", 不是"48小时几篇"。"""
    a = Heat(remaining=0.7, accel=2.0, authors=2, demand_n=1.0)
    b = Heat(remaining=0.7, accel=2.0, authors=9, demand_n=1.0)
    assert score_of(a) > score_of(b)


def test_score_without_demand_is_lower_but_not_zero():
    low = Heat(remaining=0.7, accel=2.0, authors=1, demand_n=0.0)
    assert 0 < score_of(low) < 100


@pytest.mark.parametrize("score,expect", [
    (80, "抢发"), (60, "抢发"), (59.9, "可发"), (40, "可发"),
    (39.9, "观望"), (25, "观望"), (24.9, "别发"),
])
def test_verdict_tiers(score, expect):
    assert verdict(score) == expect


def test_verdict_says_data_insufficient_first():
    """采集塌方时必须先说"采集不足", 不能给行动建议。"""
    assert verdict(90, data_ok=False) == "采集不足"


# ---------- 阶段判定 ----------

def test_stage_single_post_uses_age():
    assert stage_of(0.5, 1.0, 1) == "起势期"
    assert stage_of(2.0, 1.0, 1) == "平台期"
    # ★ 3 天以上的孤帖只叫"孤帖停滞", 不叫"尾声" —— 那时曲线才走到 45%, 还剩一半窗口。
    #   "尾声"这个词留给 remaining<=0.05(生命周期真走完), 否则报表上分不清
    #   "扩散停了"和"周期结束了"。
    assert stage_of(5.0, 1.0, 1) == "孤帖停滞"
    assert stage_of(5.0, 1.0, 1, remaining=0.0) == "尾声"


def test_stage_multi_post_uses_accel():
    assert stage_of(3.0, 2.0, 5) == "加速期"
    assert stage_of(3.0, 1.0, 5) == "平台期"
    # 在减速 ≠ 结束后。3 天只走完 45% 的曲线, 叫"衰退期"才不误导。
    assert stage_of(3.0, 0.3, 5) == "衰退期"
    assert stage_of(30.0, 0.3, 5, remaining=0.0) == "尾声"


# ---------- measure: 端到端 ----------

def test_measure_fresh_single_post_is_starts_phase(monkeypatch):
    _feed(monkeypatch, {"r1": [NOW - timedelta(hours=26)]}, _corpus_healthy(NOW))
    h = heat.measure("r1", xianyu=5, now=NOW)
    assert h.stage == "起势期"
    assert h.posts == 1
    assert h.age_days == pytest.approx(1.08, abs=0.05)
    assert h.remaining > 0.7
    assert h.data_ok is True


def test_measure_old_wave_is_tail(monkeypatch):
    """一个月前的老资源, 就算最近又被人发了一篇, 也必须是尾声。"""
    posts = [NOW - timedelta(days=38), NOW - timedelta(hours=10)]
    _feed(monkeypatch, {"r2": posts}, _corpus_healthy(NOW))
    h = heat.measure("r2", now=NOW)
    assert h.stage == "尾声"
    assert h.remaining <= 0.05
    assert h.score < 25


def test_measure_accelerating_wave_beats_flat_one(monkeypatch):
    fast = [NOW - timedelta(hours=6), NOW - timedelta(hours=20),
            NOW - timedelta(days=6)]
    flat = [NOW - timedelta(days=2), NOW - timedelta(days=4),
            NOW - timedelta(days=6)]
    _feed(monkeypatch, {"fast": fast, "flat": flat}, _corpus_healthy(NOW))
    hf = heat.measure("fast", xianyu=100, now=NOW)
    hl = heat.measure("flat", xianyu=100, now=NOW)
    assert hf.accel > hl.accel
    assert hf.score > hl.score


def test_measure_flags_broken_collection(monkeypatch):
    """采集塌方(近48h全库只有 3 篇)必须标记 data_ok=False, 而不是判资源熄火。"""
    # 正常期: 14 天前~3 天前 每天 60 篇; 最近 3 天只采到 3 篇
    corpus = []
    for d in range(14, 2, -1):
        base = NOW - timedelta(days=d, hours=1)
        corpus += [base - timedelta(minutes=i * 3) for i in range(60)]
    corpus += [NOW - timedelta(hours=3), NOW - timedelta(hours=20),
               NOW - timedelta(hours=40)]
    _feed(monkeypatch, {"r3": [NOW - timedelta(hours=5)]}, corpus)
    h = heat.measure("r3", now=NOW)
    assert h.data_ok is False
    # 近 48h 只有 3 篇 < MIN_DEGRADE_48H → 连降级都不够, 权重必须归 0
    assert h.conf == 0.0
    assert verdict(h.score, h.data_ok) == "采集不足"


def test_broken_collection_still_degrades_when_sample_enough(monkeypatch):
    """采集塌方但仍有 39 篇样本 → 降级参考(conf 0.35), 不是一刀切归零。

    实测口径: 2026-10-21 近 48h 全库 39 篇 vs 常规 171 篇(采集率 23%)。
    这时候绝对值不可信, 但"哪个资源在被密集发"的相对排序仍然有信息量。
    """
    corpus = []
    for d in range(14, 2, -1):
        base = NOW - timedelta(days=d, hours=1)
        corpus += [base - timedelta(minutes=i * 3) for i in range(85)]
    # 近 48h 只有 39 篇(散在两天里), 远低于常规 170 → 塌方
    corpus += [NOW - timedelta(hours=1 + i) for i in range(39)]
    _feed(monkeypatch, {"r5": [NOW - timedelta(hours=4)]}, corpus)
    h = heat.measure("r5", now=NOW)
    assert h.data_ok is False
    assert h.conf == heat.DEGRADE_CONF
    assert "降级" in h.note
    assert h.score > 0


def test_healthy_collection_gets_full_confidence(monkeypatch):
    _feed(monkeypatch, {"r6": [NOW - timedelta(hours=4)]}, _corpus_healthy(NOW))
    h = heat.measure("r6", now=NOW)
    assert h.data_ok is True
    assert h.conf == 1.0
    assert "采集" not in h.note


def test_measure_unknown_resource_returns_empty(monkeypatch):
    _feed(monkeypatch, {}, _corpus_healthy(NOW))
    h = heat.measure("nope", now=NOW)
    assert not h
    assert h.score == 0.0


def test_measure_empty_key_is_safe():
    assert not heat.measure("")


def test_accel_is_capped(monkeypatch):
    """份额加速比必须有上限, 否则小数样本会顶到天上。"""
    posts = [NOW - timedelta(hours=2), NOW - timedelta(days=9)]
    _feed(monkeypatch, {"r4": posts}, _corpus_healthy(NOW))
    h = heat.measure("r4", now=NOW)
    assert h.accel <= 3.0


def test_rank_sorts_by_score_desc(monkeypatch):
    _feed(monkeypatch, {
        "old": [NOW - timedelta(days=15)],
        "new": [NOW - timedelta(hours=4)],
    }, _corpus_healthy(NOW))
    hs = heat.rank(["old", "new"], xianyu_map={"new": 200, "old": 1}, now=NOW)
    assert [h.res_key for h in hs] == ["new", "old"]


def test_note_is_human_readable(monkeypatch):
    _feed(monkeypatch, {"r5": [NOW - timedelta(hours=10)]}, _corpus_healthy(NOW))
    h = heat.measure("r5", xianyu=7, now=NOW)
    assert "起势期" in h.note and "闲鱼 7 条" in h.note


def test_heat_never_writes_redian():
    """铁律: 热度层对 redian 只读。"""
    import inspect
    src = inspect.getsource(heat)
    for bad in ("INSERT INTO wechat", "UPDATE wechat", "DELETE FROM wechat"):
        assert bad not in src


# ---------- 时间穿越（回放正确性） ----------

def test_measure_ignores_posts_after_now(monkeypatch):
    """回放到历史时点时, `now` 之后才发布的文章不能算进来。

    踩过的坑：`_post_index()` 给的是全库时间表，不带 now 过滤。回放时
    "未来"那些篇会被算进 posts/authors，而且 `(now-t) < 0` 也满足 `<=48h`
    → 未来文章反而被当成"近 48h 新增"，加速比虚高。
    """
    lst = [
        (NOW - timedelta(days=3), "号A"),      # 已过 48h 窗口
        (NOW + timedelta(days=3), "号B"),     # 未来
        (NOW + timedelta(days=5), "号C"),     # 未来
    ]
    heat._CACHE["idx"] = (float("inf"), {"r": lst})
    heat._CACHE["all"] = (float("inf"), [t for t, _ in lst])

    h = heat.measure("r", now=NOW)
    assert h.posts == 1, "未来 2 篇不能算进总数"
    assert h.authors == 1, "未来 2 个人不能算进号数"
    assert h.recent48 == 0, "未来文章不能被当成近 48h 新增"


def test_measure_returns_empty_when_all_posts_are_in_future(monkeypatch):
    lst = [(NOW + timedelta(days=1), "号A")]
    heat._CACHE["idx"] = (float("inf"), {"r": lst})
    heat._CACHE["all"] = (float("inf"), [t for t, _ in lst])
    assert not heat.measure("r", now=NOW)


def test_corpus_ignores_future_posts(monkeypatch):
    """采集充足度也不能用未来数据判断过去。"""
    from pipeline.heat import _corpus

    past = [NOW - timedelta(hours=1)] * 30
    future = [NOW + timedelta(days=2)] * 3000
    # idx 也要塞住, 否则 _post_index() 会去读 redian 并覆盖 all
    heat._CACHE["idx"] = (float("inf"), {})
    heat._CACHE["all"] = (float("inf"), past + future)

    _all, recent, _rate = _corpus(NOW)
    assert recent == 30, "未来那 3000 篇不能算进近 48h 采集量"
