"""备份/恢复：SQLite 快照、清单、路径校验、恢复回滚。"""
from __future__ import annotations

import zipfile

import pytest

from config.settings import settings
from core import backup, db


@pytest.fixture()
def backup_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setattr(backup, "HOME", tmp_path)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".env").write_text("SECRET=do-not-backup\n", encoding="utf-8")
    return tmp_path


def _add_account(name: str) -> None:
    with db.session() as c:
        c.execute("INSERT INTO accounts(name, created_at) VALUES (?, 0)", (name,))


def _account_count() -> int:
    with db.session() as c:
        return int(c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])


def test_create_backup_contains_manifest_and_no_env(backup_env):
    _add_account("A")
    it = backup.create("manual")
    assert it["name"].endswith(".zip")
    assert it["counts"]["accounts"] == 1

    p = backup.backup_dir() / it["name"]
    with zipfile.ZipFile(p) as zf:
        names = zf.namelist()
    assert "manifest.json" in names
    assert "data/gzhzdfw.db" in names
    assert not any(".env" in n for n in names)


def test_restore_rolls_back_data(backup_env):
    _add_account("A")
    it = backup.create("manual")
    _add_account("B")
    _add_account("C")
    assert _account_count() == 3

    res = backup.restore(it["name"])
    assert res["ok"]
    assert res["restored"] == ["gzhzdfw.db"]
    assert _account_count() == 1
    # 恢复前自动备份一定存在
    assert any(b["name"] == res["safety_backup"] for b in backup.list_backups())


def test_list_and_delete(backup_env):
    _add_account("A")
    it = backup.create("manual")
    assert any(x["name"] == it["name"] for x in backup.list_backups())
    backup.delete(it["name"])
    assert not any(x["name"] == it["name"] for x in backup.list_backups())


@pytest.mark.parametrize("bad", ["../evil.zip", "..\\evil.zip", "evil.txt", ""])
def test_path_validation(backup_env, bad):
    with pytest.raises(backup.BackupError):
        backup.delete(bad)


def test_restore_rejects_unknown_zip_member(backup_env, tmp_path):
    _add_account("A")
    backup.backup_dir().mkdir(parents=True, exist_ok=True)
    bad = backup.backup_dir() / "gzhzdfw-backup-bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("data/gzhzdfw.db", b"")
        zf.writestr("data/evil.txt", b"x")
    with pytest.raises(backup.BackupError):
        backup.restore(bad.name)


def test_backup_without_db_raises(backup_env):
    (backup_env / "data" / "gzhzdfw.db").unlink(missing_ok=True)
    with pytest.raises(backup.BackupError):
        backup.create()
