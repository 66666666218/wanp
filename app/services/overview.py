# -*- coding: utf-8 -*-
"""全局计数口径（2026-10-22 架构审查 P0-1 / M3）。

## 为什么要有这个模块

审查前，"总览那几个数"是**写在 API 层里的**（`app/api/system.py:dashboard`
自己拼了 10 个 `db.query(...).count()`）。后果：这些口径只有 HTTP 这一条路
拿得到 —— 调度器要按"待转存 > N"报警、`tools/doctor.py` 要体检，都只能
各写一份 ⇒ 又是判据漂移。

正确做法（`pan_health.tick()` 已经这么干了：API 和调度器共用同一份判据）：
**计数规则住在 services，API 只做校验 + 调用 + 序列化。**

★ 本模块只做"数数"，不做决策、不发请求、不写库。
"""
from __future__ import annotations

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.db.models import (Account, Material, PanLink, PublishedPost,
                           PublishTask, SourcePost, Target, WarmLog)
from app.services.pan_status import count_usable, count_total

#: 三个平台的**能力清单**(2026-10-21 控制台要用;2026-10-22 M3 从 api/system.py
#: 下沉到这里)。
#:   `publish` / `comment` = 发布通道是否真接了口(不是基类占位);
#:   `metrics` = 数据回流(PostMetric)是否接上;
#:   `proxy_only` = 发布是否必须走浏览器(协议走不通的平台)。
#: ★ 这里写死而不是运行时反射,是因为"方法存在"不等于"接好了" ——
#:   基类有默认实现,反射会把它算成已接。改能力必须同步改这张表,
#:   并在冒烟里加断言(第 ⑬ 条:文档声称的能力要和代码对一遍)。
#: ★ 住在这里(而不是 API 层)是因为"某平台还缺什么"是**业务判断**,
#:   `tools/doctor.py` 体检、调度器报缺口都要用同一份,不能只有 HTTP 这条路能拿到。
PLATFORM_CAPS: dict[str, dict] = {
    "tieba": {"publish": True, "comment": True, "metrics": True,
              "browser": True, "anon_collect": True},
    "zhihu": {"publish": True, "comment": True, "metrics": True,
              "browser": True, "anon_collect": False},
    "weibo": {"publish": True, "comment": True, "metrics": True,
              "browser": False, "anon_collect": False},
}

#: 平台中文名(控制台展示用)
PLATFORM_NAMES: dict[str, str] = {"tieba": "贴吧", "zhihu": "知乎", "weibo": "微博"}

#: 登记账号的命令提示(控制台"缺号"时直接给人能粘的)
CAPTURE_CMD = ("python tools/login_capture.py --platform {plat} "
               "--label {plat}1 --apply")


def alive_pair(db: Session, *conds) -> tuple[int, int]:
    """`(总数, 存活数)` —— 存活率统计的**唯一聚合实现**。

    ★ 为什么必须走这里:以前 `strategist._alive_ratio` 与 `survival` 各写一份
      `func.sum(case((alive,1),else_=0))`,表达式一模一样却分属两处;
      而更早就踩过一次坑 —— 用 `select(PublishedPost)` 全表拉进 Python 再过滤,
      在 plan() 的三重循环里等于"全表扫 × 账号数",数据量上来会跑到分钟级。
      所以这里一律走 SQL 聚合,别处不许再手写这个 case 表达式。
    """
    q = (select(func.count(),
                func.sum(case((PublishedPost.alive.is_(True), 1), else_=0)))
         .where(*conds))
    total, alive = db.execute(q).one()
    return int(total or 0), int(alive or 0)


def counts(db: Session) -> dict[str, int]:
    """控制台总览要的那几个数。**口径与 `pan_status` 同源**。

    键名与页面 `/api/dashboard` 的 `counts` 一一对应,别改名(页面按名取)。
    """
    published, alive = alive_pair(db)
    n_reused = int(db.scalar(select(func.count()).select_from(PanLink).where(
        PanLink.status == "reused")) or 0)
    n_dup = int(db.scalar(select(func.count()).select_from(PanLink).where(
        PanLink.status == "duplicate")) or 0)
    return {
        "source_posts": int(db.scalar(
            select(func.count()).select_from(SourcePost)) or 0),
        # ★ 盘链口径统一走 pan_status,不再在这里手写 ("done","reused")
        "pan_links": count_total(db),
        "pan_done": count_usable(db),
        "pan_reused": n_reused,
        "pan_duplicate": n_dup,
        "materials_pending": int(db.scalar(
            select(func.count()).select_from(Material).where(
                Material.state == "pending")) or 0),
        "tasks_pending": int(db.scalar(
            select(func.count()).select_from(PublishTask).where(
                PublishTask.status == "pending")) or 0),
        "published": published,
        "alive": alive,
    }


def platform_rows(db: Session) -> list[dict]:
    """★ 逐平台总览:每个平台**现在能干什么、缺什么**。

    ★ 2026-10-22 M3:这段原来在 `app/api/system.py:/platforms` 里 ——
      于是"某平台缺账号/缺素材/回流没接"这套判断只有 HTTP 一条路能拿到,
      doctor 体检想复用只能再抄一份。现在下沉到这里,API 只做序列化。

    ⚠️ 不因为"账号数为 0"就**不返回这个平台** —— 恰恰相反,0 号才是
    要显示出来的信息(第 ㉘ 条:判据要带"当前环境是否需要它")。

    ⚠️ 不统计 PanLink:`pan_links` 表**没有 platform 列**(按 origin_url
    全局去重),拿不到"某平台采到多少链"。硬放一个恒 0 的字段就是
    假接线(第 ⑫ 条)—— 平台不给的字段不放键。
    """
    from datetime import datetime, timedelta

    day_ago = datetime.now() - timedelta(hours=24)
    out: list[dict] = []
    for plat, caps in PLATFORM_CAPS.items():
        accs = [a for a in db.query(Account).filter(
            Account.platform == plat).all() if a.enabled]
        usable = sum(1 for a in accs if a.state in ("healthy", "unknown"))
        posts = db.query(SourcePost).filter(SourcePost.platform == plat).count()
        targets = db.query(Target).filter(Target.platform == plat).count()
        warm_today = db.query(WarmLog).filter(
            WarmLog.account_id.in_([a.id for a in accs]),
            WarmLog.ts >= day_ago).count() if accs else 0
        st_dist: dict[str, int] = {}
        for a in accs:
            st_dist[a.state] = st_dist.get(a.state, 0) + 1
        # 缺口(按严重程度排,取第一条当主提示)
        gaps = []
        if not accs:
            gaps.append("缺账号")
        if caps["publish"] and not accs:
            gaps.append("发布通道已接,但没有号可用")
        if caps["metrics"] is False:
            gaps.append("数据回流(PostMetric)未接")
        if plat == "weibo" and posts == 0:
            gaps.append("没有素材(微博采集必须带登录态)")
        if plat == "zhihu" and posts and not targets:
            gaps.append("知乎无目标位 —— 发文章不需要,属正常")
        best_warm = max((a.warm_level for a in accs), default=0)
        out.append({
            "platform": plat,
            "name": PLATFORM_NAMES.get(plat, plat),
            "caps": caps,
            "accounts": len(accs),
            "accounts_usable": usable,
            "states": st_dist,
            "source_posts": posts,
            "targets": targets,
            "warm_actions_24h": warm_today,
            "best_warm_level": best_warm,
            "gaps": gaps,
            "capture_cmd": CAPTURE_CMD.format(plat=plat),
        })
    return out
