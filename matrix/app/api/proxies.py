# -*- coding: utf-8 -*-
"""出口(IP)池路由:登记 / 绑定 / 测通 / 解绑 / 删除。

## 为什么单独一个文件
出口是**同平台**矩阵规模的硬上限(`matrix.py` 的"一号一世界"):同一个平台的
N 个号要 N 条独立出口,同平台共用一条会连坐;**跨平台允许共用**同一条出口
(2026-10-25 起,绑定在号侧 `Account.proxy_id`,冲突按平台判)。
以前这个池子只能靠 `tools/login_capture.py --proxy` 顺带写进去,
控制台上既看不到池子、也没法补 IP —— 号加得比 IP 快,池子迟早裸奔。

★ 返回给页面的 URL **一律脱敏**(`redact_proxy_url`):主机+端口足够区分,
口令不出库(`views.py` 的边界对这里同样有效)。
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import session
from app.db.models import Account, Proxy
from app.infra.egress import (ProxyConflict, normalize_proxy_url, probe_proxy,
                              proxy_of, redact_proxy_url)

router = APIRouter(prefix="/api/proxies", tags=["proxies"])


class ProxyIn(BaseModel):
    url: str
    #: 顺手绑到这个号上(可选)。绑 = 进 48h 预热期
    account_id: int | None = None


class BatchIn(BaseModel):
    #: 一行一个地址(前端 textarea 直接塞进来);空行/`#` 注释行忽略
    text: str = ""


class BindIn(BaseModel):
    account_id: int


class AutoIn(BaseModel):
    """自动配 IP 的参数。`platform` 空 = 全部平台;`dry_run` = 只算不写。"""
    platform: str = ""
    dry_run: bool = False


def _row_out(p: Proxy, accs_by_proxy: dict[int, list[Account]]) -> dict:
    bounds = accs_by_proxy.get(p.id, [])
    now = datetime.now()
    per: list[dict] = []
    for a in bounds:
        left_h = 0.0
        if a.warmup_until is not None:
            left_h = max(0.0, (a.warmup_until - now).total_seconds() / 3600)
        per.append({"id": a.id, "platform": a.platform, "label": a.label,
                    "warmed_up": a.proxy_warmed_up,
                    "warmup_left_h": round(left_h, 1)})
    return {
        "id": p.id,
        "url": redact_proxy_url(p.url),
        "kind": p.kind or (p.url.split("://", 1)[0] if "://" in p.url else ""),
        "healthy": bool(p.healthy),
        "fail_count": int(p.fail_count or 0),
        # ★ 绑定关系在号侧:同一条出口可被多个平台各绑一个号(一 IP 每平台一号)
        "bound_accounts": per,
        "bound_platforms": [b["platform"] for b in per],
        "bound_count": len(per),
        "bound_account_id": per[0]["id"] if per else None,   # 单号场景兼容字段
        "bound_label": "、".join(f"{b['platform']}/{b['label']}" for b in per),
        # ★ 没绑号的出口**没有**预热状态;多号时全部过线才算完成
        #   (预热逐号看 `bound_accounts[].warmed_up`,别拿这条当单号判据)
        "warmed_up": bool(per) and all(b["warmed_up"] for b in per),
        "warmup_left_h": max((b["warmup_left_h"] for b in per), default=0.0),
    }


def _accs_by_proxy(db: Session) -> dict[int, list[Account]]:
    out: dict[int, list[Account]] = {}
    for a in db.scalars(select(Account).where(
            Account.proxy_id.is_not(None))).all():
        out.setdefault(a.proxy_id, []).append(a)
    return out


@router.get("")
def list_proxies(db: Session = Depends(session)) -> dict:
    accs_by_proxy = _accs_by_proxy(db)
    rows = list(db.scalars(select(Proxy).order_by(Proxy.id)).all())
    items = [_row_out(p, accs_by_proxy) for p in rows]
    bound = sum(1 for it in items if it["bound_count"])
    n_accs = len(list(db.scalars(select(Account.id)).all()))
    # 出口够不够按**平台**算:最多的那个平台需要多少条
    per_plat: dict[str, int] = {}
    for (plat,) in db.execute(select(Account.platform)).all():
        per_plat[plat] = per_plat.get(plat, 0) + 1
    need = max(per_plat.values(), default=0)
    return {"total": len(items), "items": items, "bound": bound,
            "free": len(items) - bound,
            "ready": sum(1 for it in items
                         if it["bound_count"] and it["warmed_up"]),
            "accounts": n_accs,
            "note": (f"同一平台的每个号要一条独立出口(跨平台可共用同一条):"
                     f"最多的平台有 {need} 个号"
                     if need > len(rows) else "")}


@router.post("")
def add_proxy(payload: ProxyIn, db: Session = Depends(session)) -> dict:
    """登记一条出口。带 `account_id` = 顺手绑定(进 48h 预热期)。"""
    from app.infra.egress import bind_proxy as _bind

    try:
        url = normalize_proxy_url(payload.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    if payload.account_id is not None:
        acc = db.get(Account, payload.account_id)
        if acc is None:
            raise HTTPException(404, f"账号 #{payload.account_id} 不存在")
        try:
            row = _bind(db, payload.account_id, url)
        except ProxyConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, "id": row.id, "url": redact_proxy_url(row.url),
                "account_id": payload.account_id,
                "warmup_until": str(acc.warmup_until or "")}

    row = db.scalars(select(Proxy).where(Proxy.url == url)).first()
    if row is not None:
        bounds = _accs_by_proxy(db).get(row.id, [])
        return {"ok": True, "id": row.id, "url": redact_proxy_url(row.url),
                "existed": True,
                "account_id": (bounds[0].id if bounds else None)}
    row = Proxy(url=url, kind=url.split("://", 1)[0])
    db.add(row)
    db.commit()
    return {"ok": True, "id": row.id, "url": redact_proxy_url(row.url),
            "existed": False, "account_id": None}


@router.post("/batch")
def add_batch(payload: BatchIn, db: Session = Depends(session)) -> dict:
    """批量登记(不绑定)。**逐行报明细** —— "10 行只进了 7 条"必须说清哪 3 条为什么没进。"""
    lines = [ln.strip() for ln in (payload.text or "").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    if not lines:
        raise HTTPException(400, "没有可登记的地址(每行一个)")
    added: list[str] = []
    existed: list[str] = []
    bad: list[dict] = []
    for ln in lines:
        try:
            url = normalize_proxy_url(ln)
        except ValueError as exc:
            bad.append({"line": ln, "why": str(exc)})
            continue
        row = db.scalars(select(Proxy).where(Proxy.url == url)).first()
        if row is not None:
            existed.append(redact_proxy_url(url))
            continue
        db.add(Proxy(url=url, kind=url.split("://", 1)[0]))
        added.append(redact_proxy_url(url))
    if added:
        db.commit()
    return {"total": len(lines), "added": added, "existed": existed,
            "bad": bad, "n_added": len(added), "n_existed": len(existed),
            "n_bad": len(bad)}


@router.post("/auto-assign")
def auto_assign(payload: AutoIn | None = None,
                db: Session = Depends(session)) -> dict:
    """★ 给「裸号」批量分配空闲出口(启用但 `proxy_id` 为空的号)。

    逐条走 `bind_proxy` —— 同平台冲突 409 / 幂等不重置预热 这些铁律
    在批量路径上不许重写一份。**测不通的出口不配**(那是让人白等 48h)。
    空闲按平台算:别的平台占着一条出口,不妨碍本平台用它。
    """
    from app.infra.egress import assign_free_proxies

    body = payload or AutoIn()
    plat = (body.platform or "").strip().lower()
    if plat and plat not in ("tieba", "zhihu", "weibo"):
        raise HTTPException(400, "平台只能是 tieba/zhihu/weibo")
    return assign_free_proxies(db, plat, bool(body.dry_run))


@router.post("/{proxy_id}/bind")
def bind(proxy_id: int, payload: BindIn, db: Session = Depends(session)) -> dict:
    """把这条件出口绑到某个号(号侧已有出口则自动改绑)。

    ★ 同平台已有别的号绑这条 → 409;跨平台共用放行。预热在号侧,
    返回的 `warmup_until` 是**这个号**的预热截止。
    """
    from app.infra.egress import bind_proxy as _bind

    row = db.get(Proxy, proxy_id)
    if row is None:
        raise HTTPException(404, "代理不存在")
    acc = db.get(Account, payload.account_id)
    if acc is None:
        raise HTTPException(404, f"账号 #{payload.account_id} 不存在")
    try:
        new_row = _bind(db, payload.account_id, row.url)
    except ProxyConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "id": new_row.id,
            "url": redact_proxy_url(new_row.url),
            "account_id": payload.account_id,
            "warmup_until": str(acc.warmup_until or "")}


@router.post("/{proxy_id}/unbind")
def unbind(proxy_id: int, db: Session = Depends(session)) -> dict:
    """把这条出口上**所有**绑定的号解开(各号的预热一并清)。

    ★ 绑定在号侧后,"解绑这条出口" = 逐个清掉绑它的号的 `proxy_id`;
    单号场景与旧语义等价,多平台共用时一次全放。
    """
    row = db.get(Proxy, proxy_id)
    if row is None:
        raise HTTPException(404, "代理不存在")
    bounds = list(db.scalars(select(Account).where(
        Account.proxy_id == proxy_id)).all())
    if not bounds:
        return {"ok": True, "account_id": None, "was_bound": False}
    for a in bounds:
        a.proxy_id = None
        a.warmup_until = None
    db.commit()
    return {"ok": True, "account_id": bounds[0].id,
            "accounts": [a.id for a in bounds],
            "was_bound": True, "freed": len(bounds)}


@router.post("/{proxy_id}/check")
def check(proxy_id: int, db: Session = Depends(session)) -> dict:
    """量一次这条出口：**IP 拿得到吗** + **绑它的平台收不收**。

    ★ 2026-11-23 补第二问：只量 IP 会假绿。三条天星出口全部拿得到 IP
      （面板 `healthy=1`），却在知乎 v4 接口统一 `40353 need_login`——
      面板全绿、账号连探活都 403，排查从"号被限"绕了一大圈才发现是 IP 段
      进了反爬名单。判据现在两问都要过：
        ① 通路 → `probe_proxy`（能拿到自己的 IP）
        ② 平台接受 → `probe_target_block`（该出口上绑着的号所属平台的公开 API）
      ②只对**真绑着号**的平台做：没绑的平台不打请求。
    """
    from app.infra.egress import probe_target_block
    from config.settings import get_settings

    row = db.get(Proxy, proxy_id)
    if row is None:
        raise HTTPException(404, "代理不存在")
    st = get_settings()
    ok, detail = probe_proxy(row.url, timeout=st.egress_probe_timeout)

    # ② 平台接受：只查这条出口上绑着的平台
    platforms = sorted({a.platform for a in db.scalars(
        select(Account).where(Account.proxy_id == proxy_id)).all()})
    plat_ok, plat_reason = True, ""
    if ok and platforms:
        plat_ok, plat_reason = probe_target_block(row.url, platforms,
                                                  timeout=st.egress_probe_timeout)

    usable = ok and plat_ok
    if usable:
        row.healthy = True
        row.fail_count = 0
    else:
        row.healthy = False
        row.fail_count = int(row.fail_count or 0) + 1
    db.add(row)
    db.commit()
    reason = detail if not ok else plat_reason
    return {"ok": usable, "id": row.id, "url": redact_proxy_url(row.url),
            "ip": detail if ok else "", "reason": reason,
            "reachable": ok, "target_ok": plat_ok,
            "platforms": platforms, "fail_count": row.fail_count}


@router.delete("/{proxy_id}")
def remove(proxy_id: int, db: Session = Depends(session)) -> dict:
    """删掉一条出口。**绑着账号时拒绝** —— 静默解绑会让那些号变裸号。"""
    row = db.get(Proxy, proxy_id)
    if row is None:
        raise HTTPException(404, "代理不存在")
    holders = list(db.scalars(select(Account).where(
        Account.proxy_id == proxy_id)).all())
    if holders:
        names = "、".join(f"#{a.id} {a.platform}/{a.label}" for a in holders)
        raise HTTPException(
            409, f"这条出口还绑着:{names} —— 先解绑再删"
                 f"(直接删会让号静默变成裸号)")
    db.delete(row)
    db.commit()
    return {"ok": True, "deleted": proxy_id}


@router.get("/{account_id}/bound")
def of_account(account_id: int, db: Session = Depends(session)) -> dict:
    """某个号当前绑的出口(没有就 `bound=false`)。

    ★ 路径写成 `/{account_id}/bound` 而不是 `/of/{account_id}`:后者第一段
    会被 `/{proxy_id}/…` 的路由正则先吃掉,类型校验失败直接 422
    (看着像"接口坏了",其实是路由顺序坑)。
    """
    row = proxy_of(db, account_id)
    if row is None:
        return {"bound": False, "account_id": account_id}
    return {"bound": True, "account_id": account_id,
            **_row_out(row, _accs_by_proxy(db))}
