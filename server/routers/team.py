"""团队版 API：登录 / 成员管理 / 审计。

本机自用（没有团队账号）时完全免登录，所有管理接口也放行；
一旦创建了第一个团队成员，所有 /api/* 都需要 Bearer 会话令牌。
"""
from __future__ import annotations

import hmac
import time

from fastapi import APIRouter, HTTPException, Query, Request

from config.settings import settings
from core import licensing, team
from server.authz import require_admin as _require_admin
from server.schemas import TeamBootstrapIn, TeamLoginIn, TeamUserIn, TeamUserPatchIn

router = APIRouter(tags=["team"])

_FAILS: dict[tuple[str, str], list[float]] = {}
_FAIL_WINDOW = 600
_FAIL_LIMIT = 5
#: 同一 IP 的总失败上限（防止换用户名轮询爆破）
_IP_FAILS: dict[str, list[float]] = {}
_IP_FAIL_LIMIT = 30
_LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _user(request: Request) -> team.User | None:
    return getattr(request.state, "user", None)


def _actor(request: Request) -> str:
    u = _user(request)
    return u.username if u else "local"


def _check_fail_limit(ip: str, username: str) -> None:
    now = time.time()
    key = (ip, (username or "").lower())
    hits = [t for t in _FAILS.get(key, []) if now - t < _FAIL_WINDOW]
    _FAILS[key] = hits
    if len(hits) >= _FAIL_LIMIT:
        raise HTTPException(429, "登录失败次数过多，请 10 分钟后再试")


def _note_fail(ip: str, username: str) -> None:
    _FAILS.setdefault((ip, (username or "").lower()), []).append(time.time())


def _check_ip_fail_limit(ip: str) -> None:
    now = time.time()
    hits = [t for t in _IP_FAILS.get(ip, []) if now - t < _FAIL_WINDOW]
    _IP_FAILS[ip] = hits
    if len(hits) >= _IP_FAIL_LIMIT:
        raise HTTPException(429, "该 IP 登录失败次数过多，请 10 分钟后再试")


def _note_ip_fail(ip: str) -> None:
    hits = _IP_FAILS.setdefault(ip, [])
    hits.append(time.time())
    if len(hits) > _IP_FAIL_LIMIT * 3:
        del hits[:-_IP_FAIL_LIMIT]


# ---------------------------------------------------------------- 登录态
@router.get("/auth/status")
def auth_status(request: Request) -> dict:
    has_users = team.count_users() > 0
    token = _bearer(request)
    # /auth/status 在鉴权中间件里是放行的，这里要自己解析一次会话令牌
    u = _user(request) or (team.user_by_token(token) if token else None)
    token_ok = bool(settings.api_token) and bool(token) and hmac.compare_digest(
        token, settings.api_token)
    return {
        "has_users": has_users,
        "login_required": (bool(settings.api_token) or has_users) and not token_ok and u is None,
        "api_token_required": bool(settings.api_token),
        "token_ok": token_ok,
        "user": u.as_dict() if u else None,
        "local": u is None and not token_ok,
        "license": licensing.summary_line(),
    }


@router.post("/auth/login")
def login(body: TeamLoginIn, request: Request) -> dict:
    ip = _ip(request)
    _check_ip_fail_limit(ip)
    _check_fail_limit(ip, body.username)
    try:
        token, user = team.login(
            body.username.strip(),
            body.password,
            ip=ip,
            ua=request.headers.get("user-agent", ""),
        )
    except team.TeamError as exc:
        _note_fail(ip, body.username)
        _note_ip_fail(ip)
        raise HTTPException(401, str(exc)) from exc
    _FAILS.pop((ip, body.username.strip().lower()), None)
    return {"ok": True, "token": token, "user": user.as_dict()}


@router.post("/auth/logout")
def logout(request: Request) -> dict:
    token = _bearer(request)
    team.logout(token)
    return {"ok": True}


@router.get("/auth/me")
def me(request: Request) -> dict:
    u = _user(request)
    return {"user": u.as_dict() if u else None, "local": u is None,
            "license": licensing.summary_line()}


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


# ---------------------------------------------------------------- 团队管理
@router.post("/team/bootstrap")
def bootstrap(body: TeamBootstrapIn, request: Request) -> dict:
    """第一个管理员：本机回环，或公网部署时提供 BOOTSTRAP_TOKEN。"""
    public = (settings.api_host or "").strip().lower() not in _LOOPBACK
    if settings.bootstrap_token or public:
        # ★ 反代后面 request.client.host 也可能是 127.0.0.1，不能再只信回环。
        if not settings.bootstrap_token or not hmac.compare_digest(
                body.token or "", settings.bootstrap_token):
            raise HTTPException(403, "公网部署必须提供正确的 BOOTSTRAP_TOKEN")
    elif _ip(request) not in _LOOPBACK:
        raise HTTPException(403, "首个管理员只能在运行软件的这台电脑上创建")
    if team.count_users() > 0:
        raise HTTPException(400, "团队已经初始化过了，请让管理员添加你")
    try:
        user = team.create_user(
            body.username, body.password, role="admin",
            display_name=body.display_name, actor="bootstrap",
        )
    except team.TeamError as exc:
        raise HTTPException(400, str(exc)) from exc
    token, _ = team.login(body.username, body.password, ip=_ip(request))
    return {"ok": True, "token": token, "user": user.as_dict()}


@router.get("/team/users")
def list_users(request: Request) -> dict:
    _require_admin(request)
    return {"items": [u.as_dict() for u in team.list_users()],
            "roles": [{"role": r, "name": team.ROLE_NAMES[r]} for r in team.ROLES]}


@router.post("/team/users")
def add_user(body: TeamUserIn, request: Request) -> dict:
    _require_admin(request)
    try:
        u = team.create_user(
            body.username, body.password, role=body.role,
            display_name=body.display_name, note=body.note, actor=_actor(request),
        )
    except (team.TeamError, licensing.LicenseError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "user": u.as_dict()}


@router.patch("/team/users/{user_id}")
def patch_user(user_id: int, body: TeamUserPatchIn, request: Request) -> dict:
    _require_admin(request)
    try:
        u = team.update_user(
            user_id, role=body.role, enabled=body.enabled,
            display_name=body.display_name, password=body.password,
            note=body.note, actor=_actor(request),
        )
    except team.TeamError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "user": u.as_dict()}


@router.delete("/team/users/{user_id}")
def remove_user(user_id: int, request: Request) -> dict:
    _require_admin(request)
    me = _user(request)
    if me and me.id == user_id:
        raise HTTPException(400, "不能删除当前登录的自己")
    try:
        ok = team.delete_user(user_id, actor=_actor(request))
    except team.TeamError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": ok}


@router.get("/team/audit")
def audit_log(request: Request, limit: int = Query(100, ge=1, le=1000),
              action: str = "") -> dict:
    _require_admin(request)
    return {"items": team.list_audit(limit=limit, action=action)}
