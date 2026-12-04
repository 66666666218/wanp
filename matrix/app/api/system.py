# -*- coding: utf-8 -*-
"""系统 / 看板路由。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.database import session
from config.settings import FROZEN_RISK_FIELDS, get_settings

router = APIRouter(prefix="/api", tags=["system"])

#: `/api/health` 与 `/api/license` 已移到 `app/api/base.py`（2026-11-20）：
#: 续费模式下只注册 base + buy，业务路由整块不挂载 —— 这两个接口若留在这里，
#: 授权失效时控制台连"剩余天数"都读不到，等于把续费入口一起关掉了。


@router.get("/platforms")
def platforms(db: Session = Depends(session)) -> dict:
    """★ 三平台总览(2026-10-21):每个平台**现在能干什么、缺什么**。

    为什么单独一个接口而不是塞进 `/dashboard`:dashboard 是全局计数,
    而"某个平台还缺什么"是**逐平台**的问题 —— 贴吧有 221 条素材却没有
    一个号、微博连素材都是 0,这两件事在全局计数里完全看不出来,
    但在控制台上必须一眼可见(否则用户会以为平台没做)。

    ★ 2026-10-22 M3:逐平台的统计与"缺口判断"已下沉到
    `services/overview.platform_rows()` —— 这套判断 doctor 体检也要用,
    不能只有 HTTP 一条路能拿到。本函数现在只负责拼响应。
    """
    from app.services.overview import platform_rows

    return {"items": platform_rows(db)}


@router.get("/dashboard")
def dashboard(db: Session = Depends(session)) -> dict:
    """总览:账号四分类 + 矩阵分层 + 采集/转存/发布计数 + Agent 臂统计。

    ★ 2026-10-22(M3):那 10 个 count 原来写在这里 —— 结果"待转存多少条"
      这种口径只有 HTTP 这一条路能拿到,调度器想报警、doctor 想体检都得
      自己再写一份(判据漂移的经典来源)。现在全部走 `services/overview.py`,
      本函数只负责拼装响应。
    """
    from app.services.account_hub import AccountHub
    from app.services.matrix import overview, validate_isolation
    from app.services.overview import counts
    from app.services.strategist import Bandit

    hub = AccountHub(db)
    snap = hub.snapshot()
    return {
        "accounts": {k: len(v) for k, v in snap.items()},
        "states": hub.account_state_map(),
        "matrix": overview(db),
        "isolation_problems": validate_isolation(db),
        "counts": counts(db),
        "bandit": Bandit(db).stats()[:10],
    }


@router.get("/supply")
def supply_snapshot(db: Session = Depends(session)) -> dict:
    """素材供给水位:每个赛道「还剩几天」。

    ★ 为什么不塞进 `/api/dashboard` 的 counts:counts 是"现在有多少",
      这是"还能撑多久" —— 前者看数字涨跌,后者要拿库存除消耗,口径完全不同。
      混在一起会让人以为"pending 11 条还挺多",而实际只剩 7 天。

    ★ 与告警(scheduler 的 monitor 作业)共用 `supply.status()` —— 页面说
      "偏紧"而告警没响(或反之)是这类系统最招骂的不一致。
    """
    from app.services.supply import status

    return status(db)


@router.get("/settings/risk")
def risk_settings() -> dict:
    """★ 风控参数(只读)。这些字段**任何情况下都不允许 Agent 修改** —— 见 FROZEN_RISK_FIELDS。"""
    st = get_settings()
    return {"frozen": sorted(FROZEN_RISK_FIELDS),
            "values": {k: getattr(st, k) for k in sorted(FROZEN_RISK_FIELDS)}}


@router.get("/settings/agent")
def agent_settings() -> dict:
    """决策 Agent 的自主度档位(只读)。

    ★ 自主度只决定"谁按按钮",**不决定按钮的力度** ——
    任何档位下 `FROZEN_RISK_FIELDS` 里的风控参数都不可突破。
    """
    from app.services.strategist import AUTONOMY, DEFAULT_AUTONOMY, autonomy_level

    st = get_settings()
    level = autonomy_level(st.agent_autonomy)
    return {"current": level, "default": DEFAULT_AUTONOMY,
            "levels": AUTONOMY,
            "note": "L0 只出建议 / L1 选料位时但账号需人确认(默认) / "
                    "L2 全自动 / L3 激进;任何档位都仍过 Publisher 门禁"}


@router.get("/channels")
def channels(db: Session = Depends(session)) -> dict:
    """★ 开放接口通道现状(2026-11-19)。

    回答三个问题,而且必须是**同一份数据**回答(看板与 Publisher 不许有两套判据):
      1. 整机现在走哪条路(`protocol` / `open`);
      2. 每个平台有没有开放通道、能不能发/建草稿/评论;
      3. 要人重新授权时,**点哪个链接**(授权 URL 是应用级的,不是账号级)。

    ★ 为什么授权链接由后端拼:`app_key` 在 `.env` 里,前端拿不到也不该拿。
      前端只管"点一下打开它",拼错参数的回 21322 只会让人以为账号坏了。
    """
    from sqlalchemy import select

    from app.channels.base import CHANNELS, get_channel
    from app.db.models import Account, Alert
    from app.services import transport as tp
    from app.services.strategist import usable_accounts

    st = get_settings()
    open_mode = tp.is_open(st)

    # 需要人工重新授权的账号(告警 key 是 `{platform}:{id}`)
    auth_keys = {
        r.key for r in db.scalars(select(Alert).where(
            Alert.kind == "open_auth", Alert.resolved_at.is_(None))).all()
    }
    accs = db.scalars(select(Account)).all()
    # ★ 与排期**同一个判据**(`strategist.usable_accounts`)。
    #   "能发的号有几个"是这个系统最要紧的一个数:三个平台各挂一个号,
    #   任何一个被封,那个平台就归零 —— 而库里还躺着一堆 banned 号,
    #   光看"账号总数"永远看不出这件事。
    ok_ids = {a.id for a in usable_accounts(db, st)}

    items = []
    for plat in ("tieba", "zhihu", "weibo"):
        ch = None
        try:
            ch = get_channel(plat)
        except KeyError:
            ch = None          # 没有开放通道 ≠ 出错,这是协议路平台的常态
        mine = [a for a in accs if a.platform == plat]
        usable = [a for a in mine if a.id in ok_ids]
        items.append({
            "platform": plat,
            "registered": plat in CHANNELS,
            "can_publish": bool(getattr(ch, "can_publish", False)),
            "can_draft": bool(getattr(ch, "can_draft", False)),
            "can_comment": bool(getattr(ch, "can_comment", False)),
            #: 能接活的号数 / 是否单点 / 一个都不行时说清楚卡在哪
            "usable": len(usable),
            "single_point": len(usable) <= 1,
            "blocked": "" if usable else _why_no_usable(db, mine, ok_ids, st),
            # 授权链接:只有"有 app_key"才有;没有就明说缺什么,别给个死链
            "auth_url": (_weibo_auth_url(st) if plat == "weibo" else ""),
            "accounts": [{
                "id": a.id,
                "name": a.nickname or a.label,
                "state": a.state,
                "enabled": bool(a.enabled),
                "usable": a.id in ok_ids,
                "publish_right": a.publish_right or tp.AUTO,
                "right_effective": tp.publish_right_of(a, ch if open_mode else None),
                "needs_auth": f"{plat}:{a.id}" in auth_keys,
            } for a in mine],
        })
    return {"transport": tp.transport_of(st), "transport_cn": tp.right_of_transport(st),
            "single_point_platforms": [i["platform"] for i in items if i["single_point"]],
            "dead_platforms": [i["platform"] for i in items if not i["usable"]],
            "items": items}


def _why_no_usable(db, mine: list, ok_ids: set, st) -> str:
    """一个平台一个能发的号都没有时,说清**卡在哪**。

    ★ 这几行字比"0 个可用"有用得多:看到 0 时人的第一反应是"系统坏了",
      而真实原因往往只是"这个号昨天被封了"或"新号还在静默期"。
      归因顺序按**越难自愈的排前面**:封号 → 停用 → 新号静默期 → 养号度 → 权限档。
    """
    if not mine:
        return "没有账号:这个平台现在完全发不出去"
    live = [a for a in mine if a.enabled]
    if not live:
        return "全部被停用(开关关着,不是被封)"
    if all(a.state == "banned" for a in live):
        return "全部被平台封禁(只能申诉或换号)"
    # 状态/养号度都过了、只剩新号闸拦着 —— 直接把它的话搬过来,别让人猜
    from app.services.publisher import new_account_gate

    rdy = [a for a in live if a.can_post and a.warm_level >= st.warm_post_gate]
    if rdy:
        gates = [new_account_gate(db, a, st) for a in rdy]
        if all(not ok for ok, _ in gates):
            return gates[0][1]
    if all(a.warm_level < st.warm_post_gate for a in live):
        return f"养号度不足(门槛 {st.warm_post_gate},继续养)"
    return "状态或发布权限档不允许发帖(看账号卡片)"


def _weibo_auth_url(st) -> str:
    """微博授权链接。`app_key` 没配就返回空串(前端据此提示"缺配置")。"""
    key = (getattr(st, "weibo_open_app_key", "") or "").strip()
    if not key:
        return ""
    from app.channels.weibo_open import build_auth_url

    return build_auth_url(key, getattr(st, "weibo_open_redirect_uri", ""))
