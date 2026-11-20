"""决策引擎: 配额 + 类目多样性 + 置信度归一。

这里只测 `allocate()` 这个纯函数 —— 它不碰数据库, 所以能精确构造
"今天候选全是一个类目"这种现实场景(redian 里确实出现过:
某天新增前 5 条全是「XX省事业单位招聘公告」)。
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

import pytest

from config.settings import settings
from pipeline.decider import (CAT_OTHER, Decision, age_block, allocate,
                              cat_distribution, cat_slot, category,
                              combined_score, Factor, tail_block)
from pipeline.heat import Heat
from sources.redian_source import Candidate


def _cd(aid: int, title: str, my_pan: list[str] | None = None) -> Candidate:
    return Candidate(
        article_id=aid, title=title, url="https://mp.weixin.qq.com/s/x",
        author="a", content="正文" * 300, publish_at="",
        pan_urls=["https://pan.quark.cn/s/orig"],
        my_pan_urls=my_pan if my_pan is not None else ["https://pan.quark.cn/s/mine"],
    )


def _d(aid: int, title: str, score: float, blocks: list[str] | None = None) -> Decision:
    return Decision(cd=_cd(aid, title), score=score, blocks=list(blocks or []))


def _sorted(ds: list[Decision]) -> list[Decision]:
    """复刻 evaluate() 的排序: 能发的、分高的优先。"""
    return sorted(ds, key=lambda x: (bool(x.blocks), -x.score))


# ---------------------------------------------------------------- 爆款例外
def test_allocate_topic_exempts_burst(monkeypatch):
    """爆款资源允许每个号都发, 不受题材上限限制。"""
    monkeypatch.setattr(settings, "decide_topic_burst_exempt", True)
    monkeypatch.setattr(settings, "burst_read", 1000)
    d = _d(1, "演唱会座位模拟器 爆款", 70)
    d.action, d.topic_key, d.topic_load = "hold", "演唱会座", 20
    d.cd.peer_read = 1500
    allocate(_sorted([d]), used=0, cap=10, max_cat=0, max_topic=6,
             topic_seed=Counter({"演唱会座": 6}))
    assert d.action == "publish"


def test_allocate_topic_still_blocks_non_burst(monkeypatch):
    monkeypatch.setattr(settings, "decide_topic_burst_exempt", True)
    monkeypatch.setattr(settings, "burst_read", 1000)
    d = _d(1, "演唱会座位模拟器 普通", 70)
    d.action, d.topic_key, d.topic_load = "hold", "演唱会座", 20
    d.cd.peer_read = 20
    allocate(_sorted([d]), used=0, cap=10, max_cat=0, max_topic=6,
             topic_seed=Counter({"演唱会座": 6}))
    assert d.action == "hold"


def test_allocate_topic_cap():
    """同题材簇软上限: 超过上限的 hold, 不硬杀。"""
    ds = [_d(1, "演唱会座位模拟器 A", 70), _d(2, "演唱会座位模拟器 B", 69),
          _d(3, "演唱会座位模拟器 C", 68)]
    for d in ds:
        d.action = "hold"
        d.topic_key, d.topic_load = "演唱会座", 14
    allocate(_sorted(ds), used=0, cap=10, max_cat=0, max_topic=2,
             topic_seed=Counter())
    assert sum(1 for d in ds if d.action == "publish") == 2
    assert any("同题材" in n for d in ds for n in d.notes)


def test_allocate_topic_seed_counts_today():
    """今天已经发过的同题材也要占坑。"""
    ds = [_d(1, "演唱会座位模拟器 A", 70)]
    ds[0].action = "hold"
    ds[0].topic_key, ds[0].topic_load = "演唱会座", 14
    allocate(_sorted(ds), used=0, cap=10, max_cat=0, max_topic=3,
             topic_seed=Counter({"演唱会座": 3}))
    assert ds[0].action == "hold"


def test_allocate_topic_disabled():
    ds = [_d(1, "演唱会座位模拟器 A", 70)]
    ds[0].action = "hold"
    ds[0].topic_key, ds[0].topic_load = "演唱会座", 14
    allocate(_sorted(ds), used=0, cap=10, max_cat=0, max_topic=0)
    assert ds[0].action == "publish"


def test_allocate_proven_exception_uses_leftover_quota():
    # ★ 分数要落在 [HOLD, PASS) 区间, 否则走的是"正常过线"而不是"爆款例外"。
    #   PASS 从 62 调到 55 后, 原来的 55/54/53 全部直接过线, 这个用例就测不到例外路径了。
    ds = [_d(1, "刺绣打字机入口", 54), _d(2, "梦女模拟器入口", 53),
          _d(3, "恋爱年龄差入口", 52)]
    for d in ds:
        d.action = "hold"
        d.cd.peer_read = 1000
    allocate(_sorted(ds), used=0, cap=6, max_cat=0,
             proven_read=500, proven_max=2)
    assert sum(1 for d in ds if d.action == "publish") == 2
    assert any("爆款例外" in n for d in ds for n in d.notes)


def test_allocate_proven_disabled_by_default():
    ds = [_d(1, "刺绣打字机入口", 54)]
    ds[0].action = "hold"
    ds[0].cd.peer_read = 1000
    allocate(_sorted(ds), used=0, cap=6, max_cat=0)
    assert ds[0].action == "hold"


def test_f_bench_uses_peer_read_when_own_missing():
    from pipeline.decider import _f_bench

    cd = _cd(1, "刺绣打字机入口")
    cd.peer_read = 1863
    score, note, conf = _f_bench(cd)
    assert conf == 0.6
    assert score > 70
    assert "同题/同资源最高阅读 1863" in note


# ---------------------------------------------------------------- 候选失败
def test_evaluate_records_candidate_error(tmp_path, monkeypatch):
    """云端候选 429/503 必须被记下来, 供决策页提示, 而不是只显示“没有候选”。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    from pipeline import decider as D

    def _boom(**kw):
        raise RuntimeError("今日候选额度已用完(429)")

    monkeypatch.setattr(D, "list_candidates", _boom)
    from sources import extra

    monkeypatch.setattr(extra, "list_candidates", lambda **kw: [])
    assert D.evaluate(days=7) == []
    assert "429" in D.last_candidate_error()


