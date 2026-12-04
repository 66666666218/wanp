# -*- coding: utf-8 -*-
"""资源供给体检:账号能不能转、链还能不能打开(2026-11-23)。

## 这一层解决的问题
`pan_health` 只查"配额够不够、队列堵没堵",它有两个盲区:

**① 账号假绿。** 账号 `blocked=0`,但 `blocked_reason` 里写着
「41030 当前用户封禁转存功能受限」。于是池子看着"有号在用",转存却一条
都成不了;队列里 `failed` 越堆越多,人只会以为是"这批链接质量差"。

**② 已发链从不复检。** 发帖前的 `pan_bridge.verify` 只管**那一条**、
还带 6h TTL(`pan_verify_ttl_h`);发出去之后没人回头看。实测(redu 库
519 条自有分享链抽样,匿名打夸克 token 接口):

| 库存年龄段 | 活/样本 | 死因 |
|---|---|---|
| 近 3 天转存 | 1/8 | `41031 分享者用户封禁` |
| 7–30 天 | 0/8 | 同上 |
| 更早(9,206 条) | 1/10 | 同上 |

死因不是"自然过期",是**上游账号被批量封禁**。而导航页
(`tools/gen_nav_site.py`)把 `done/reused` 的链全列出来 —— 知乎帖的 CTA
全指那里。**内容越准,把人送进死链越狠。**

## 两件事,职责分开
1. `refresh()` —— 抽样探活,把 `alive/alive_reason/alive_checked_at`
   写回 `pan_links`。只写这三个字段,不动 `status`(状态机归 pan_bridge)。
2. `summary()` —— 一次算清"供给还能不能支撑发帖",给面板/告警/发帖闸用。

## 口径(每条都有实测依据)
- **"在用"≠"能用"**:`enabled` + `blocked=0` + `blocked_reason` 不含
  封禁/失效/将满/不足,三条全过才算可用。
- **未知不判死**:探不到写 `None` 而不是 0。一次网络抖动不该把整库判废;
  下轮再查才是正确处置。
- **抽样分两层**:新链(`created_at` 近 3 天)一半、其余按"最久没查"一半。
  只抽旧链会漏掉"刚做出来就是死的";只抽新链会得出"挺健康"的错觉。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db.models import PanAccount, PanLink
from app.infra import pan_liveness
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: `blocked_reason` 里出现这些词 = 这个号不能用来转存(哪怕 blocked=0)
_DEAD_HINTS = ("封禁", "退役", "失效", "将满", "不足", "空间已满")

#: 巡检结果超过这个小时数就算"没查过"
STALE_HOURS = 36

#: 只有这两种状态会真的发出去(与 `gen_nav_site` / `publisher.link_for` 同口径)
LIVE_STATUSES = ("done", "reused")


def account_state(row: PanAccount) -> str:
    """`ok` / `blocked` / `off` —— 三态,别把"未知"混进"可用"。"""
    if not row.enabled:
        return "off"
    if row.blocked:
        return "blocked"
    reason = row.blocked_reason or ""
    if any(h in reason for h in _DEAD_HINTS):
        return "blocked"
    return "ok"


def usable_accounts(db: Session) -> list[PanAccount]:
    return [r for r in db.execute(select(PanAccount)).scalars().all()
            if account_state(r) == "ok"]


#: 这些词说明**分享权**没了,不只是空间满
_NO_SHARE_HINTS = ("封禁", "退役", "失效")


def can_build_link(row: PanAccount) -> bool:
    """这个号现在**还能不能建分享链** —— 和"能不能转存"是两件事。

    ★ 2026-11-25 用户点破:"网盘虽然被封了,但是里面的资源可以使用"。
      实测三层分开:夸克 #7 `41029 封禁分享功能`(建不了链)、
      百度 #2/#8 只是"空间满+VIP 掉"(**建链照样成功,读者能打开**)。
      `/share/pset` 不占空间,所以"空间将满"只该挡转存,不该被读成"这个号废了" ——
      以前面板把它们混成一句"不可用",人就会以为整个网盘侧全灭。
    """
    if not row.enabled:
        return False
    reason = row.blocked_reason or ""
    return not any(h in reason for h in _NO_SHARE_HINTS)


def _pick(db: Session, limit: int) -> list[PanLink]:
    """挑要探的链:新链一半,其余给"最久没查过"的一半。"""
    half = max(1, limit // 2)
    base = select(PanLink).where(PanLink.status.in_(LIVE_STATUSES),
                                 PanLink.our_url.like("http%"))
    fresh = db.execute(base.order_by(PanLink.created_at.desc()).limit(half)).scalars().all()
    fresh_ids = {r.id for r in fresh}
    old = db.execute(
        base.where(PanLink.id.notin_(fresh_ids))
        .order_by(PanLink.alive_checked_at.asc().nulls_first())
        .limit(max(0, limit - len(fresh)))
    ).scalars().all()
    return list(fresh) + list(old)


def refresh(db: Session, *, limit: int = 12, st: Settings | None = None,
            interval: float | None = None) -> dict:
    """抽样探活并落库。**只写存活三字段**,不动状态机、不动 `checked_at`。"""
    st = st or get_settings()
    rows = _pick(db, limit)
    if not rows:
        return {"checked": 0, "alive": 0, "dead": 0, "unknown": 0,
                "detail": [], "reason": "没有可探的已发链"}

    items = [{"url": r.our_url, "pwd": r.pwd} for r in rows]
    results = pan_liveness.probe_many(
        items, interval=st.pan_probe_interval if interval is None else interval,
        timeout=st.pan_probe_timeout)

    now = datetime.now()
    alive = dead = unknown = 0
    detail: list[dict] = []
    for row, res in zip(rows, results):
        if res["alive"] is True:
            row.alive, alive = 1, alive + 1
        elif res["alive"] is False:
            row.alive, dead = 0, dead + 1
        else:
            # 探不到就退回"未知"。不能留着上一轮的判决冒充本轮结论
            row.alive, unknown = None, unknown + 1
        row.alive_reason = res["reason"][:120]
        row.alive_checked_at = now
        detail.append({"id": row.id, "kind": row.kind, "url": row.our_url,
                       "alive": res["alive"], "reason": res["reason"]})

    db.commit()
    logger.info("资源供给巡检:%s 条 → 活 %s / 死 %s / 未知 %s",
                len(rows), alive, dead, unknown)
    return {"checked": len(rows), "alive": alive, "dead": dead,
            "unknown": unknown, "detail": detail}


def refresh_src_ttl(db: Session, *, limit: int = 20,
                    st: Settings | None = None,
                    interval: float | None = None,
                    now: datetime | None = None) -> dict:
    """重探**借链原链**的 TTL 判决(2026-11-27)。

    ## 为什么单独需要它
    `link_fallback.is_borrowable` 要求 `src_checked_at` 在 TTL(默认 12h)内,
    过期就说"要重探" —— 但此前**全项目没有任何执行者**:唯一的写入点在
    手工 CLI `tools/link_readers_view.py`,而且它还 `filter(src_alive IS NULL)`
    把 `src_alive=1` 的链排除在外。结果 911 条判活的原链时间戳全冻结在
    同一天;三天后整库借链一起"过期",贴吧 #4 就卡在
    `preflight_fail` 死锁里(原链实测还活着,只是没人刷新判决)。

    ## 判据(与 `is_borrowable` 同源,不许另写一套)
    - 只探 `src_alive == 1` 且判决**过期**的:没探过的不在此列(另有 CLI 补)。
    - 优先探 `borrow_material_id` 非空的 —— 已被物料认领的链最可能卡住发帖。
    - 三态写回:`True→1 / False→0 / None→None`。探不到退回未知,
      **不冒充旧判决**(和 `refresh()` 同一纪律)。
    - 串行 + 间隔:夸克匿名接口有频率闸,并发会成片返回空响应。

    返回 `{"checked","alive","dead","unknown","detail"}`。
    """
    st = st or get_settings()
    now = now or datetime.now()
    cut = now - timedelta(hours=max(1, int(st.pan_borrow_ttl_h)))
    rows = db.scalars(
        select(PanLink).where(
            PanLink.src_alive == 1,
            PanLink.origin_url.like("http%"),
            PanLink.src_checked_at.is_not(None),
            PanLink.src_checked_at < cut)
        .order_by(PanLink.borrow_material_id.is_(None),
                  PanLink.src_checked_at.asc())
        .limit(limit)).all()
    if not rows:
        return {"checked": 0, "alive": 0, "dead": 0, "unknown": 0,
                "detail": [], "reason": "没有判决过期的借链原链"}

    items = [{"url": r.origin_url, "pwd": r.src_pwd or ""} for r in rows]
    results = pan_liveness.probe_many(
        items, interval=st.pan_probe_interval if interval is None else interval,
        timeout=st.pan_probe_timeout)

    alive = dead = unknown = 0
    detail: list[dict] = []
    for row, res in zip(rows, results):
        v = res["alive"]
        if v is True:
            row.src_alive, alive = 1, alive + 1
        elif v is False:
            row.src_alive, dead = 0, dead + 1
        else:
            # 探不到退回未知,不能拿三天前的"活"冒充本轮结论
            row.src_alive, unknown = None, unknown + 1
        row.src_alive_reason = res["reason"][:120]
        row.src_checked_at = now
        detail.append({"id": row.id, "kind": row.kind, "url": row.origin_url,
                       "alive": v, "reason": res["reason"]})
    db.commit()
    logger.info("借链原链判决刷新:%s 条 → 活 %s / 死 %s / 未知 %s",
                len(rows), alive, dead, unknown)
    return {"checked": len(rows), "alive": alive, "dead": dead,
            "unknown": unknown, "detail": detail}


def summary(db: Session, st: Settings | None = None) -> dict:
    """供给健康度 —— **"现在还能不能发资源帖"的唯一判据来源**。"""
    st = st or get_settings()

    accs = db.execute(select(PanAccount)).scalars().all()
    by_state: dict[str, list[dict]] = {"ok": [], "blocked": [], "off": []}
    link_only_n = 0
    for r in accs:
        st_ = account_state(r)
        linkable = can_build_link(r)
        #: "不能转存但能建链"是**最常见的真实状态**(空间满、VIP 掉),
        #: 必须单独计数,否则面板只剩一句"不可用",看着像整个盘都废了。
        if st_ != "ok" and linkable:
            link_only_n += 1
        by_state[st_].append({
            "id": r.id, "kind": r.kind, "blocked": bool(r.blocked),
            "reason": (r.blocked_reason or "")[:100],
            "can_build_link": linkable,
        })

    live_filter = (PanLink.status.in_(LIVE_STATUSES), PanLink.our_url.like("http%"))
    total = db.scalar(select(func.count()).select_from(PanLink).where(*live_filter)) or 0
    alive_n = db.scalar(select(func.count()).select_from(PanLink)
                        .where(*live_filter, PanLink.alive == 1)) or 0
    dead_n = db.scalar(select(func.count()).select_from(PanLink)
                       .where(*live_filter, PanLink.alive == 0)) or 0
    checked_n = alive_n + dead_n
    unknown_n = total - checked_n

    cut = datetime.now() - timedelta(hours=STALE_HOURS)
    fresh_n = db.scalar(select(func.count()).select_from(PanLink)
                        .where(*live_filter, PanLink.alive_checked_at.is_not(None),
                               PanLink.alive_checked_at >= cut)) or 0
    last_checked = db.scalar(select(func.max(PanLink.alive_checked_at)))

    pending = db.scalar(select(func.count()).select_from(PanLink)
                        .where(PanLink.status == "pending")) or 0
    pending_no_our = db.scalar(select(func.count()).select_from(PanLink)
                               .where(PanLink.status == "pending",
                                      or_(PanLink.our_url == "", PanLink.our_url.is_(None)))) or 0
    failed = db.scalar(select(func.count()).select_from(PanLink)
                       .where(PanLink.status == "failed")) or 0

    fail_top = [
        {"reason": (why or "")[:70], "n": n}
        for why, n in db.execute(
            select(PanLink.dead_reason, func.count())
            .where(PanLink.status.in_(("failed", "skipped")))
            .group_by(PanLink.dead_reason).order_by(func.count().desc()).limit(5)
        ).all() if why
    ]

    dead_rate = (dead_n / checked_n * 100) if checked_n else None
    verdict, ok = ("ok", True) if by_state["ok"] else (
        ("down", False) if any(a["reason"] for a in by_state["blocked"]) else ("unknown", False))

    return {
        "ok": ok,
        "verdict": verdict,
        "accounts": {"ok": by_state["ok"], "blocked": by_state["blocked"],
                     "off": len(by_state["off"]), "total": len(accs),
                     #: 不能转存、但**还能用盘内已有资源建链**的号数
                     "link_only": link_only_n},
        "links": {"total": total, "alive": alive_n, "dead": dead_n,
                  "unknown": unknown_n, "checked": checked_n,
                  "dead_rate": round(dead_rate, 1) if dead_rate is not None else None,
                  "fresh_checked": fresh_n,
                  "last_checked_at": str(last_checked or ""),
                  "stale": fresh_n == 0},
        "queue": {"pending": pending, "pending_without_link": pending_no_our,
                  "failed": failed},
        "fail_top": fail_top,
        "note": _note(by_state, alive_n, dead_rate, total, link_only_n),
    }


def _note(by_state: dict, alive_n: int, dead_rate: float | None, total: int,
          link_only_n: int = 0) -> str:
    """一句人话结论。别只丢数字 —— 得说清卡在哪一环。"""
    if not by_state["ok"]:
        reasons = [a["reason"] or a["kind"] for a in by_state["blocked"]][:2]
        tail = (f";另有 {link_only_n} 个号**只是空间满、仍可用盘内已有资源建链**"
                if link_only_n else "")
        return (("没有可转存的网盘账号:" + ";".join(reasons)) if reasons
                else "没有启用的网盘账号") + tail
    if total == 0:
        return "没有已发链,只能发干货"
    if dead_rate is None:
        return "已发链还没探过活,先跑一次巡检"
    if alive_n == 0:
        return f"已探 {total} 条链**全部打不开**(死率 {dead_rate:.0f}%),资源帖发出去就是空头支票"
    if dead_rate >= 60:
        return f"死率 {dead_rate:.0f}%,可用 {alive_n} 条 —— 先补链再放量"
    return f"可用 {alive_n} 条,死率 {dead_rate:.0f}%"
