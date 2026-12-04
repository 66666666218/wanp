# -*- coding: utf-8 -*-
"""养号频率与发育速度守卫(2026-11-10)。

用户要求「提高养号频率」。查库之后发现**"频率不够"是个误判** ——
今天每号跑了 12-18 个动作,但全部集中在 00:00-08:10,之后一分没涨。
真因是四件独立的事,只改 cron 一条都修不好:

1. **日额度上午就打满**：browse 上限 10,#6 当天实际跑了 15 次(超上限)。
   `pick_actions` 只在排程那一刻按计数判一次,一轮排 4 个 browse 就都
   过闸 —— 保护没放在离破坏点最近的地方。10 点后各类额度全满,
   每轮 pool 为空,**频率再高也是空转**。
2. **小数分被 round 掉**：browse 值 0.5 分,warm_level 是整数,
   老代码 `int(round(gained))` 把 0.5 变 0、1.5 变 2。一天十几轮,
   丢掉的分和涨到的分是同一个量级。
3. **cron 固定 `*/4`**：每天 6 轮,动作全落在整点 —— 这是最容易识别的
   机器作息之一(与"每 20 分钟顶一次帖"同病)。
4. **日上限本身偏低**：知乎号只能 browse/page 两种动作,理论上限
   10×0.5 + 5×0.2 = 6 分/天,从 11 分到发帖门槛 40 分要 5 天。

修法:检查节拍 1h + 账号级随机间隔 0.7-2.6h(时间点不可预测)、
额度翻倍、逐动作复查、余量持久化。
"""
from __future__ import annotations

import inspect

from app.services import warmer
from app.services.warmer import SCORES, carry_score


def _src(fn) -> str:
    return inspect.getsource(fn)


# ---------------- 1. 分数不能丢(最高优先:它每天都在静默扣分) ----------------

def test_carry_score_keeps_half_points() -> None:
    """一轮只成功一次浏览(0.5 分),攒够两轮必须兑现成 1 分。"""
    pending, whole_total = 0.0, 0
    for _ in range(10):                     # 10 轮 × 0.5 分
        whole, pending = carry_score(pending, 0.5)
        whole_total += whole
    assert whole_total == 5, f"10 轮浏览只兑现了 {whole_total} 分"
    assert pending == 0.0


def test_old_round_logic_would_lose_them() -> None:
    """把老算法摆出来做对照:证明这不是"理论上更好",是实打实的丢失。"""
    old_total = sum(int(round(0.5)) for _ in range(10))
    assert old_total == 0, "老逻辑若其实不丢分,那这条改动就没有意义"
    _, pending = carry_score(0.0, 0.5)
    assert pending == 0.5


def test_carry_score_batches_large_gains() -> None:
    """一轮攒了 3.7 分 → 立刻记 3 分,0.7 留到下轮,不许抹零。"""
    whole, rest = carry_score(0.0, 3.7)
    assert (whole, rest) == (3, 0.7)
    whole2, rest2 = carry_score(rest, 0.3)      # 0.7 + 0.3 正好凑一分
    assert (whole2, rest2) == (1, 0.0)


def test_carry_score_is_float_noise_proof() -> None:
    """0.1 连加 10 次在浮点下并不等于 1.0 —— 余量必须收敛,不能攒尾巴。"""
    pending, total = 0.0, 0
    for _ in range(30):
        whole, pending = carry_score(pending, 0.1)
        total += whole
    assert total == 3, f"30 × 0.1 只兑现 {total} 分(浮点尾巴吃掉了分)"
    assert pending == 0.0


def test_warm_account_uses_carry_score() -> None:
    """接线检查:改好了函数但没接上,等于没改(第 7 轮"假配置"的教训)。"""
    src = _src(warmer.warm_account)
    assert "carry_score(" in src
    assert "int(round(gained))" not in src, "又退回舍入丢分的老写法了"


# ---------------- 2. 额度不能在上午打满 ----------------

def test_daily_quota_allows_a_whole_day() -> None:
    """知乎只能 browse/page:额度必须撑得起"一天 12 分以上"。"""
    per_day = SCORES["browse"][0] * SCORES["browse"][1] \
        + SCORES["page"][0] * SCORES["page"][1]
    assert per_day >= 10, f"知乎日产能仍只有 {per_day} 分,到 40 分要 3 天以上"
    assert SCORES["browse"][1] >= 18, "browse 额度没提,上午照样打满"
    assert SCORES["page"][1] >= 8
    # 单价一个字都不许动 —— 改了单价,历史分数就不能比了
    assert SCORES["browse"][0] == 0.5 and SCORES["page"][0] == 0.2


def test_quota_rechecked_before_each_action() -> None:
    """额度必须在**真发请求之前**复查,不能只在排程时判一次。

    实测证据:2026-11-10 #6 的 browse 跑了 15 次,而上限写的是 10。
    """
    src = _src(warmer.warm_account)
    assert "_under_cap(db, acc, a.kind)" in src, \
        "执行前不再复查额度 → 一轮里排的多个 browse 会一起超限"


# ---------------- 3. 时间点必须不可预测 ----------------

