# -*- coding: utf-8 -*-
"""素材供给水位 —— 回答一个问题:**「还能发几天」。**

★ 为什么必须单独做这件事
  补料器(`strategist.ensure_persona_materials`)与本模块(告警)共用同一条水位线:
  `settings.supply_warn_days`(默认 5 天≈5 条)。2026-11-27 之前补料线写死 3 条
  (≈2 天),比告警线低 —— 看板说"偏紧"时补料器还在睡,等它动手已见底。
  补料依赖"盘链可用 + 源帖没被用过 + LLM 生成成功"三件事同时成立,
  任何一环那天出问题 → 断供。而**断供的表现不是报错**,是 `publish` 作业
  "正常执行、发布 0 条":日志一片安宁,看板上只有几个不变的计数。这是整套
  系统里最隐蔽的故障形态,比作业崩溃难查得多。

★ 粒度:按 **(赛道, 平台)** —— 不是按赛道,也不是按账号
  - 按账号分:同一个平台的两个号共吃一份库存,分开算会把同一批料数两遍,
    两行都说"够",合起来其实不够。
  - 按赛道分:素材是**按平台文体**生成的(`platform_hint`:知乎 800-1500 字
    回答体 / 微博 140-300 字),给知乎写的那 10 条一条也发不到微博上。
    只看赛道会得出"还有 10 条"这种假富裕。
  - (赛道, 平台) 正好是补料器 `stock[(domain, platform)]` 的口径 —— 页面、
    告警、补料三处必须是同一把尺子,否则会出现"看板说够、补料器在拼命补"。

★ 两条不许省的口径
  - **只统计有账号需要的 (赛道, 平台)**:没人要的存量永远发不出去,算进来
    就是一条永不消失的假告警 —— 告警一旦有假,人就开始忽略所有告警。
  - **库存只算"真能用"的素材**:挂的盘链已 `dead`/`failed` 的 pending 素材,
    发布前 `ensure_link_ready` 会拦,计进库存等于自欺。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Account, AccountProfile, Material, PanLink, PublishedPost
from app.services.pan_status import is_usable

#: 告警 kind。key = `{赛道}:{平台}`,一个需求格子一条 —— 按账号分会一次刷出
#: 十几条同因告警,按赛道分会漏掉"知乎够了、微博没了"。
KIND = "supply_low"

#: 需求窗口(天)。7 天太短(总量小,单日波动就能把日均打到 0.1),30 天太长
#: (穿越了封号与改规则)。14 天:够平滑,又不会把上个月的节奏当成今天的需求。
WINDOW_DAYS = 14

LEVEL_CN = {"ok": "充足", "tight": "偏紧", "starved": "断供在即", "idle": "无消耗"}

#: 排序权重:页面按"最危险在前"排,人不用自己找
_RANK = {"starved": 0, "tight": 1, "idle": 2, "ok": 3}


def _needs(db: Session) -> dict[tuple[str, str], list[Account]]:
    """(赛道, 平台) → 需要这份库存的启用账号。

    ⚠️ 没有画像 / 画像里没填域的老号**不参与**:它们在 `plan` 里能接受任何
       赛道(`if p and p.domain` 才拦),算进某个格子会让那个格子的日均凭空
       变大,进而凭空"断供"。
    """
    rows = db.execute(
        select(Account, AccountProfile)
        .join(AccountProfile, AccountProfile.account_id == Account.id, isouter=True)
        .where(Account.enabled.is_(True))).all()
    out: dict[tuple[str, str], list[Account]] = {}
    for acc, prof in rows:
        dom = (prof.domain or "").strip() if prof is not None else ""
        if not dom:
            continue
        out.setdefault((dom, acc.platform), []).append(acc)
    return out


def _pending(db: Session) -> list[tuple[str, str]]:
    """所有**真能发**的待用素材,返回 `(赛道, 平台归属)`。

    链已死的跳过 —— 素材还在库里,但发布前 `ensure_link_ready` 会拦,
    计进库存等于自欺。
    """
    out: list[tuple[str, str]] = []
    for m in db.scalars(select(Material).where(Material.state == "pending")).all():
        if m.pan_link_id is not None:
            if not is_usable(db.get(PanLink, m.pan_link_id)):
                continue
        dom = (m.domain or "").strip()
        if not dom:
            continue
        out.append((dom, (m.platform_hint or "").strip()))
    return out


def _stock(rows: list[tuple[str, str]],
           keys: set[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """按需求格子数库存(平台归属为空 = 通用,每个平台都算一份)。"""
    stock: dict[tuple[str, str], int] = {}
    for dom, hint in rows:
        for key in keys:
            if key[0] == dom and (not hint or hint == key[1]):
                stock[key] = stock.get(key, 0) + 1
    return stock


def _published(db: Session, days: int) -> dict[int, int]:
    since = datetime.now() - timedelta(days=days)
    rows = db.execute(
        select(PublishedPost.account_id, func.count())
        .where(PublishedPost.published_at >= since)
        .group_by(PublishedPost.account_id)).all()
    return {int(aid): int(n) for aid, n in rows if aid is not None}


def status(db: Session, st=None, days: int = WINDOW_DAYS) -> dict:
    """每个 (赛道, 平台) 的"还剩几天"。纯读,不改库 —— 接口与告警共用这一份。"""
    from config.settings import get_settings

    st = st or get_settings()
    warn_days = float(getattr(st, "supply_warn_days", 5))
    crit_days = float(getattr(st, "supply_critical_days", 2))

    needs = _needs(db)
    rows = _pending(db)
    stock = _stock(rows, set(needs))
    published = _published(db, days)

    items = []
    for (dom, plat), accs in needs.items():
        n = sum(published.get(a.id, 0) for a in accs)
        daily = n / float(days)
        have = stock.get((dom, plat), 0)
        if daily <= 0:
            # 近 N 天这个格子一条没发 —— 不是"素材无穷",是"没有消耗可测"。
            # 归到 idle:不报断供(报了会指错方向:瓶颈是号/门禁,不是料),
            # 但页面照常把库存显示出来。
            left = None
            level = "idle"
        else:
            left = have / daily
            if have <= 0 or left < crit_days:
                level = "starved"
            elif left < warn_days:
                level = "tight"
            else:
                level = "ok"
        items.append({
            "domain": dom,
            "platform": plat,
            "accounts": len(accs),
            "account_ids": sorted(a.id for a in accs),
            "stock": have,
            "published": n,
            "daily": round(daily, 2),
            "days_left": None if left is None else round(left, 1),
            "level": level,
            "level_cn": LEVEL_CN[level],
        })

    items.sort(key=lambda i: (_RANK[i["level"]], i["days_left"] if
                              i["days_left"] is not None else 1e9, i["domain"]))
    # ★ 2026-11-24 修(审计 #11):没有任何账号参与供给统计时,原来是
    #   `min(..., default=_RANK["ok"])` ⇒ 看板显示"充足"。这是纯假绿 ——
    #   库里一条需求都没有(画像没填/全停用)恰恰是配置漂移,真实瓶颈在号
    #   和画像,不在料。复用已有的 `idle` 等级,并在 note 里说清是"无人参与"。
    no_demand = not items
    worst = min((_RANK[i["level"]] for i in items), default=_RANK["idle"])
    overall = [k for k, v in _RANK.items() if v == worst][0]
    return {
        "window_days": days,
        "warn_days": warn_days,
        "critical_days": crit_days,
        "overall": overall,
        "overall_cn": LEVEL_CN[overall],
        "no_demand": no_demand,
        "items": items,
        # ★ 库里还有料、但**没有任何账号要**的赛道:不算故障,但值得显示 ——
        #   "采集按关键词跑、账号赛道没跟上"是最常见的配置漂移,白采一场。
        "unused_domains": sorted({d for d, _h in rows} - {k[0] for k in needs}),
        "note": ("没有账号参与供给统计(画像未填或全停用) —— 先看账号配置,"
                 "不是料的问题;") if no_demand else ""
                + "可支撑天数 = 真能发的待用素材 ÷ 近 14 天日均发布;"
                  "近 14 天没发过的格子记为「无消耗」,不据此告警",
    }


def check(db: Session, st=None) -> dict:
    """跑一次水位巡检:该报的报、该撤的撤。返回 status(给日志/工具复用)。

    ★ 必须能**撤**。只报不撤的告警,一周后就是一片红,人会连真的也不看。
    """
    from app.services.alerting import active_alerts, raise_alert, resolve_alert

    data = status(db, st)
    live: set[str] = set()
    for it in data["items"]:
        if it["level"] not in ("tight", "starved"):
            continue
        key = f"{it['domain']}:{it['platform']}"
        live.add(key)
        when = ("已经没有可用素材" if it["days_left"] is None else
                f"只剩 {it['stock']} 条 ≈ {it['days_left']:.1f} 天")
        raise_alert(
            db, KIND, key,
            f"{it['platform']} 的「{it['domain']}」{when}"
            f"(近 {data['window_days']} 天日均 {it['daily']:.1f} 条,"
            f"{it['accounts']} 个号在用)。补料线与本告警线同源"
            f"(`supply_warn_days={data['warn_days']:.0f}`),库存见底时"
            f"补料器会同步触发 —— 若仍补不出,去「资源库索引」看可用盘链,"
            f"或补采该赛道源帖(原料池空则补料器也无力)。",
            level="critical" if it["level"] == "starved" else "warning",
            # 水位是**持续状态**,不是每次巡检都新坏一次：同级只刷时间戳,
            # 不把 count 累积到 25 让真故障被淹没（2026-11-24 §5.3）。
            stateful=True)
    for a in active_alerts(db):
        if a.kind == KIND and a.key not in live:
            resolve_alert(db, KIND, a.key)
    return data
