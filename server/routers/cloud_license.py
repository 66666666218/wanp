"""本地 API：云端卡密状态 / 激活 / 心跳 / 自助购买透传。"""
from __future__ import annotations

import requests as _requests

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from config.settings import settings
from core import cloud_license
from core.licensing import machine_code as _machine_code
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


# ---- 自助购买透传(2026-11-09): 本地后端代理 license-server 的支付接口 ----
# 为什么透传而不是前端直连: ① 桌面版前端跑在 127.0.0.1:8787, 直连云端是跨域;
# ② machine_code 由本地后端注入, 前端伪造不了绑定关系。卡密本身只在 paid 后
# 经订单号(含随机不可遍历)下发, 透传层不落任何支付密钥。
def _ls_url(path: str) -> str:
    return (settings.license_server_url or "").rstrip("/") + path


class CloudPayOrderIn(BaseModel):
    plan: str = Field(..., min_length=4, max_length=20)
    pay_type: str = Field("alipay", pattern="^(alipay|wxpay)$")
    product: str = Field("gzhzdfw", max_length=40)


@router.get("/cloud/pay/plans")
def cloud_pay_plans() -> dict:
    """套餐列表(公开: 未激活用户也要看到购买入口)。enabled=false 时前端
    回落到「联系作者」文案。"""
    try:
        r = _requests.get(_ls_url("/plans"), timeout=15)
        return r.json()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"卡密服务器不可达: {e}") from e


@router.post("/cloud/pay/order")
def cloud_pay_order(body: CloudPayOrderIn, request: Request) -> dict:
    require_admin(request)
    try:
        r = _requests.post(_ls_url("/pay/order"), json={
            "plan": body.plan, "pay_type": body.pay_type,
            "product": body.product, "machine_code": _machine_code(),
        }, timeout=20)
        if r.status_code != 200:
            try:
                detail = r.json().get("detail", r.text[:120])
            except Exception:  # noqa: BLE001
                detail = r.text[:120]
            raise HTTPException(r.status_code, str(detail))
        return r.json()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"卡密服务器不可达: {e}") from e


@router.get("/cloud/pay/order/{order_no}")
def cloud_pay_status(order_no: str) -> dict:
    """轮询订单状态(公开: 订单号含随机段不可遍历, paid 才回卡密)。"""
    try:
        r = _requests.get(_ls_url(f"/pay/order/{order_no}"), timeout=15)
        if r.status_code == 404:
            raise HTTPException(404, "订单不存在")
        return r.json()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"卡密服务器不可达: {e}") from e
