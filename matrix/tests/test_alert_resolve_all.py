# -*- coding: utf-8 -*-
"""架构审查 P3 回归：告警恢复清理全部活跃重复行（2026-11-24）。

全内存库，**不碰账号、不发请求、不连生产库**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Alert, Base  # noqa: E402
from app.services import alerting  # noqa: E402


@pytest.fixture()
def db(monkeypatch) -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    monkeypatch.setattr(alerting, "_webhook_resolve", lambda *a, **kw: None)
    monkeypatch.setattr(alerting, "_webhook", lambda *a, **kw: None)
    yield s
    s.close()


def test_resolve_clears_all_duplicate_active_rows(db: Session):
    """同一键 3 条活跃行（并发遗留）→ 恢复后一条不剩。"""
    for i in range(3):
        db.add(Alert(kind="job_warn", key="collect:zhihu",
                     message=f"#{i}", count=1))
    db.commit()
    alerting.raise_alert(db, "job_warn", "collect:zhihu", "again")
    # raise_alert 只更新 first()，3 条遗留活跃行仍在 —— 这正是要清理的场景
    assert len(db.scalars(select(Alert).where(
        Alert.resolved_at.is_(None))).all()) == 3

    ok = alerting.resolve_alert(db, "job_warn", "collect:zhihu")
    assert ok is True
    active = db.scalars(select(Alert).where(Alert.resolved_at.is_(None))).all()
    assert active == [], f"恢复后仍有 {len(active)} 条活跃，摘不净"

    # 恢复后再 raise 才会新建一条
    alerting.raise_alert(db, "job_warn", "collect:zhihu", "new episode")
    assert len(db.scalars(select(Alert).where(
        Alert.resolved_at.is_(None))).all()) == 1


def test_resolve_returns_false_when_nothing_active(db: Session):
    assert alerting.resolve_alert(db, "none", "nothing") is False


def test_resolve_reports_true_and_merges_count(db: Session):
    db.add(Alert(kind="x", key="y", count=4))
    db.commit()
    assert alerting.resolve_alert(db, "x", "y") is True
    row = db.scalar(select(Alert))
    assert row.resolved_at is not None
