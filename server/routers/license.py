"""离线授权 API：查看状态 / 激活 / 注销。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from core import licensing, team
from server.authz import require_admin
from server.schemas import LicenseActivateIn

router = APIRouter(tags=["license"])


@router.get("/license")
def license_status() -> dict:
    st = licensing.status()
    return {
        **st.as_dict(),
        "summary": licensing.summary_line(),
        "edition_options": licensing.EDITION_NAMES,
        "note": (
            "授权只限制账号/团队席位上限；默认不强制。"
            "设置 LICENSE_ENFORCE=1 后超额会被拒绝。"
        ),
    }


@router.post("/license/activate")
def activate(body: LicenseActivateIn, request: Request) -> dict:
    require_admin(request)
    try:
        st = licensing.activate(body.key)
    except licensing.LicenseError as exc:
        raise HTTPException(400, str(exc)) from exc
    team.audit(_actor(request), "license.activate",
               target=st.edition, detail=st.issued_to, ip=_ip(request))
    return {"ok": True, **st.as_dict(), "summary": licensing.summary_line()}


@router.delete("/license")
def deactivate(request: Request) -> dict:
    require_admin(request)
    licensing.deactivate()
    team.audit(_actor(request), "license.deactivate", ip=_ip(request))
    st = licensing.status()
    return {"ok": True, **st.as_dict(), "summary": licensing.summary_line()}


def _actor(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return getattr(user, "username", "") or "local"


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""
