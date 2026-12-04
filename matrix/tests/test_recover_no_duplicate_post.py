# -*- coding: utf-8 -*-
"""架构审查 P1 回归：崩溃恢复绝不造成双帖（2026-11-24）。

全内存库 + monkeypatch，**不碰账号、不发请求、不连生产库**。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.db import database as dbmod  # noqa: E402
from app.db.models import Account, Base, Material, PublishTask, PublishedPost  # noqa: E402
from app.services import scheduler as sch  # noqa: E402


@pytest.fixture()
def factory(monkeypatch):
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    f = sessionmaker(bind=eng, expire_on_commit=False, future=True)
    monkeypatch.setattr(dbmod, "get_session_factory", lambda: f)
    # 恢复函数用的是 scheduler 模块顶层导入的符号
    monkeypatch.setattr(sch, "get_session_factory", lambda: f)
    with f() as s:
        s.add(Account(id=1, platform="weibo", nickname="t"))
        s.add(Material(id=1, body="x" * 200, state="used"))
        s.commit()
    return f


def _task(f, status="running", reason="") -> PublishTask:
    with f() as db:
        t = PublishTask(id=len(db.query(PublishTask).all()) + 1,
                        material_id=1, account_id=1,
                        scheduled_at=datetime.now(), status=status,
                        fail_reason=reason)
        db.add(t)
        db.commit()
        return t


def test_already_published_goes_done_not_republished(factory):
    """已落 PublishedPost：其实发成功了，恢复标 done，不重发。"""
    t = _task(factory, reason=f"{sch._ATTEMPT_PREFIX}abc⟧")
    with factory() as db:
        db.add(PublishedPost(task_id=t.id, account_id=1, platform="weibo"))
        db.commit()
    sch._recover_stale_running()
    with factory() as db:
        got = db.get(PublishTask, t.id)
        assert got.status == "done"
        assert got.fail_reason == ""
        assert db.query(PublishedPost).filter_by(task_id=t.id).count() == 1


def test_intent_without_record_is_cancelled_not_republished(factory):
    """有意图标记但没落库：远端结果未知，标记 cancelled 等人工，绝不重发。"""
    t = _task(factory, reason=f"{sch._ATTEMPT_PREFIX}def⟧")
    sch._recover_stale_running()
    with factory() as db:
        got = db.get(PublishTask, t.id)
        assert got.status == "cancelled"
        assert "人工" in got.fail_reason
        assert db.query(PublishedPost).count() == 0


def test_no_intent_goes_pending(factory):
    """running 但无意图标记：还没进 _pub，安全回 pending。"""
    t = _task(factory, reason="")
    sch._recover_stale_running()
    with factory() as db:
        got = db.get(PublishTask, t.id)
        assert got.status == "pending"
        assert "恢复" in got.fail_reason


def test_three_states_mixed(factory):
    """三种状态并存时各归各位，不串台。"""
    a = _task(factory, reason=f"{sch._ATTEMPT_PREFIX}a1⟧")
    b = _task(factory, reason=f"{sch._ATTEMPT_PREFIX}b2⟧")
    c = _task(factory, reason="")
    with factory() as db:
        db.add(PublishedPost(task_id=a.id, account_id=1, platform="weibo"))
        db.commit()
    n = sch._recover_stale_running()
    assert n == 3
    with factory() as db:
        assert db.get(PublishTask, a.id).status == "done"
        assert db.get(PublishTask, b.id).status == "cancelled"
        assert db.get(PublishTask, c.id).status == "pending"
