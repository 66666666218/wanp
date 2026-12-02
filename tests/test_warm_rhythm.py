"""养号节律的形态守卫(2026-11-11)。

这三条都不是"代码错了",是"跑起来像不像人" —— 只有把判据钉成测试,
下次调整频率时才不会又把形态改回去。

1. 停留不能是 8 秒。`reading_time("")` 恒取下限,五个动作连刷间隔 5-6 秒;
2. 凌晨不上号。静默时段以前只挡发布,不挡养号;
3. 触发时刻不能量化到整点。jitter 5 分钟配 1 小时节拍 = 整点准时开机器。
"""
from __future__ import annotations

import inspect
import statistics
from datetime import datetime, timedelta

from app.services.bionic import dwell_time, in_quiet_hours
from app.services.warmer import next_warm_at, warm_round
from config.settings import get_settings


def test_dwell_is_reading_scale() -> None:
    """浏览停留中位数必须是"读得进去"的量级,不是"一眼扫过"。"""
    vals = [dwell_time("browse") for _ in range(2000)]
    med = statistics.median(vals)
    assert 20 <= med <= 60, f"浏览停留中位 {med}s 不像在阅读(旧值恒 8s)"
    assert min(vals) >= 5
    # 必须真有抖动:真人不会每帖停一样久
    assert statistics.pstdev(vals) > 10


def test_dwell_shorter_for_lighter_actions() -> None:
    """主页/评论比正文短 —— 但不是全都 8 秒。"""
    browse = statistics.median([dwell_time("browse") for _ in range(800)])
    profile = statistics.median([dwell_time("profile") for _ in range(800)])
    assert profile < browse
    assert profile > 5, "主页也不该是秒开秒关"


def test_page_dwell_decays() -> None:
    """翻页后停留递减(真人扫读),但不为零。"""
    p1 = statistics.median([dwell_time("browse", 1) for _ in range(500)])
    p3 = statistics.median([dwell_time("browse", 3) for _ in range(500)])
    assert p3 < p1
    assert p3 > 4


def test_next_warm_at_never_lands_in_quiet_hours() -> None:
    """凌晨不上号 —— 顺延逻辑不能把号丢在静默段里。"""
    st = get_settings()
    # 取多个起点:深夜起点必然把间隔推入静默段
    starts = [datetime(2026, 11, 11, h, m)
              for h in (0, 1, 3, 5, 6, 22, 23) for m in (0, 17, 41)]
    for start in starts:
        for _ in range(40):
            t = next_warm_at(start, st)
            assert t > start
            assert not in_quiet_hours(t, st), (
                f"起点 {start} 抽到 {t} 落在静默时段"
                f"({st.quiet_from_hour}-{st.quiet_to_hour} 点)")


def test_next_warm_at_is_not_a_fixed_clock_time() -> None:
    """被顺延的号不能全都精准落在同一个整点 —— 那比凌晨活动更假。"""
    st = get_settings()
    start = datetime(2026, 11, 11, 0, 10)
    mins = {next_warm_at(start, st).minute for _ in range(300)}
    assert len(mins) > 15, f"顺延后分钟值只有 {len(mins)} 种,聚成一堆了"


def test_warm_round_skips_in_quiet_hours() -> None:
    """整轮兜底:静默时段调进来直接返回,不发任何动作。"""
    src = inspect.getsource(warm_round)
    assert "in_quiet_hours" in src
    # 必须出现在取候选**调用**之前(docstring 里也提到过 hub.pick,不能拿它当锚)
    assert src.index("in_quiet_hours(None, st)") < src.index("cands = hub.pick")


def test_warm_jitter_exceeds_grace_violation() -> None:
    """★ jitter 必须小于 misfire_grace_time,否则轮次被静默丢弃。

    APScheduler 把"触发时间已过 > grace"判成 misfire **跳过**。
    放大 jitter 却不放大 grace,等于把养号作业杀掉了大半。
    """
    from app.services import scheduler as sch

    src = inspect.getsource(sch)
    assert "jitter = 2400" in src, "养号 jitter 退回 5 分钟 = 整点开机器"
    assert "grace = 2700" in src
    assert "misfire_grace_time=grace" in src, \
        "add_job 没接 grace,jitter 放大后会被判 misfire 跳过"


def test_warm_stall_tolerance_covers_jitter() -> None:
    """停摆判据要容得下 jitter,否则自己的告警把自己判死。"""
    from app.services.job_status import _JOB_INTERVALS

    interval = _JOB_INTERVALS["warm"]
    tolerance = interval * 2.5 + 5
    worst_gap = interval + 2400 / 60          # 节拍 + 最大推迟
    assert worst_gap < tolerance, (
        f"最坏间隔 {worst_gap:.0f} 分钟 > 停摆容差 {tolerance:.0f} 分钟,"
        "会周期性地误报 warm 停滞")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    bad = 0
    for fn in fns:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            bad += 1
            print(f"  FAIL {fn.__name__}: {exc}")
    print(f"\n{len(fns) - bad}/{len(fns)} 通过")
    raise SystemExit(1 if bad else 0)
