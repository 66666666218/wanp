"""接口级权限：admin 才能做破坏性操作。

本机自用（没有团队用户）或使用 API_TOKEN 时 request.state.user 为空，
视为管理员；只有明确以 viewer/operator 会话登录时才受限。
"""
from __future__ import annotations

from fastapi import HTTPException, Request

from core import team


def current_user(request: Request) -> team.User | None:
    return getattr(request.state, "user", None)


def is_admin(request: Request) -> bool:
    u = current_user(request)
    return u is None or u.role == "admin"


def require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(403, "只有管理员可以执行这个操作")
