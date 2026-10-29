"""DB 初始化缓存：user_version 标记，避免每次连接跑整份 schema。"""
from __future__ import annotations

import pytest

from config.settings import settings
from core import db


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "data" / "g.db"
    monkeypatch.setattr(settings, "db_path", str(path))
    return path


def test_schema_version_is_set(db_path):
    c = db.connect()
    try:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == db.SCHEMA_VERSION
    finally:
        c.close()


def test_second_connect_skips_schema(db_path, monkeypatch):
    db.connect().close()

    # 如果第二次连接还执行 SCHEMA，这个非法 SQL 会直接炸
    monkeypatch.setattr(db, "SCHEMA", "CREATE TABLE broken(")
    c = db.connect()
    try:
        assert c.execute("SELECT COUNT(*) FROM mp_accounts").fetchone()[0] == 0
    finally:
        c.close()


def test_old_database_gets_migrated(db_path):
    c = db.connect()
    c.execute("PRAGMA user_version=0")
    c.commit()
    c.close()

    c = db.connect()
    try:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == db.SCHEMA_VERSION
        cols = {r[1] for r in c.execute("PRAGMA table_info(mp_accounts)")}
        assert "tags" in cols
    finally:
        c.close()
