"""定时发表 API —— 建任务 / 列表 / 取消 / 立即执行 / 调度器状态。

★ 这是全项目**唯一会真的把内容发出去**的 HTTP 入口。三层约束都在：
  1）总开关 `WX_ALLOW_FREEPUBLISH=1`（否则所有写接口直接 409）；
  2）群发第二把钥匙 `PUBLISH_ALLOW_MASS=1` + 每条 `confirm_mass=true`；
  3）安装版在 `server/main.py::_license_block` 里 /api/publish 走卡密校验。
"""
from __future__ import annotations

import time
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, Request

from config.settings import settings
from core import db, team
from server import publish_scheduler
from server.schemas import PublishScheduleIn

router = APIRouter(tags=["publish"])


def _now() -> float:
    return time.time()


def _actor(request: Request) -> str:
    u = getattr(request.state, "user", None)
    return getattr(u, "username", "") or "local"


def _as_dict(r) -> dict:
    """sqlite Row → dict，并把布尔化字段转好（前端直接展示）。"""
    d = dict(r)
    d["confirm_mass"] = bool(d.get("confirm_mass"))
    d["clicked"] = float(d.get("clicked_at") or 0) > 0
    return d


def _require_enabled() -> None:
    if not getattr(settings, "wx_allow_freepublish", False):
        raise HTTPException(
            409,
            detail="自动发表未开启（WX_ALLOW_FREEPUBLISH=0）。"
                   "确认要让本机自动发表后，把 .env 里的 WX_ALLOW_FREEPUBLISH 设为 1 并重启。",
        )


def _parse_at(text: str) -> float:
    """`YYYY-MM-DD HH:MM` → 时间戳。空 = 1 分钟后。格式错直接 422。"""
    text = (text or "").strip()
    if not text:
        return _now() + 60
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    raise HTTPException(422, detail=f"时间格式不对: {text!r}（要 YYYY-MM-DD HH:MM）")


@router.get("/publish/status")
def publish_status() -> dict:
    """调度器状态 + 双开关 + 累计已群发数（★ 不是本月剩余额度）。"""
    return publish_scheduler.scheduler.status()


@router.get("/publish/schedules")
def list_schedules(status: str = Query("", description="pending/running/sent/... 逗号分隔"),
                   account_id: int | None = Query(None),
                   limit: int = Query(100, ge=1, le=500),
                   offset: int = Query(0, ge=0)) -> dict:
    rows = db.list_schedules(status=status, account_id=account_id,
                             limit=limit, offset=offset)
    return {"items": [_as_dict(r) for r in rows], "count": len(rows)}


@router.post("/publish/schedules")
def create_schedule(body: PublishScheduleIn, request: Request) -> dict:
    _require_enabled()
    if body.mode == "mass":
        if not getattr(settings, "publish_allow_mass", False):
            raise HTTPException(
                409,
                detail="群发未开启（PUBLISH_ALLOW_MASS=0）。群发会推给全部粉丝并"
                       "消耗订阅号每月 4 次额度；确认要开后设 PUBLISH_ALLOW_MASS=1。",
            )
        if not body.confirm_mass:
            raise HTTPException(400, detail="群发必须显式确认（confirm_mass=true）")

    # 草稿核对放建任务时做一次：避免建一条永远发不出去的任务
    from publishers import mp_draft, mp_store

    acct = (mp_store.get(body.account_id) if body.account_id
            else mp_store.default())
    if acct is None:
        raise HTTPException(404, detail="没有可用的 mp 账号（先 mplogin 扫码）")
    item = mp_draft.get_draft_item(acct, body.appmsgid)
    if not item:
        raise HTTPException(404, detail=f"草稿 {body.appmsgid} 不在草稿箱里")
    title = str(item.get("title") or "")

    task_id, article_id, html_path = int(body.task_id or 0), 0, ""
    if task_id:
        t = db.task_by_id(task_id)
        if t is None:
            raise HTTPException(404, detail=f"成稿记录 {task_id} 不存在")
        article_id = int(t["article_id"] or 0)
        html_path = str(t["html_path"] or "")
        title = title or str(t["new_title"] or t["src_title"] or "")

    due_at = _parse_at(body.at)
    sid = db.create_schedule(
        account_id=int(acct.id or 0), appmsgid=body.appmsgid.strip(), due_at=due_at,
        task_id=task_id, article_id=article_id, html_path=html_path, title=title,
        mode=body.mode, confirm_mass=body.confirm_mass, created_by=_actor(request),
    )
    if not sid:
        raise HTTPException(409, detail="这个草稿已经有一条在途的定时任务了")
    team.audit(_actor(request), "publish.schedule.create", target=str(sid),
               detail=f"appmsgid={body.appmsgid} mode={body.mode} at={body.at}")
    return {"ok": True, "id": sid, "due_at": due_at, "title": title,
            "account_id": int(acct.id or 0), "mode": body.mode}


@router.post("/publish/schedules/{sid}/cancel")
def cancel_schedule(sid: int, request: Request) -> dict:
    if not db.cancel_schedule(sid):
        raise HTTPException(404, detail="任务不存在或已经在执行/已终结")
    team.audit(_actor(request), "publish.schedule.cancel", target=str(sid))
    return {"ok": True}


@router.post("/publish/schedules/{sid}/now")
def run_now(sid: int, request: Request) -> dict:
    """立即执行一条任务（同步返回结果，供人工确认用）。

    ★ 仍然走完整闸门：开关、群发第二把钥匙、卡密、标题核对、外链审计。
      点过提交后的 unknown 一律返回 unknown，不自动重发。
    """
    _require_enabled()
    row = db.get_schedule(sid)
    if row is None:
        raise HTTPException(404, detail="任务不存在")
    if row["status"] in ("sent", "running"):
        raise HTTPException(409, detail=f"任务当前是 {row['status']}，不能重复执行")
    from server.publish_scheduler import _run_one

    res = _run_one(row)
    team.audit(_actor(request), "publish.schedule.run_now", target=str(sid),
               detail=res.get("verdict", ""))
    return {"ok": bool(res.get("ok")), **res}
