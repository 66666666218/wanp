"""数据库备份 / 恢复。

- 备份用 SQLite 在线备份 API，不直接 copy 正在写入的 db/WAL；
- 包内只有 data/*.db + manifest.json，**不包含 .env / cookie 加密密钥**；
- 恢复前自动做一份 pre-restore 备份，误操作可回退；
- 备份目录：%GZH_HOME%/backups。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from config.settings import HOME, settings

DB_FILES = ("gzhzdfw.db", "memory.db")
MANIFEST = "manifest.json"
KEEP_BACKUPS = 20


class BackupError(ValueError):
    pass


def backup_dir() -> Path:
    return HOME / "backups"


def _db_paths() -> dict[str, Path]:
    base = Path(settings.db_path).parent
    return {
        "gzhzdfw.db": Path(settings.db_path),
        "memory.db": base / "memory.db",
    }


def _online_copy(src: Path, dst: Path) -> None:
    """SQLite 在线备份：源库有写入也能得到一致快照。

    ★ sqlite3 的 `with conn` 只提交事务、不关闭连接；Windows 上不显式 close
      会导致临时目录删不掉（PermissionError）。
    """
    s = sqlite3.connect(str(src), timeout=30)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def _counts(db_file: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    c = sqlite3.connect(str(db_file))
    try:
        for table in ("accounts", "mp_accounts", "rewrite_tasks", "mp_proxies",
                      "team_users", "audit_log"):
            try:
                out[table] = int(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            except sqlite3.Error:
                out[table] = 0
    finally:
        c.close()
    return out


def create(reason: str = "manual") -> dict[str, Any]:
    backup_dir().mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"gzhzdfw-backup-{stamp}-{reason}.zip"
    target = backup_dir() / name
    if target.exists():
        target = backup_dir() / f"gzhzdfw-backup-{stamp}-{reason}-{int(time.time() * 1000) % 1000}.zip"
    db_files = _db_paths()
    if not db_files["gzhzdfw.db"].exists():
        raise BackupError("主数据库还不存在，先启动一次程序")

    with tempfile.TemporaryDirectory(prefix="gzhzdfw-backup-") as tmp:
        tmpdir = Path(tmp)
        staged: list[str] = []
        for fname, src in db_files.items():
            if not src.exists():
                continue
            _online_copy(src, tmpdir / fname)
            staged.append(fname)

        manifest = {
            "app": "gzhzdfw",
            "version": "2.0.0",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "reason": reason,
            "files": staged,
            "counts": _counts(tmpdir / "gzhzdfw.db"),
        }
        (tmpdir / MANIFEST).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for f in [MANIFEST, *staged]:
                zf.write(tmpdir / f, arcname=f"data/{f}" if f != MANIFEST else MANIFEST)

    prune()
    return item(name)


def item(name: str) -> dict[str, Any]:
    p = _safe_path(name)
    manifest: dict[str, Any] = {}
    try:
        with zipfile.ZipFile(p) as zf:
            if MANIFEST in zf.namelist():
                manifest = json.loads(zf.read(MANIFEST).decode("utf-8"))
    except (OSError, zipfile.BadZipFile, ValueError):
        pass
    st = p.stat()
    return {
        "name": p.name,
        "size": st.st_size,
        "created_at": st.st_mtime,
        "reason": manifest.get("reason", ""),
        "counts": manifest.get("counts", {}),
        "files": manifest.get("files", []),
        "download_url": f"/api/backups/{p.name}/download",
    }


def list_backups() -> list[dict[str, Any]]:
    d = backup_dir()
    if not d.exists():
        return []
    items = [item(p.name) for p in d.glob("gzhzdfw-backup-*.zip") if p.is_file()]
    return sorted(items, key=lambda x: x["created_at"], reverse=True)


def _safe_path(name: str) -> Path:
    if not name or name != Path(name).name or not name.endswith(".zip"):
        raise BackupError("备份文件名不合法")
    p = backup_dir() / name
    if not p.exists():
        raise BackupError("备份不存在")
    return p


def delete(name: str) -> bool:
    p = _safe_path(name)
    p.unlink()
    return True


def restore(name: str) -> dict[str, Any]:
    """把备份写回当前库。恢复前先自动备份当前状态。"""
    p = _safe_path(name)
    safety = create("pre-restore")

    with tempfile.TemporaryDirectory(prefix="gzhzdfw-restore-") as tmp:
        tmpdir = Path(tmp)
        with zipfile.ZipFile(p) as zf:
            for member in zf.namelist():
                parts = Path(member).parts
                if member.startswith("/") or ".." in parts or "\\" in member:
                    raise BackupError(f"备份包内含非法路径: {member}")
                if member == MANIFEST:
                    continue
                if len(parts) != 2 or parts[0] != "data" or parts[1] not in DB_FILES:
                    raise BackupError(f"备份包内有未知文件: {member}")
            zf.extractall(tmpdir)

        restored: list[str] = []
        for fname in DB_FILES:
            src = tmpdir / "data" / fname
            if not src.exists():
                continue
            dst = _db_paths()[fname]
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                _online_copy(src, dst)
            else:
                shutil.copy2(src, dst)
            restored.append(fname)

    if not restored:
        raise BackupError("备份包里没有数据库文件")
    return {
        "ok": True,
        "restored": restored,
        "safety_backup": safety["name"],
        "counts": item(name)["counts"],
        "note": "当前连接不需要重启；刷新页面即可看到恢复后的数据。",
    }


def download_path(name: str) -> Path:
    return _safe_path(name)


def prune(keep: int = KEEP_BACKUPS) -> int:
    files = sorted(
        (p for p in backup_dir().glob("gzhzdfw-backup-*.zip") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for p in files[keep:]:
        # 永不自动删 pre-restore / manual：只清理例行自动备份
        if "-auto" not in p.name and "-pre-restore" not in p.name:
            continue
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    return removed
