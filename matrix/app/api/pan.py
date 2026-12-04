# -*- coding: utf-8 -*-
"""网盘账号池路由:加号 / 停用 / 测容量 / 删除。

## 为什么单独一个文件
百度 SVIP 过期后整账号写能力被锁(`errno=-32`,连 0 字节目录都拒)——
旧实现只有 `.env` 里一份 cookie,于是**整条转存链停摆**(750 条盘链全
`quota_hold`、可用 0),而"再挂一个号就能接着搬"这件事以前只能改 .env 重启。
这个池子就是那件事的入口:`pan_accounts.candidates()` 会按剩余空间挑号。

★ cookie 是**凭据**(与账号 cookie 同级):列表只回**键名**
(`BDUSS=***; STOKEN=***`),明文永不出接口。测容量走平台接口,不转发 cookie。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import session
from app.db.models import PanAccount
from app.services import pan_accounts
from app.services.pan_space import human_bytes
from config.settings import get_settings

router = APIRouter(prefix="/api/pan", tags=["pan"])


class PanAccountIn(BaseModel):
    kind: str = ""
    cookie: str = ""
    label: str = ""


class BatchIn(BaseModel):
    #: 一行一个:`盘型,备注,cookie`(盘型可省 → 按 cookie 内容自动识别;备注可省)
    text: str = ""


class PatchIn(BaseModel):
    enabled: bool | None = None
    label: str | None = None


def _row_out(row: PanAccount) -> dict:
    """一行的人话形状。**不含 cookie 值**,连前缀都不给(前缀也是凭据的一部分)。"""
    ck = pan_accounts.read_cookie(row)
    total = int(row.quota_total or 0)
    used = int(row.quota_used or 0)
    left = int(row.quota_left or 0)
    return {
        "id": row.id,
        "kind": row.kind,
        "label": row.label or f"#{row.id}",
        "masked": pan_accounts.redact_cookie(ck) if ck else "(解不开)",
        "n_keys": len(pan_accounts.cookie_names(ck)) if ck else 0,
        "enabled": bool(row.enabled),
        "blocked": bool(row.blocked),
        "blocked_reason": row.blocked_reason or "",
        # ★ 三个数都给 + 一个"人话"串:页面要么画占用率、要么直接显示"剩 6.04 TiB"
        "quota_total": total,
        "quota_used": used,
        "quota_left": left,
        "quota_left_h": human_bytes(left) if total else "",
        "quota_total_h": human_bytes(total) if total else "",
        "used_pct": round(used / total * 100) if total else None,
        "checked_at": row.checked_at.isoformat(timespec="seconds")
        if row.checked_at else None,
        "done_count": int(row.done_count or 0),
        "fail_count": int(row.fail_count or 0),
        "created_at": row.created_at.isoformat(timespec="seconds")
        if row.created_at else None,
    }


@router.get("/accounts")
def list_accounts(kind: str = "", db: Session = Depends(session)) -> dict:
    """池子列表 + 总览。**按盘型分组给统计**,因为"百度有几个号"才是关键信息。"""
    q = select(PanAccount).order_by(PanAccount.kind, PanAccount.id)
    if kind:
        q = q.where(PanAccount.kind == kind)
    rows = list(db.scalars(q).all())
    st = get_settings()
    summ = pan_accounts.summary(db, st)
    items = [_row_out(r) for r in rows]
    # 待转存条数:池子页面要能回答"加了号之后有多少条能搬"
    # ★ 口径在 services/pan_accounts.waiting(),不在这里写 count(架构审查 P0①)
    pending = pan_accounts.waiting_by_kind(db)
    live = sum(v["ready"] for v in summ.values())
    note = ""
    if not items and not live:
        note = ("池子里还没有网盘账号。加一个百度号(cookie 里必须有 BDUSS)"
                "就能解锁转存;一个号盘满了再挂下一个。")
    elif not items and live:
        note = "当前用的是 .env 里的 cookie(不在池里)—— 加进池子才看得到剩余空间、才能多号轮换。"
    return {"total": len(items), "items": items, "summary": summ,
            "pending": pending, "live": live, "note": note}


@router.post("/accounts")
def add_account(payload: PanAccountIn, db: Session = Depends(session)) -> dict:
    """加一个号。盘型可以留空 —— 按 cookie 内容自动识别(BDUSS→百度)。"""
    kind = (payload.kind or "").strip().lower()
    if not kind:
        kind = pan_accounts.detect_kind(payload.cookie)
        if not kind:
            raise HTTPException(
                400, "认不出这是哪家的凭据 —— 百度 cookie 要含 BDUSS,夸克要含 "
                     "__puus/__pus,迅雷是一段扫码生成的 JSON(refresh_token);"
                     "也可以显式指定盘型")
    try:
        row, existed = pan_accounts.add(db, kind, payload.cookie,
                                        label=payload.label)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    out = _row_out(row)
    out.update({"ok": True, "existed": existed})
    if existed:
        out["note"] = (f"这份 cookie 早就在池里(账号 #{row.id}),没有重复写入 —— "
                       f"同一个号存两份会让配额被查两遍,界面上像两个号。")
    return out


@router.post("/accounts/batch")
def add_batch(payload: BatchIn, db: Session = Depends(session)) -> dict:
    """批量加号。**逐行报因** —— "粘了 5 行只进了 2 条"必须说清另外 3 条为什么。"""
    lines = [ln.strip() for ln in (payload.text or "").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    if not lines:
        raise HTTPException(400, "没有可加的行(每行一个:盘型,备注,cookie)")
    added: list[dict] = []
    existed: list[str] = []
    bad: list[dict] = []
    for ln in lines:
        parts = [p.strip() for p in ln.split(",", 2)]
        kind = ""
        if parts and parts[0].lower() in pan_accounts.KINDS:
            kind = parts.pop(0).lower()
        if len(parts) >= 2:
            label, cookie = parts[0], parts[1]
        else:
            label, cookie = "", (parts[0] if parts else "")
        kind = kind or pan_accounts.detect_kind(cookie)
        if not kind:
            bad.append({"line": ln[:40] + ("…" if len(ln) > 40 else ""),
                        "why": "认不出盘型(百度要含 BDUSS,夸克要含 __puus,"
                               "迅雷是扫码 JSON)"})
            continue
        try:
            row, dup = pan_accounts.add(db, kind, cookie, label=label)
        except ValueError as exc:
            bad.append({"line": ln[:40], "why": str(exc)})
            continue
        if dup:
            existed.append(f"#{row.id} {row.kind}/{row.label or ''}".strip())
        else:
            added.append({"id": row.id, "kind": row.kind,
                          "label": row.label or f"#{row.id}"})
    return {"total": len(lines), "added": added, "existed": existed, "bad": bad,
            "n_added": len(added), "n_existed": len(existed), "n_bad": len(bad)}


@router.patch("/accounts/{account_id}")
def patch_account(account_id: int, payload: PatchIn,
                  db: Session = Depends(session)) -> dict:
    """启用/停用、改备注。**不提供改 cookie** —— 换 cookie 请重新添加
    (旧的那条自己删),否则"同一个号两条记录"没人能分清哪条是活的。"""
    row = db.get(PanAccount, account_id)
    if row is None:
        raise HTTPException(404, f"网盘账号 #{account_id} 不存在")
    if payload.enabled is not None:
        row.enabled = bool(payload.enabled)
    if payload.label is not None:
        row.label = (payload.label or "").strip()[:64]
    db.add(row)
    db.commit()
    out = _row_out(row)
    out.update({"ok": True,
                "note": "" if row.enabled else
                        "已停用:不再参与挑号,配额快照与历史保留(不硬删)"})
    return out


@router.post("/accounts/{account_id}/check")
def check_account(account_id: int, db: Session = Depends(session)) -> dict:
    """测这一个号:**百度查配额,夸克验登录态**(夸克没有配额接口)。"""
    row = db.get(PanAccount, account_id)
    if row is None:
        raise HTTPException(404, f"网盘账号 #{account_id} 不存在")
    res = pan_accounts.probe(db, row)
    left = int(res.get("left") or 0)
    total = int(res.get("total") or 0)
    return {**res, "id": row.id, "kind": row.kind,
            "label": row.label or f"#{row.id}",
            "left_h": human_bytes(left) if total else "",
            "total_h": human_bytes(total) if total else "",
            "used_pct": round(int(res.get("used") or 0) / total * 100)
            if total else None}


@router.delete("/accounts/{account_id}")
def remove_account(account_id: int, db: Session = Depends(session)) -> dict:
    """删一个号。

    ★ **不拦人,但必须说清后果**:删掉某盘型最后一个号之后,那个盘型的待转存
      链会整轮跳过(不是失败,配额门返回 `quota_hold`)。静默删掉最后一个号、
      界面上只显示"已删除",是最难查的那种"转存不动了"。
    """
    row = db.get(PanAccount, account_id)
    if row is None:
        raise HTTPException(404, f"网盘账号 #{account_id} 不存在")
    kind = row.kind
    label = row.label or f"#{row.id}"
    # ★ 删行前先清这个号的配额缓存:不清的话,同一份 cookie 重新添加回来时
    #   会读到旧的"被锁/剩 X"快照 —— 用户明明续了费、加了新号,面板还显示满,
    #   而 `quota_for` 的 TTL 是 10 分钟,人会以为"加了也没用"。
    ck = pan_accounts.read_cookie(row)
    if ck:
        pan_accounts.forget(ck)
    db.delete(row)
    db.commit()
    st = get_settings()
    left = pan_accounts.pool(db, kind, st)
    waiting = pan_accounts.waiting(db, kind)
    warn = ""
    if not left and waiting:
        warn = (f"这是最后一个 {kind} 账号 —— 库里 {waiting} 条 {kind} 链"
                f"现在会整轮跳过(quota_hold,不是失败);要么再加一个号,"
                f"要么把 cookie 写进 .env")
    return {"ok": True, "deleted": account_id, "kind": kind, "label": label,
            "remaining": len(left), "waiting": waiting, "warning": warn}


# ---------------------------------------------------------------------------
# 资源供给(2026-11-23):能不能转、链还能不能打开
# ---------------------------------------------------------------------------
@router.get("/supply")
def supply(db: Session = Depends(session)) -> dict:
    """供给健康度:可用账号 / 已发链存活 / 队列积压 / 失败 Top。

    ★ 这是"现在还能不能发资源帖"的**唯一判据来源** —— 面板、巡检、发帖闸
      都读这一份,不各写一套。实测背景:抽样 83%~100% 的已发链已死
      (`41031 分享者被封`),而库里看着一切正常。
    """
    from app.services import pan_supply

    return pan_supply.summary(db)


class SupplyRefreshIn(BaseModel):
    #: 探多少条(串行,每条间隔 `pan_probe_interval`,默认 1.2s)
    limit: int = 12


@router.post("/supply/refresh")
def supply_refresh(payload: SupplyRefreshIn | None = None,
                   db: Session = Depends(session)) -> dict:
    """抽一批已发链探活,写回存活标记。**不动状态机**,只写存活三字段。

    探不到(网络/限流)记"未知",不当死 —— 一次抖动不该把整库判废。
    """
    from app.services import pan_supply

    lim = max(1, min(60, (payload.limit if payload else 12)))
    res = pan_supply.refresh(db, limit=lim)
    res["summary"] = pan_supply.summary(db)
    return res
