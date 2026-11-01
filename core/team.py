"""团队版：本地账号、会话令牌、角色与审计。

安全约定：
- 密码 PBKDF2-HMAC-SHA256（随机盐 16B，260k 轮），只存哈希；
- 会话令牌只把 SHA-256 落库，明文只在登录响应里出现一次；
- 角色：admin（全部）/ operator（业务写）/ viewer（只读）；
- 首个 admin 只能从本机回环创建，避免公网被人抢先注册。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any

from core import db

ROLES = ("admin", "operator", "viewer")
ROLE_NAMES = {"admin": "管理员", "operator": "运营", "viewer": "只读"}
PBKDF2_ROUNDS = 260_000
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SESSION_DAYS = 30


class TeamError(ValueError):
    pass


@dataclass
class User:
    id: int
    username: str
    display_name: str = ""
    role: str = "operator"
    enabled: bool = True
    created_at: float = 0.0
    last_login: float = 0.0
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "role_name": ROLE_NAMES.get(self.role, self.role),
            "enabled": self.enabled,
            "created_at": self.created_at,
            "last_login": self.last_login,
            "note": self.note,
        }


def _row_user(row) -> User:
    return User(
        id=int(row["id"]),
        username=row["username"],
        display_name=row["display_name"] or "",
        role=row["role"] or "operator",
        enabled=bool(row["enabled"]),
        created_at=float(row["created_at"] or 0),
        last_login=float(row["last_login"] or 0),
        note=row["note"] or "",
    )


def hash_password(password: str, salt: bytes | None = None) -> str:
    """scrypt 哈希（内存硬，优于 PBKDF2）；老库的 pbkdf2 记录仍可校验。"""
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                            n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32,
                            maxmem=64 * 1024 * 1024)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        algo = parts[0]
    except (ValueError, AttributeError):
        return False
    if algo == "scrypt" and len(parts) == 6:
        try:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = bytes.fromhex(parts[4])
            expected = bytes.fromhex(parts[5])
            digest = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                                    n=n, r=r, p=p, dklen=len(expected),
                                    maxmem=64 * 1024 * 1024)
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(digest, expected)
    # 兼容旧数据：pbkdf2_sha256$rounds$salt$hash
    try:
        if algo != "pbkdf2_sha256":
            return False
        rounds = int(parts[1])
        salt = bytes.fromhex(parts[2])
        digest_hex = parts[3]
    except (ValueError, AttributeError, IndexError):
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return hmac.compare_digest(digest.hex(), digest_hex)


def needs_rehash(stored: str) -> bool:
    return not (stored or "").startswith("scrypt$")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def count_users() -> int:
    with db.session() as c:
        return int(c.execute("SELECT COUNT(*) FROM team_users").fetchone()[0])


def list_users() -> list[User]:
    with db.session() as c:
        rows = c.execute("SELECT * FROM team_users ORDER BY id").fetchall()
    return [_row_user(r) for r in rows]


def get_user(user_id: int) -> User | None:
    with db.session() as c:
        row = c.execute("SELECT * FROM team_users WHERE id=?", (user_id,)).fetchone()
    return _row_user(row) if row else None


def get_by_username(username: str) -> User | None:
    with db.session() as c:
        row = c.execute(
            "SELECT * FROM team_users WHERE username=? COLLATE NOCASE", (username,)
        ).fetchone()
    return _row_user(row) if row else None


def _validate(username: str, password: str, role: str) -> None:
    username = (username or "").strip()
    if len(username) < 2 or len(username) > 32:
        raise TeamError("用户名长度需在 2-32 个字符")
    if not all(ch.isalnum() or ch in "._-@" for ch in username):
        raise TeamError("用户名只能包含字母、数字和 . _ - @")
    if len(password or "") < 8:
        raise TeamError("密码至少 8 位")
    if role not in ROLES:
        raise TeamError(f"角色必须是 {', '.join(ROLES)}")


def create_user(
    username: str,
    password: str,
    role: str = "operator",
    display_name: str = "",
    note: str = "",
    actor: str = "system",
    enforce_slot: bool = True,
) -> User:
    username = (username or "").strip()
    _validate(username, password, role)
    if get_by_username(username):
        raise TeamError("用户名已存在")
    if enforce_slot:
        from core import licensing

        licensing.check_user_slot(count_users())
    now = time.time()
    with db.session() as c:
        cur = c.execute(
            """INSERT INTO team_users
               (username, display_name, role, password_hash, enabled, created_at, note)
               VALUES (?,?,?,?,1,?,?)""",
            (username, display_name or username, role, hash_password(password), now, note),
        )
        uid = int(cur.lastrowid)
    audit(actor, "team.create", target=username, detail=f"role={role}")
    return User(id=uid, username=username, display_name=display_name or username,
                role=role, created_at=now, note=note)


def update_user(
    user_id: int,
    *,
    role: str | None = None,
    enabled: bool | None = None,
    display_name: str | None = None,
    password: str | None = None,
    note: str | None = None,
    actor: str = "system",
) -> User:
    u = get_user(user_id)
    if not u:
        raise TeamError("用户不存在")
    fields: list[str] = []
    args: list[Any] = []
    if role is not None:
        if role not in ROLES:
            raise TeamError(f"角色必须是 {', '.join(ROLES)}")
        if u.role == "admin" and role != "admin" and _admin_count() <= 1:
            raise TeamError("不能降级最后一个管理员")
        fields.append("role=?")
        args.append(role)
    if enabled is not None:
        if u.role == "admin" and not enabled and _admin_count() <= 1:
            raise TeamError("不能停用最后一个管理员")
        fields.append("enabled=?")
        args.append(1 if enabled else 0)
    if display_name is not None:
        fields.append("display_name=?")
        args.append(display_name.strip() or u.username)
    if note is not None:
        fields.append("note=?")
        args.append(note)
    if password is not None:
        if len(password) < 8:
            raise TeamError("密码至少 8 位")
        fields.append("password_hash=?")
        args.append(hash_password(password))
    if not fields:
        return u
    args.append(user_id)
    with db.session() as c:
        c.execute(f"UPDATE team_users SET {', '.join(fields)} WHERE id=?", args)
        if password is not None:
            c.execute("DELETE FROM team_sessions WHERE user_id=?", (user_id,))
    audit(actor, "team.update", target=u.username,
          detail=",".join(f.split("=")[0] for f in fields))
    return get_user(user_id) or u


def delete_user(user_id: int, actor: str = "system") -> bool:
    u = get_user(user_id)
    if not u:
        return False
    if u.role == "admin" and _admin_count() <= 1:
        raise TeamError("不能删除最后一个管理员")
    with db.session() as c:
        c.execute("DELETE FROM team_sessions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM team_users WHERE id=?", (user_id,))
    audit(actor, "team.delete", target=u.username)
    return True


def _admin_count() -> int:
    with db.session() as c:
        return int(c.execute(
            "SELECT COUNT(*) FROM team_users WHERE role='admin' AND enabled=1"
        ).fetchone()[0])


def _password_hash(user_id: int) -> str:
    with db.session() as c:
        row = c.execute("SELECT password_hash FROM team_users WHERE id=?", (user_id,)).fetchone()
    return row[0] if row else ""


def login(username: str, password: str, ip: str = "", ua: str = "") -> tuple[str, User]:
    u = get_by_username(username)
    stored = _password_hash(u.id) if u else ""
    if not u or not u.enabled or not verify_password(password, stored):
        audit(username or "-", "auth.login_failed", target=username, ip=ip)
        raise TeamError("用户名或密码错误")
    # 老 pbkdf2 记录登录成功后自动升级到 scrypt（用户无感）
    if needs_rehash(stored):
        try:
            with db.session() as c:
                c.execute("UPDATE team_users SET password_hash=? WHERE id=?",
                          (hash_password(password), u.id))
                c.commit()
        except Exception:  # noqa: BLE001 - 升级失败不阻塞登录
            pass
    token = secrets.token_urlsafe(32)
    now = time.time()
    with db.session() as c:
        c.execute(
            """INSERT INTO team_sessions
               (user_id, token_hash, created_at, expires_at, last_seen, ip, ua)
               VALUES (?,?,?,?,?,?,?)""",
            (u.id, _token_hash(token), now, now + SESSION_DAYS * 86400, now, ip, ua[:200]),
        )
        c.execute("UPDATE team_users SET last_login=? WHERE id=?", (now, u.id))
    audit(u.username, "auth.login", ip=ip)
    u.last_login = now
    return token, u


def user_by_token(token: str, touch: bool = True) -> User | None:
    if not token:
        return None
    now = time.time()
    with db.session() as c:
        row = c.execute(
            """SELECT u.*, s.id AS sid FROM team_sessions s
               JOIN team_users u ON u.id = s.user_id
               WHERE s.token_hash=? AND s.expires_at>? AND u.enabled=1""",
            (_token_hash(token), now),
        ).fetchone()
        if not row:
            return None
        if touch:
            c.execute("UPDATE team_sessions SET last_seen=? WHERE id=?", (now, row["sid"]))
    return _row_user(row)


def logout(token: str) -> None:
    if not token:
        return
    with db.session() as c:
        c.execute("DELETE FROM team_sessions WHERE token_hash=?", (_token_hash(token),))


def purge_expired_sessions() -> int:
    with db.session() as c:
        cur = c.execute("DELETE FROM team_sessions WHERE expires_at<=?", (time.time(),))
        return int(cur.rowcount or 0)


def audit(actor: str, action: str, target: str = "", detail: str = "", ip: str = "") -> None:
    try:
        with db.session() as c:
            c.execute(
                """INSERT INTO audit_log (actor, action, target, detail, ip, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (actor or "", action, target or "", detail or "", ip or "", time.time()),
            )
    except Exception:  # noqa: BLE001 - 审计不能影响主流程
        pass


def list_audit(limit: int = 100, action: str = "") -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 1000))
    sql = "SELECT * FROM audit_log"
    args: list[Any] = []
    if action:
        sql += " WHERE action LIKE ?"
        args.append(f"{action}%")
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with db.session() as c:
        rows = c.execute(sql, args).fetchall()
    return [dict(r) for r in rows]