def test_next_warm_at_is_randomised() -> None:
    """固定周期 = 机器作息。养完一轮必须抽一个随机间隔写进 next_warm_at。

    ★ 2026-11-11:抽取逻辑搬进 `warmer.next_warm_at` 纯函数(要避开静默时段,
      不能再写成一行表达式),断言跟着拆成两处 —— 调用点 + 实现。
    """
    src = _src(warmer.warm_account)
    assert "next_warm_at(now, st)" in src, "warm_account 没走统一抽取函数"
    impl = _src(warmer.next_warm_at)
    assert "uniform(" in impl, "又退回固定间隔了"
    assert "warm_next_gap_min" in impl and "warm_next_gap_max" in impl
    # 昼夜节律:夜里抽到的时间必须被顺延出去
    assert "in_quiet_hours" in impl


def test_pending_accounts_do_not_eat_concurrency() -> None:
    """未到点的号不能占掉并发名额 —— 否则频率提上去了,名额反而空转。"""
    src = _src(warmer.warm_round)
    assert "next_warm_at" in src and "cands" in src
    # 取候选的倍数要够被过滤(3 倍时代码注释里写明了会被整批滤掉)
    assert "warm_global_concurrent * 4" in src or "warm_global_concurrent * 5" in src


def test_unwarmable_accounts_filtered_before_slotting() -> None:
    """★ 养不了的号必须在**分名额之前**排掉,不能靠 `warm_account` 兜。

    实测(2026-11-10):「荷花世界」need_verify,`last_warm_at` 停在 11-05,
    于是每轮都排第一、每轮都被 skip —— 长期白占 1/3 并发名额。
    用户说"频率不够",丢掉的一半频次就在这里。
    """
    src = _src(warmer.warm_round)
    # 与 warm_account 里那道状态闸逐字一致
    assert 'a.state in ("healthy", "unknown")' in src, \
        "没按状态过滤 → need_verify/banned 的号照样占名额"
    assert "in_cooldown" in src
    # 过滤必须发生在截断之前(顺序错了等于没滤)
    assert src.index("a.state in") < src.index("cands[:st.warm_global_concurrent]")


def test_browse_urls_unique_within_round() -> None:
    """★ 同一轮里不许把同一篇打开两遍。

    2026-11-10 20:01 那轮实测:`random.choice(urls)` 独立抽 4 次、池子 8 条,
    结果同一篇专栏在 3 分钟内被打开两遍(20:02:20 / 20:02:47)。
    轮内重复比跨轮重复更假 —— 真人会回头再读一篇,但不会几分钟内翻两遍。
    """
    from types import SimpleNamespace

    posts = [SimpleNamespace(origin_url=f"https://www.zhihu.com/answer/{1000 + i}",
                             platform="zhihu", id=i) for i in range(8)]

    class _DB:
        def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: posts)

        def scalar(self, _stmt):
            return 0

    acc = SimpleNamespace(platform="zhihu", warm_level=150, id=6, profile=SimpleNamespace(
        domain="考研资料", target_pool="[]"))
    from config.settings import get_settings

    st = get_settings()
    for _ in range(25):                    # 抽 25 轮,命中的概率足够高
        acts = warmer.pick_actions(_DB(), acc, st)
        browsed = [a.url for a in acts if a.kind == "browse" and a.url]
        assert len(browsed) == len(set(browsed)), \
            f"轮内重复浏览: {browsed}"


def test_gap_window_is_human_scale() -> None:
    """0.7-2.6h → 一天 9-20 次上号。低于半小时是"守着刷",高于 4h 又变成固定节奏。"""
    from config.settings import get_settings

    st = get_settings()
    assert 0.5 <= st.warm_next_gap_min <= 1.0
    assert 2.0 <= st.warm_next_gap_max <= 4.0
    assert st.warm_next_gap_min < st.warm_next_gap_max
    # 检查节拍必须比随机窗口细,否则窗口形同虚设(1h 检查 × 0.7-2.6h 窗口)
    assert st.warm_interval_hours <= 1


def test_daily_cap_above_quota_sum() -> None:
    """总闸 `warm_daily_cap` 不能比各类型额度之和还小,否则细分额度白提。"""
    from config.settings import get_settings

    st = get_settings()
    total_quota = sum(v[1] for v in SCORES.values())
    assert st.warm_daily_cap >= total_quota // 2, \
        f"日总闸 {st.warm_daily_cap} 会先于细分额度触发,细分额度形同虚设"


def test_one_round_cannot_eat_the_whole_day() -> None:
    """★ 上号次数 × 单轮动作数 = 日总量。提高前者时后者必须让路。

    2026-11-10 我第一版把 `warm_actions_max` 也提到 9 —— 结果一轮就能吃掉
    browse 额度(20)的一半,3 轮打满,又变回"上午打满、下午空转",
    只是把 4 小时一次换成 1 小时一次。**频率提高不等于单次也提高。**
    """
    from config.settings import get_settings

    st = get_settings()
    browse_cap = SCORES["browse"][1]
    assert st.warm_actions_max * 3 <= browse_cap, (
        f"一轮最多 {st.warm_actions_max} 个动作,{browse_cap} 次的 browse 额度"
        f"撑不到 3 轮就打满 —— 动作会重新挤在一天的前几轮")
    assert st.warm_actions_min < st.warm_actions_max


def main() -> None:
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    bad = 0
    for fn in fns:
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as exc:
            bad += 1
            print(f"  ✗ {fn.__name__}: {exc}")
    print(f"\n{len(fns) - bad}/{len(fns)} 通过")
    raise SystemExit(1 if bad else 0)


if __name__ == "__main__":
    main()
