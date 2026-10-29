"""账号标签：规范化、批量加/去标签、启停。"""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from config.settings import settings
from core import db
from publishers import mp_session, mp_store
from publishers.mp_session import MPAccount


@pytest.fixture()
def tags_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setattr(mp_session, "_KEY", Fernet.generate_key())
    with db.session() as c:
        c.execute("INSERT INTO mp_accounts (name,bizuin,nickname,enabled) VALUES ('A','1','A',1)")
        c.execute("INSERT INTO mp_accounts (name,bizuin,nickname,enabled) VALUES ('B','2','B',1)")
    return tmp_path


def _ids() -> list[int]:
    return [a.id for a in mp_store.list_all()]


def test_normalize():
    assert mp_store.normalize_tags(" 项目A, 项目B，项目A、矩阵1 ") == "项目A,项目B,矩阵1"
    assert mp_store.normalize_tags("") == ""
    assert len(mp_store.normalize_tags(",".join(f"t{i}" for i in range(20))).split(",")) == 12


def test_set_tags(tags_db):
    aid = _ids()[0]
    assert mp_store.set_tags(aid, "项目A,矩阵1") == "项目A,矩阵1"
    assert mp_store.get(aid).tags == "项目A,矩阵1"
    # 清空
    assert mp_store.set_tags(aid, "") == ""


def test_bulk_add_remove_tags(tags_db):
    ids = _ids()
    assert mp_store.bulk_update(ids, add_tags="项目A") == 2
    assert all("项目A" in (a.tags or "") for a in mp_store.list_all())
    mp_store.bulk_update(ids[:1], add_tags="重点")
    assert "重点" in mp_store.get(ids[0]).tags
    assert "重点" not in mp_store.get(ids[1]).tags
    mp_store.bulk_update(ids, remove_tags="项目A")
    assert all("项目A" not in (a.tags or "") for a in mp_store.list_all())


def test_bulk_enable_disable(tags_db):
    ids = _ids()
    mp_store.bulk_update(ids, enabled=False)
    assert all(not a.enabled for a in mp_store.list_all())
    mp_store.bulk_update(ids, enabled=True)
    assert all(a.enabled for a in mp_store.list_all())


def test_bulk_empty_ids(tags_db):
    assert mp_store.bulk_update([]) == 0


def test_token_is_encrypted_at_rest(tags_db):
    aid = _ids()[0]
    acct = mp_store.get(aid)
    acct.token = "SECRET-TOKEN"
    mp_store.save(acct)
    assert mp_store.get(aid).token == "SECRET-TOKEN"
    with db.session() as c:
        raw = c.execute("SELECT token FROM mp_accounts WHERE id=?", (aid,)).fetchone()[0]
    assert raw.startswith("enc:")
    assert "SECRET-TOKEN" not in raw
