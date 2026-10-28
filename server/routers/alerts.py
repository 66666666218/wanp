"""告警中心 API。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from core import alerts, team
from server.schemas import AlertMuteIn

router = APIRouter(tags=["alerts"])


def _actor(request: Request) -> str:
    u = getattr(request.state, "user", None)
    return getattr(u, "username", "") or "local"


@router.get("/alerts")
def list_alerts(status: str = Query("active"),
                level: str = Query("", pattern="^(info|warn|err)?$"),
                limit: int = Query(200, ge=1, le=1000),
                include_muted: bool = Query(False)) -> dict:
    """打开页面即同步一次，再返回列表；失败项不会阻塞列表。"""
    sync_result = alerts.sync()
    data = alerts.list_alerts(status=status, level=level, limit=limit,
                              include_muted=include_muted)
    return {**data, "sync": sync_result}


@router.post("/alerts/sync")
def sync_alerts() -> dict:
    return {"ok": True, **alerts.sync(), "summary": alerts.summary()}


@router.post("/alerts/{alert_id}/ack")
def ack_alert(alert_id: int, request: Request) -> dict:
    if not alerts.ack(alert_id, _actor(request)):
        raise HTTPException(404, detail="告警不存在或已处理")
    team.audit(_actor(request), "alert.ack", target=str(alert_id))
    return {"ok": True, "summary": alerts.summary()}


@router.post("/alerts/{alert_id}/resolve")
def resolve_alert(alert_id: int, request: Request) -> dict:
    if not alerts.resolve(alert_id, _actor(request)):
        raise HTTPException(404, detail="告警不存在或已处理")
    team.audit(_actor(request), "alert.resolve", target=str(alert_id))
    return {"ok": True, "summary": alerts.summary()}


@router.post("/alerts/{alert_id}/mute")
def mute_alert(alert_id: int, body: AlertMuteIn, request: Request) -> dict:
    if not alerts.mute(alert_id, body.hours):
        raise HTTPException(404, detail="告警不存在")
    team.audit(_actor(request), "alert.mute", target=str(alert_id),
               detail=f"{body.hours}h")
    return {"ok": True, "summary": alerts.summary()}
