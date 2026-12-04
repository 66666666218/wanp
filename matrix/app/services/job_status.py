# -*- coding: utf-8 -*-
"""作业心跳的**判据**单一来源(2026-10-24 夜审第 4 轮,从 scheduler.py 抽出)。

## 为什么要有这个模块

"作业该来没来"这个判据有三个消费方:

- 调度器巡检 `scheduler._run_monitor`(判停滞 → critical 告警)
- 看板 `GET /api/jobs`(`views.jobs`,页面上的"停滞"徽标)
- 网盘自检 `pan_health.run_checks` 的 bridge 项

三处各写一遍,迟早漂移,然后看板显示"正常"、巡检却在报警。而判据又同时
被 scheduler(**执行方**)和 pan_health(**消费方**)引用 —— 放在 scheduler
里会让 `pan_health → scheduler → pan_health` 成环(架构护栏:不许循环
依赖)。判据本身是**无执行权限的纯读判断**,本来就不该住在执行方里。

★ 纪律:间隔表与停滞判据**只在这里定义一次**,别处一律 import。
本模块只读 `job_heartbeats`,不写、不起作业(写在 scheduler 的 `_beat`)。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import JobHeartbeat

#: 作业 → 期望最大间隔(分钟)。★ 心跳巡检判"该来没来"用:
#   超过 间隔×2.5 + 5 分钟才算停滞(给 misfire_grace(300s)/coalesce
#   合并留容错,否则"晚到一分钟"也会被报成 critical)
_JOB_INTERVALS: dict[str, int] = {
    "collect": 120, "bridge": 30, "plan": 360, "publish": 10,
    # ★ warm 由 240 改 60(2026-11-10):检查节拍改成每小时了,
    #   滞停判据 = 间隔×2.5+5,240 会让"养号 10 小时没跑"都不报警。
    #   ⚠️ 注意区分:作业**跑空**(所有号都没到 next_warm_at)照常落心跳,
    #   所以不会误报 —— 这里判的是"调度器没调它",不是"它没干活"。
    "warm": 60, "survival": 20, "bump": 20, "audit": 720,
    "monitor": 10, "attribution": 1440, "panhealth": 1440,
    "backup": 1440,
    # ★ 业务库取材(2026-11-23):一天两班(7:20/13:20),真实最大缺口 18h
    #   (13:20 → 次日 7:20)。这里填 720(12h)不是"12 小时没跑就该报"——
    #   判据是 ×2.5+5 = 30h,意思是**整天都没取到料**才值得看一眼。
    #   松的理由:它是补料作业,漏一班只是池子少两条,不会卡住发帖;
    #   卡紧了会在每个正常跨夜的上午报假红(假红和假绿同罪)。
    #   ★ 不填的后果是**漏报**:`stalled_jobs` 只遍历这张表,不在表里的作业
    #   等于永不体检 —— 沉默比吵更贵。
    "redu": 720,
    # ★ 资源供给巡检(2026-11-23):2026-12-02 起每 6 小时一班(3/9/15/21 点 50)。
    #   间隔必须跟着改:填 1440 会让"连着两天没探"才报,而实际 6h 就该有
    #   一班 —— 判据比真实节拍松 40 倍,停三班都看不见(多把尺子同源)。
    #   现在 ×2.5+5 = 15h:连停两班必报。
    "pansupply": 360,
    # ★ 账号体检(2026-11-24 补,审计 #4):scheduler.py 早就注册了每天 09:40
    #   的 `acctcheck`,但这里漏登记 ⇒ `stalled_jobs` 不遍历它(停了不报)、
    #   `/api/jobs` 看板也不列它。封号体检静默失效比吵更贵。
    "acctcheck": 1440,
}


def check_coverage(job_ids: set[str] | list[str]) -> list[str]:
    """返回"注册了却没有心跳判据"的作业 id —— 空列表 = 全覆盖。

    ★ 为什么单开纯函数(2026-11-24):`_JOB_INTERVALS` 在这里、`JOBS` 在
      scheduler,而两处不能互相 import(job_status 被 scheduler/pan_health
      共用,反向 import 会成环)。让调用方把自己的 job id 传进来比各写一份
      强。注册时调一次,以后再漏登记当场可见。
    """
    return sorted(set(job_ids) - set(_JOB_INTERVALS) - {_BOOT_JOB_ID})

#: 冷启动标记(2026-10-24 夜审第 4 轮):`register()` 启动时落一枚 `_boot`
#: 心跳,`stalled_jobs` 靠它区分"调度器刚起,作业还没轮到第一班"和"调度器
#: 死了,作业不来了"。它不是作业(不在 `_JOB_INTERVALS` 里),不会被判停滞。
_BOOT_JOB_ID = "_boot"


def stalled_jobs(db: Session, now: datetime | None = None
                 ) -> list[tuple[str, float, int]]:
    """★ "该来没来"的作业:`[(job_id, 已等待分钟, 期望间隔分钟)]`。

    判据 = 间隔×2.5 + 5 分钟:给 misfire_grace(300s)/coalesce 合并留容错。
    卡太紧会把"晚到一分钟"报成 critical —— 运营学会忽略告警比没有告警更糟。

    ★ 冷启动宽限:作业自己的判据同时也是宽限窗。调度器刚起(`register()`
      落的 `_boot` 心跳)还没过一个判据周期,该作业只是"没轮到第一班",
      不是停滞 —— 桌面端每次开会话都隔几小时,没这段就是每次开会话的
      前 30~80 分钟全作业报 critical 的假红(第 ㉘ 条:假红和假绿同罪;
      2026-10-20 心跳冻结造成 4 条假 job_stalled 已是同款后果)。
      宽限过期后真停滞照判,不是免死金牌。
    """
    now = now or datetime.now()
    beats = {b.job_id: b for b in db.scalars(select(JobHeartbeat)).all()}
    _boot = beats.get(_BOOT_JOB_ID)
    _boot_age_min = ((now - _boot.last_run_at).total_seconds() / 60
                     if _boot is not None else None)
    out = []
    for job_id, interval_min in _JOB_INTERVALS.items():
        b = beats.get(job_id)
        if b is None:
            continue          # 从未跑过(刚装/刚清库):不误报
        tol = interval_min * 2.5 + 5
        if _boot_age_min is not None and _boot_age_min < tol:
            continue          # 冷启动宽限内:还没轮到第一班,不算停滞
        gap = (now - b.last_run_at).total_seconds() / 60
        if gap > tol:
            out.append((job_id, gap, interval_min))
    return out
