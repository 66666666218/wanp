"""本地 API：云端卡密状态 / 激活 / 心跳。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from config.settings import settings
from core import cloud_license
from server.authz import require_admin

router = APIRouter(tags=["cloud-license"])


class CloudActivateIn(BaseModel):
    card_key: str = Field(..., min_length=8, max_length=80)


def _view(refresh: bool = True) -> dict:
    try:
        st = cloud_license.status(refresh=refresh)
        return {
            "ok": True,
            "status": st.as_dict(),
            "server": settings.license_server_url,
            "product": settings.license_product,
        }
    except cloud_license.CloudLicenseError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/cloud/license")
def cloud_license_status() -> dict:
    return _view(refresh=True)


@router.post("/cloud/license/activate")
def cloud_license_activate(body: CloudActivateIn, request: Request) -> dict:
    require_admin(request)
    try:
        st = cloud_license.activate(body.card_key)
    except cloud_license.CloudLicenseError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "status": st.as_dict(),
            "server": settings.license_server_url, "product": settings.license_product}


@router.post("/cloud/license/heartbeat")
def cloud_license_heartbeat(request: Request) -> dict:
    require_admin(request)
    try:
        st = cloud_license.heartbeat()
    except cloud_license.CloudLicenseError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "status": st.as_dict()}


@router.delete("/cloud/license")
def cloud_license_deactivate(request: Request) -> dict:
    require_admin(request)
    cloud_license.deactivate()
    return {"ok": True}