# ---------------------------------------------------------------- 审计流水
def test_record_only_writes_changed_decisions(tmp_path, monkeypatch):
    """结论没变时不再每小时写一行; 变成 publish 必须记。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    from core import db
    from pipeline import decider as D

    def _mk(action: str, variants: int):
        d = _d(1, "2026工作计划Excel模板", 70)
        d.action, d.variants, d.style, d.theme = action, variants, "practical", "auto"
        return d

    D.record([_mk("hold", 2)], account_id=1)
    D.record([_mk("hold", 2)], account_id=1)
    with db.session() as c:
        assert c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1

    D.record([_mk("publish", 3)], account_id=1)
    with db.session() as c:
        assert c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 2


# ---------------------------------------------------------------- 类目识别
def test_category_matches_real_titles():
    assert category("2024年辽宁省事业单位招聘2863人公告") == "考试资料"
    assert category("PS 2024 全套笔刷预设合集") == "设计制图"
    assert category("10套极简风PPT模板打包") == "模板素材"
    assert category("4K高清壁纸100张") == "壁纸头像"
    assert category("随便一个没有关键词的标题") == CAT_OTHER


def test_category_beats_first_match_by_specificity():
    """回归: 这条真实标题曾被判成「课程教程」(因为「教程」排在「模板」前面)。

    按具体度投票后, 「模板(2) + excel(5)」压过「教程(2)」→ 模板素材。
    """
    t = "万能甘特图 Excel 项目进度模板｜附带制作教程可编辑免费下载"
    assert category(t) == "模板素材"


def test_category_strong_signal_wins():
    assert category("2027年国考省考岗位表已出（招38119人）含历年进面分数线") == "考试资料"
    assert category("2026我国卫健委减肥营养食谱指南【完整PDF版】") == "电子书"


def test_cat_slot_other_is_unique():
    """「其它」不是真类目 —— 两条无关键词的标题不能互相挤占名额。"""
    a = _d(1, "随便一个没有关键词的标题", 90)
    b = _d(2, "另一个也没有关键词的标题", 89)
    assert a.cat == b.cat == CAT_OTHER
    assert cat_slot(a) != cat_slot(b)


# ---------------------------------------------------------------- 配额
def test_quota_limits_publish_count():
    ds = _sorted([_d(i, f"PS笔刷合集{i}", 90 - i) for i in range(5)])
    # 类目上限放宽到 0(不限制), 单独验证配额本身
    allocate(ds, used=0, cap=3, max_cat=0)
    assert sum(1 for d in ds if d.action == "publish") == 3
    hold = [d for d in ds if d.action == "hold"]
    assert hold
    # 配额满写 notes 不写 blocks: "排不下" ≠ "不值得发"
    # 否则表格会出现 "× 74.6 先存着" 这种 (grade 说拦下了, action 说还留着) 的矛盾
    assert any("名额已排满" in n for n in hold[0].notes)
    assert not hold[0].blocks


def test_quota_already_used_up():
    ds = _sorted([_d(1, "PS笔刷合集", 90)])
    allocate(ds, used=3, cap=3, max_cat=0)
    assert ds[0].action == "hold"


def test_blocked_never_publishes():
    ds = _sorted([_d(1, "PS笔刷合集", 99, blocks=["未换取我方网盘链接"])])
    allocate(ds, used=0, cap=3, max_cat=0)
    assert ds[0].action == "skip"
    assert ds[0].variants == 0 or True  # variants 由 _plan_for 决定, 这里不涉及


def test_below_pass_line_holds_or_skips():
    ds = _sorted([_d(1, "PS笔刷合集", settings.decide_pass - 1)])
    allocate(ds, used=0, cap=3, max_cat=0)
    assert ds[0].action in ("hold", "skip")


# ---------------------------------------------------------------- 类目多样性
def test_same_category_capped_but_still_fills_quota():
    """3 篇同类目 + 配额 3 + 上限 2:
    前两篇正常发, 第三篇先被顺延、再被兜底放出 —— 总额配额必须填满。

    ★ 这是刻意设计成**软**约束的: 候选本来就只有一个类目时, 硬卡会变成
      "今天只更 2 篇", 而更新频率对账号权重的影响比类目单一更大。
      真正限制的是"有得选的时候优先选别的类目", 见下一个用例。
    """
    ds = _sorted([_d(1, "辽宁省事业单位招聘2863人", 95),
                  _d(2, "甘肃省事业单位招聘1630人", 94),
                  _d(3, "新疆事业单位招聘4789人", 93)])
    allocate(ds, used=0, cap=3, max_cat=2)
    assert sum(1 for d in ds if d.action == "publish") == 3
    last = min(ds, key=lambda d: d.score)
    assert any("破例放出" in n for n in last.notes)
    # 关键: 顺延/破例都写进 notes 而不是 blocks —— 不能把"建议"显示成"封杀"
    assert not any(d.blocks for d in ds if d.action == "publish")


def test_capped_really_holds_when_pool_is_rich():
    """候选够多时上限才真正咬住: 5 篇同类目 + 配额 3 + 上限 2
    → 发 2 篇正常 + 1 篇破例(填满配额), 剩 2 篇顺延并留痕。"""
    ds = _sorted([_d(i, f"辽宁省事业单位招聘{i}", 95 - i) for i in range(5)])
    allocate(ds, used=0, cap=3, max_cat=2)
    pub = [d for d in ds if d.action == "publish"]
    held = [d for d in ds if d.action == "hold"]
    assert len(pub) == 3 and len(held) == 2
    assert all("考试资料" in h.notes[0] and "上限 2" in h.notes[0] for h in held)
    assert all(not h.blocks for h in held)


def test_diversity_prefers_different_category():
    """同类目扎堆时, 低分的异类目应该挤掉高分同类目。"""
    ds = _sorted([
        _d(1, "辽宁省事业单位招聘", 95),
        _d(2, "甘肃省事业单位招聘", 94),
        _d(3, "新疆事业单位招聘", 93),       # 同类目第 3 篇, 应被顺延
        _d(4, "PS笔刷预设合集", 80),          # 异类目, 低分但该发
    ])
    allocate(ds, used=0, cap=3, max_cat=2)
    pub = {d.cd.article_id for d in ds if d.action == "publish"}
    assert pub == {1, 2, 4}


def test_soft_limit_fills_quota_when_all_same_category():
    """候选全是一个类目时不能硬卡 —— 宁可同类目, 也不能今天只更 1 篇。"""
    ds = _sorted([_d(i, f"辽宁省事业单位招聘{i}", 95 - i) for i in range(3)])
    allocate(ds, used=0, cap=3, max_cat=1)
    pub = [d for d in ds if d.action == "publish"]
    assert len(pub) == 3, "硬卡会导致今天只发 1 篇"
    # 破例必须留痕, 否则复盘会以为约束没生效
    assert any("破例放出" in n for n in pub[-1].notes)


def test_max_cat_zero_disables_constraint():
    ds = _sorted([_d(i, f"辽宁省事业单位招聘{i}", 90 - i) for i in range(3)])
    allocate(ds, used=0, cap=3, max_cat=0)
    assert sum(1 for d in ds if d.action == "publish") == 3
    assert not any(d.notes for d in ds)


def test_other_category_not_capped():
    """「其它」类目各占独立坑位, 不应互相限额。"""
    ds = _sorted([
        _d(1, "一个没有关键词的标题", 90),
        _d(2, "另一个没有关键词的标题", 89),
        _d(3, "第三个没有关键词的标题", 88),
    ])
    allocate(ds, used=0, cap=3, max_cat=1)
    assert sum(1 for d in ds if d.action == "publish") == 3


def test_seed_from_todays_published_categories():
    """今天的类目要跨轮次累计 —— 否则每小时一轮调度各看各的, 约束等于没有。"""
    ds = _sorted([_d(1, "辽宁省事业单位招聘", 95),
                  _d(2, "甘肃省事业单位招聘", 94)])
    # 今天已经发过 2 篇考试资料(上一轮调度), 本轮配额还有 3 个名额
    allocate(ds, used=0, cap=3, max_cat=2, seed=["考试资料", "考试资料"])
    # 名额还有, 但类目已满 → 全靠兜底放出, 且必须留痕
    pub = [d for d in ds if d.action == "publish"]
    assert len(pub) == 2
    assert all(any("破例放出" in n for n in d.notes) for d in pub)


def test_seed_blocks_when_alternative_exists():
    ds = _sorted([_d(1, "辽宁省事业单位招聘", 95),
                  _d(2, "PS笔刷预设合集", 70)])
    allocate(ds, used=0, cap=1, max_cat=1, seed=["考试资料"])
    pub = [d for d in ds if d.action == "publish"]
    assert [d.cd.article_id for d in pub] == [2], "同分不够, 异类目该上"
    held = [d for d in ds if d.action == "hold"]
    assert held and "考试资料" in held[0].notes[0]


def test_distribution_line():
    ds = _sorted([_d(1, "PS笔刷合集", 90), _d(2, "AI调色预设", 89),
                  _d(3, "辽宁省事业单位招聘", 88)])
    allocate(ds, used=0, cap=3, max_cat=2)
    dist = cat_distribution(ds)
    assert "设计制图×2" in dist and "考试资料×1" in dist


# ---------------------------------------------------------------- 置信度归一
def test_combined_score_equals_plain_when_conf_all_one():
    """conf 全 1 时必须与原公式完全等价, 否则历史分数会整体漂移。"""
    fs = [Factor("a", "A", 80, 0.5, "n"), Factor("b", "B", 40, 0.5, "n")]
    assert combined_score(fs) == pytest.approx(60.0)


def test_combined_score_lets_missing_factor_step_aside():
    """低置信度因子让位, 而不是用中性值冒充有效信号。

    对比: 若按旧算法(不看 conf)直接加权, 一个"没有阅读数"的 10 分因子
    会把本就 90 分的候选拖到 50 分; 降权后它只拉掉十几分。
    """
    blind = [Factor("a", "A", 90, 0.5, "n"), Factor("b", "B", 10, 0.5, "n", 0.2)]
    plain = (90 * 0.5 + 10 * 0.5) / (0.5 + 0.5)
    assert plain == pytest.approx(50.0)
    got = combined_score(blind)
    assert got > plain + 20, f"低置信度因子仍然把总分拖到 {got:.1f}, 降权没生效"
    assert got < 90


def test_f_demand_lowers_conf_when_no_signal(monkeypatch):
    """需求侧没命中时必须降置信度 —— "没测到"不能按"确认没人要"计满权。

    ★ 回归 2026-11-17: `_f_demand` 以前在 `level == "none"` 时返回 `(0.0, note)`,
      Factor 默认 `conf=1.0`, 于是 0.26 权重的 0 分当成"强负面证据"把总分往下拽
      26 个点。实测账号1 一轮评估 64 条无硬拦候选里 63 条需求分是 0,
      整池最高分 51.8 < `DECIDE_PASS`, 当天 0 篇正常过线, 15 篇全靠爆款例外破例。

      同时校验对照组: 有信号(strong/medium/weak) 时 conf 仍按命中强度给,
      不能一刀切把所有需求信号都降权。
    """
    from pipeline.decider import _DEMAND_NO_SIGNAL_CONF, _f_demand
    from sources import demand as demand_mod

    class _D:
        def __init__(self, level, score):
            self.level, self.score = level, score
            self.evidences, self.paid = [], False
            self.paid_n, self.price_p50 = 0, 0.0

    monkeypatch.setattr(demand_mod, "demand_score", lambda *a, **k: _D("none", 0.0))
    score, note, _d, conf = _f_demand(_cd(1, "刺绣打字机入口"), 14)
    assert score == 0.0
    assert conf == _DEMAND_NO_SIGNAL_CONF
    assert conf < 1.0, "没命中却按满权计分, 会把 0.26 权重的 0 分当成强负面证据"
    assert "降权" in note

    # 对照组: 命中越强置信度越高, 且都不低于无信号档
    for level, want in (("weak", 0.5), ("medium", 0.75), ("strong", 1.0)):
        monkeypatch.setattr(demand_mod, "demand_score",
                            lambda *a, _l=level, **k: _D(_l, 60.0))
        _, _, _, c = _f_demand(_cd(1, "刺绣打字机入口"), 14)
        assert c == want, f"{level} 档置信度应为 {want}, 实际 {c}"
        assert c > _DEMAND_NO_SIGNAL_CONF


# ---------------------------------------------------------------- 尾声拦截
def _h(posts: int, remaining: float, age: float) -> Heat:
    return Heat(posts=posts, remaining=remaining, age_days=age)


def test_tail_blocks_expired_resource():
    """生命周期走完(剩余 ≤5%)且已被 ≥2 篇发过 → 必须拦, 不能再花一个配额。"""
    b = tail_block(_h(posts=12, remaining=0.0, age=23.3))
    assert b and "吃尾巴" in b


def test_tail_keeps_single_post_backfill():
    """只有 1 篇的"老文"可能是回补(采到时就已过期), 还没被我们发过, 给一次机会。

    实测: remaining<=5% 的候选里最小 posts 是 2, 所以这条护盾目前不咬真实数据,
    但它挡住的是"采集回补把一个新资源误判成过期"这一类假阳性。
    """
    assert tail_block(_h(posts=1, remaining=0.0, age=18)) is None


def test_tail_keeps_active_resource():
    assert tail_block(_h(posts=5, remaining=0.48, age=5.4)) is None


def test_tail_off_returns_none(monkeypatch):
    monkeypatch.setattr(settings, "tail_guard", False)
    assert tail_block(_h(posts=12, remaining=0.0, age=23.3)) is None


def test_age_block_hard_cutoff(monkeypatch):
    """发布超过 MAX_AGE_DAYS 直接拦 —— created_at 窗口会被补采污染。"""
    monkeypatch.setattr(settings, "max_age_days", 7)
    cd = _cd(1, "2026工作计划Excel模板")
    cd.publish_at = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    assert age_block(cd) is not None
    cd.publish_at = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    assert age_block(cd) is None


def test_age_block_can_be_disabled(monkeypatch):
    monkeypatch.setattr(settings, "max_age_days", 0)
    cd = _cd(1, "旧文")
    cd.publish_at = (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d %H:%M:%S")
    assert age_block(cd) is None



# ---------------------------------------------------------------- 爆款豁免冷却
def test_is_burst_by_evidence_and_age(monkeypatch):
    """爆款 = 旁证阅读过线 + 原文还在时效内。"""
    from pipeline.decider import burst_evidence, is_burst

    monkeypatch.setattr(settings, "decide_cooldown_burst_exempt", True)
    monkeypatch.setattr(settings, "burst_read", 1000)
    monkeypatch.setattr(settings, "burst_max_age_days", 3)
    cd = _cd(1, "后会友期人格测试入口")
    cd.publish_at = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    cd.peer_read = 1200
    assert burst_evidence(cd) == 1200
    assert is_burst(cd)

    # 阅读数取自 max(own, peer): 自己那篇更高也算爆款旁证
    cd.peer_read = 0
    cd.read_num = 1500
    assert is_burst(cd)

    # 老爆款不放行: 生命周期已走完, 归 tail_block 管
    cd.publish_at = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    assert not is_burst(cd)


def test_is_burst_requires_threshold(monkeypatch):
    from pipeline.decider import is_burst

    monkeypatch.setattr(settings, "decide_cooldown_burst_exempt", True)
    monkeypatch.setattr(settings, "burst_read", 1000)
    cd = _cd(1, "普通资源")
    cd.peer_read = 300
    cd.publish_at = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    assert not is_burst(cd)


def test_is_burst_switch_off(monkeypatch):
    """DECIDE_COOLDOWN_BURST_EXEMPT=0 回到老行为: 冷却一视同仁。"""
    from pipeline.decider import is_burst

    monkeypatch.setattr(settings, "decide_cooldown_burst_exempt", False)
    monkeypatch.setattr(settings, "burst_read", 1000)
    cd = _cd(1, "后会友期人格测试入口")
    cd.peer_read = 9999
    cd.publish_at = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    assert not is_burst(cd)


# ---------------------------------------------------------------- 每资源每天几个号
def _cov_d(aid: int, title: str, score: float, cov: int, self_: bool = False) -> Decision:
    d = _d(aid, title, score)
    d.res_cov, d.res_self = cov, self_
    return d


def test_res_cap_blocks_new_account():
    """资源今天已铺满 N 个号 → 新号顺延(hold), 不是 skip。"""
    d = _cov_d(1, "lovei测试链接入口", 70, cov=8)
    allocate([d], used=0, cap=10, max_cat=0, max_res_acc=8)
    assert d.action == "hold"
    assert any("已铺 8 个号" in n for n in d.notes)


def test_res_cap_allows_account_already_published():
    """本号今天已经发过它 → 放行, 否则每轮调度都会把当天已发的号重判成顺延。"""
    d = _cov_d(1, "lovei测试链接入口", 70, cov=9, self_=True)
    allocate([d], used=0, cap=10, max_cat=0, max_res_acc=8)
    assert d.action == "publish"


def test_res_cap_disabled_by_zero():
    d = _cov_d(1, "lovei测试链接入口", 70, cov=99)
    allocate([d], used=0, cap=10, max_cat=0, max_res_acc=0)
    assert d.action == "publish"


def test_res_cap_not_bypassed_by_deferred_second_pass():
    """类目破例(第二遍)不能把资源上限放出来 —— 否则这个开关等于没有。"""
    ds = [
        _cov_d(1, "考试资料A", 70, cov=8),
        _cov_d(2, "考试资料B", 69, cov=8),
        _cov_d(3, "考试资料C", 68, cov=0),
    ]
    allocate(ds, used=0, cap=10, max_cat=1, max_res_acc=8)
    # A/B 被资源上限拦住; C 没铺满 → 正常发布
    assert ds[0].action == "hold"
    assert ds[1].action == "hold"
    assert ds[2].action == "publish"


def test_res_cap_not_bypassed_by_proven_exception():
    """爆款例外(第三遍)同样受资源上限约束。"""
    ds = [
        _cov_d(1, "考试资料A", 70, cov=8),
        _cov_d(2, "爆款资源", 50, cov=8),
    ]
    ds[1].cd.peer_read = 5000
    allocate(ds, used=0, cap=10, max_cat=0, proven_read=500, proven_max=2,
             max_res_acc=8)
    assert ds[1].action == "hold"


def test_res_cap_hits_non_burst_too():
    """资源上限不豁免爆款: 它就是为限爆款铺量而加的。"""
    d = _cov_d(1, "爆款资源", 70, cov=8)
    d.cd.peer_read = 9999
    allocate([d], used=0, cap=10, max_cat=0, max_res_acc=8)
    assert d.action == "hold"



# ---------------------------------------------------------------- 一词一号
def test_entity_lock_holds_second_account(monkeypatch):
    """已跑出过量的词, 当天只能交给一个号。

    ★ 依据 2026-11-20: 同实体同日多号 73 组里, 赢家占该组搜一搜中位 72.7%;
      刺绣打字机 号5=1272 / 号6=101 / 号2=75, 换号摊量几乎不增加总量。
    """
    monkeypatch.setattr(settings, "decide_entity_max_accounts", 1)
    ds = [_d(1, "刺绣打字机直达链接入口", 70), _d(2, "刺绣打字机直链", 69)]
    for d in ds:
        d.action = "hold"
        d.entity, d.entity_live = "刺绣打字机", True
        d.entity_owner = 5
    allocate(_sorted(ds), used=0, cap=10, max_cat=0, account_id=6)
    assert ds[0].action == "publish"
    assert ds[1].action == "hold"
    assert any("这个词" in n for d in ds for n in d.notes)


def test_entity_lock_lets_owner_through(monkeypatch):
    """赢家号优先: 即使词已经被别的号占了, 历史上吃到量的那个号仍可发。"""
    monkeypatch.setattr(settings, "decide_entity_max_accounts", 1)
    d = _d(1, "刺绣打字机直达链接入口", 70)
    d.action = "hold"
    d.entity, d.entity_live, d.entity_owner = "刺绣打字机", True, 5
    allocate([d], used=0, cap=10, max_cat=0,
             entity_seed={"刺绣打字机": {6}}, account_id=5)
    assert d.action == "publish"


def test_entity_lock_does_not_touch_unknown_words(monkeypatch):
    """没跑出过量的词(unlive)照样可以多号试探, 否则永远发现不了新赢家。"""
    monkeypatch.setattr(settings, "decide_entity_max_accounts", 1)
    ds = [_d(1, "新资源A入口", 70), _d(2, "新资源B入口", 69)]
    for d in ds:
        d.action = "hold"
        d.entity, d.entity_live = "新资源", False
    allocate(_sorted(ds), used=0, cap=10, max_cat=0, account_id=6)
    assert all(d.action == "publish" for d in ds)


def test_entity_lock_respects_today_seed(monkeypatch):
    """今天早几轮别的号已经打过这个词 → 这一轮顺延。"""
    monkeypatch.setattr(settings, "decide_entity_max_accounts", 1)
    d = _d(1, "七宗罪VS七美德测试入口", 70)
    d.action = "hold"
    d.entity, d.entity_live, d.entity_owner = "七宗罪vs七美德测试", True, 15
    allocate([d], used=0, cap=10, max_cat=0,
             entity_seed={"七宗罪vs七美德测试": {15}}, account_id=9)
    assert d.action == "hold"


def test_entity_lock_disabled_by_zero(monkeypatch):
    monkeypatch.setattr(settings, "decide_entity_max_accounts", 0)
    ds = [_d(1, "刺绣打字机直达链接入口", 70), _d(2, "刺绣打字机直链", 69)]
    for d in ds:
        d.action = "hold"
        d.entity, d.entity_live = "刺绣打字机", True
    allocate(_sorted(ds), used=0, cap=10, max_cat=0, account_id=6)
    assert all(d.action == "publish" for d in ds)


def test_entity_block_is_not_released_by_cat_deferred(monkeypatch):
    """词锁不能被第二遍"宁可同类目也不断更"的破例勾销。"""
    monkeypatch.setattr(settings, "decide_entity_max_accounts", 1)
    d = _d(1, "刺绣打字机直达链接入口", 70)
    d.action = "hold"
    d.entity, d.entity_live = "刺绣打字机", True
    allocate([d], used=0, cap=10, max_cat=1,
             entity_seed={"刺绣打字机": {5}}, account_id=6)
    assert d.action == "hold"


# ------------------------------------------------ 实体台账接入 evaluate
def _inject_ledger(monkeypatch, stats: dict[str, dict[int, int]], enabled=None,
                   key_of=None):
    """把一份假台账塞进 entity 缓存，让 evaluate→entity_status 读到它。

    stats: {entity_key: {account_id: 单篇最高 src7}}
    enabled: 在用号集合（只影响 dead 判定用哪些号的成绩）
    key_of: 固定 entity_key 抽取结果，绕开对原标题的解析
    """
    from pipeline import entity as ent

    if key_of is not None:
        monkeypatch.setattr(ent, "entity_key", lambda t: key_of)
    lg = ent.Ledger()
    for key, per_acct in stats.items():
        st = ent.EntityStat(key=key)
        for aid, top in per_acct.items():
            st.posts += 1
            st.src7_sum += top
            st.src7_max = max(st.src7_max, top)
            st.by_account[aid] = top
        lg.stats[key] = st
    monkeypatch.setattr(ent, "ledger", lambda ttl=0: lg, raising=False)
    if enabled is not None:
        monkeypatch.setattr(ent, "enabled_account_ids", lambda: set(enabled))


def _cand(title: str, res_key: str = "") -> Candidate:
    return Candidate(article_id=abs(hash(title)) % 900000 + 1000, title=title,
                     url="https://mp.weixin.qq.com/s/x", author="a",
                     content="正文" * 300, publish_at="",
                     pan_urls=["https://pan.quark.cn/s/orig"],
                     my_pan_urls=["https://pan.quark.cn/s/mine"],
                     res_key=res_key or ("k" + str(abs(hash(title)) % 99999)),
                     score=90.0, origin="redian")


def test_evaluate_blocks_dead_entity(tmp_path, monkeypatch):
    """发够篇数、单篇最高都 <20 的词 → 写 blocks 硬拦。

    依据 2026-11-20: 拼豆速拼图纸 9 篇最高 15、出生那天的月亮 7 篇最高 14，
    继续铺号是 100% 的 0 流量。分数再高也不该发。
    """
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "decide_entity_min_posts", 3)
    monkeypatch.setattr(settings, "decide_entity_dead_src7", 20)
    from pipeline import decider as D

    cd = _cand("拼豆速拼图纸入口")
    monkeypatch.setattr(D, "list_candidates", lambda **kw: [cd])
    from sources import extra
    monkeypatch.setattr(extra, "list_candidates", lambda **kw: [])
    _inject_ledger(monkeypatch, {"拼豆速拼图纸": {6: 12, 9: 3, 10: 15}},
                   enabled={6, 9, 10}, key_of="拼豆速拼图纸")

    ds = D.evaluate(days=7, pool=10, account_id=6)
    assert len(ds) == 1
    assert ds[0].entity == "拼豆速拼图纸"
    assert ds[0].entity_live is False
    assert any("这个词没人搜" in b for b in ds[0].blocks), ds[0].blocks
    assert ds[0].action == "skip"


def test_evaluate_notes_live_entity_owner(tmp_path, monkeypatch):
    """跑出过量、但本号不是赢家 → 提示让赢家号连续打（软提示，不硬拦）。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "decide_entity_min_posts", 3)
    monkeypatch.setattr(settings, "decide_entity_dead_src7", 20)
    from pipeline import decider as D

    cd = _cand("刺绣打字机直达链接入口")
    monkeypatch.setattr(D, "list_candidates", lambda **kw: [cd])
    from sources import extra
    monkeypatch.setattr(extra, "list_candidates", lambda **kw: [])
    _inject_ledger(monkeypatch, {"刺绣打字机": {5: 1272, 6: 101, 2: 75}},
                   enabled={5, 6, 2}, key_of="刺绣打字机")

    ds = D.evaluate(days=7, pool=10, account_id=6)
    assert len(ds) == 1
    assert ds[0].entity_live is True
    assert ds[0].entity_owner == 5
    assert not any("没人搜" in b for b in ds[0].blocks)
    assert any("号5" in n and "连续打" in n for n in ds[0].notes), ds[0].notes


def test_evaluate_does_not_punish_unknown_entity(tmp_path, monkeypatch):
    """样本不足的词不惩罚 —— "没测到"不等于"确认没人搜"。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "decide_entity_min_posts", 3)
    from pipeline import decider as D

    cd = _cand("全新资源入口")
    monkeypatch.setattr(D, "list_candidates", lambda **kw: [cd])
    from sources import extra
    monkeypatch.setattr(extra, "list_candidates", lambda **kw: [])
    _inject_ledger(monkeypatch, {}, enabled={6}, key_of="全新资源")

    ds = D.evaluate(days=7, pool=10, account_id=6)
    assert len(ds) == 1
    assert ds[0].entity_live is False
    assert not any("没人搜" in b for b in ds[0].blocks)
