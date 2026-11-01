"""团队版：密码哈希、会话、角色与审计。"""
from __future__ import annotations

import pytest

from config.settings import settings
from core import db, team


@pytest.fixture()
def team_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setenv("LICENSE_ENFORCE", "0")
    return tmp_path


def test_create_and_verify_password(team_db):
    u = team.create_user("alice", "password123", role="admin")
    assert u.id > 0
    assert u.role == "admin"
    with db.session() as c:
        stored = c.execute("SELECT password_hash FROM team_users WHERE id=?", (u.id,)).fetchone()[0]
    assert "password123" not in stored
    assert stored.startswith("scrypt$")


def test_legacy_pbkdf2_still_verifies_and_rehashes(team_db):
    """老库 pbkdf2 记录必须能登录，并在登录后升级到 scrypt。"""
    import hashlib
    import secrets

    u = team.create_user("legacy", "password123", role="operator")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", b"password123", salt, team.PBKDF2_ROUNDS)
    legacy = f"pbkdf2_sha256${team.PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"
    with db.session() as c:
        c.execute("UPDATE team_users SET password_hash=? WHERE id=?", (legacy, u.id))
        c.commit()

    assert team.verify_password("password123", legacy)
    token, _ = team.login("legacy", "password123")
    assert token
    with db.session() as c:
        stored = c.execute("SELECT password_hash FROM team_users WHERE id=?",
                           (u.id,)).fetchone()[0]
    assert stored.startswith("scrypt$")


def test_duplicate_username_case_insensitive(team_db):
    team.create_user("Alice", "password123", role="admin")
    with pytest.raises(team.TeamError):
        team.create_user("alice", "password456", role="operator")


def test_login_and_logout(team_db):
    team.create_user("bob", "password123", role="operator")
    token, user = team.login("bob", "password123")
    assert user.username == "bob"
    assert token
    me = team.user_by_token(token)
    assert me is not None and me.id == user.id
    team.logout(token)
    assert team.user_by_token(token) is None


def test_wrong_password(team_db):
    team.create_user("carol", "password123", role="viewer")
    with pytest.raises(team.TeamError):
        team.login("carol", "bad-password")


def test_last_admin_protected(team_db):
    admin = team.create_user("root", "password123", role="admin")
    with pytest.raises(team.TeamError):
        team.update_user(admin.id, role="viewer")
    with pytest.raises(team.TeamError):
        team.update_user(admin.id, enabled=False)
    with pytest.raises(team.TeamError):
        team.delete_user(admin.id)


def test_disable_user_revokes_session(team_db):
    team.create_user("root", "password123", role="admin")
    u = team.create_user("dave", "password123", role="operator")
    token, _ = team.login("dave", "password123")
    assert team.user_by_token(token)
    team.update_user(u.id, enabled=False, actor="root")
    assert team.user_by_token(token) is None


def test_audit_log(team_db):
    team.create_user("root", "password123", role="admin", actor="root")
    team.audit("root", "test.action", target="x", detail="d")
    rows = team.list_audit(limit=10)
    assert any(r["action"] == "test.action" for r in rows)


def test_role_validation(team_db):
    with pytest.raises(team.TeamError):
        team.create_user("eve", "password123", role="superuser")
    with pytest.raises(team.TeamError):
        team.create_user("eve", "short", role="viewer")
