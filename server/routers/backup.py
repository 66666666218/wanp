"""备份 / 恢复 API。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from core import backup, team
from server.authz import require_admin
from server.schemas import BackupCreateIn, BackupRestoreIn

router = APIRouter(tags=["backup"])


def _actor(request: Request) -> str:
    u = getattr(request.state, "user", None)
    return getattr(u, "username", "") or "local"


@router.get("/backups")
def list_backups() -> dict:
    return {"items": backup.list_backups(), "dir": str(backup.backup_dir()),
            "keep": backup.KEEP_BACKUPS}


@router.post("/backups")
def create_backup(body: BackupCreateIn, request: Request) -> dict:
    try:
        it = backup.create(body.reason or "manual")
    except backup.BackupError as exc:
        raise HTTPException(400, str(exc)) from exc
    team.audit(_actor(request), "backup.create", target=it["name"])
    return {"ok": True, "item": it}


@router.post("/backups/{name}/restore")
def restore_backup(name: str, body: BackupRestoreIn, request: Request) -> dict:
    require_admin(request)
    if not body.confirm:
        raise HTTPException(400, "恢复会覆盖当前数据，请传 confirm=true")
    try:
        res = backup.restore(name)
    except backup.BackupError as exc:
        raise HTTPException(400, str(exc)) from exc
    team.audit(_actor(request), "backup.restore", target=name,
               detail=res["safety_backup"])
    return res


@router.delete("/backups/{name}")
def delete_backup(name: str, request: Request) -> dict:
    require_admin(request)
    try:
        backup.delete(name)
    except backup.BackupError as exc:
        raise HTTPException(404, str(exc)) from exc
    team.audit(_actor(request), "backup.delete", target=name)
    return {"ok": True}


@router.get("/backups/{name}/download")
def download_backup(name: str, request: Request) -> FileResponse:
    require_admin(request)
    try:
        p = backup.download_path(name)
    except backup.BackupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return FileResponse(p, filename=p.name, media_type="application/zip")
