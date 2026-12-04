# -*- coding: utf-8 -*-
"""业务库 ping 独立告警回归（内存库 + monkeypatch，不连生产库/账号）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db.models import Alert, Base  # noqa: E402
from app.infra import redu_db  # noqa: E402
from app.services import alerting, redu_bridge  # noqa: E402
from config.settings import get_settings  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _no_webhook(monkeypatch):
    monkeypatch.setattr(alerting, "_webhook", lambda *a, **k: None)
    monkeypatch.setattr(alerting, "_webhook_resolve", lambda *a, **k: None)


def _row(db: Session) -> Alert | None:
    return db.scalars(select(Alert).where(
        Alert.kind == "redu_unreachable", Alert.key == "ping")).first()


def test_ping_failure_raises_independent_alert(db: Session, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "redu_enabled", True)
    monkeypatch.setattr(redu_db, "ping", lambda st=None: (False, "Docker 没起"))

    ok, detail = redu_bridge.report_ping(db, st=st)
    assert ok is False
    assert "Docker" in detail["detail"]
    row = _row(db)
    assert row is not None and row.resolved_at is None
    assert "Docker" in row.message


def test_ping_success_clears_alert(db: Session, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "redu_enabled", True)
    monkeypatch.setattr(redu_db, "ping", lambda st=None: (False, "隧道断了"))
    assert redu_bridge.report_ping(db, st=st)[0] is False
    assert _row(db) is not None

    monkeypatch.setattr(redu_db, "ping", lambda st=None: (True, "MySQL 已连通"))
    ok, _ = redu_bridge.report_ping(db, st=st)
    assert ok is True
    row = _row(db)
    assert row is not None and row.resolved_at is not None, "故障恢复必须摘告警"


def test_disabled_is_config_not_fault(db: Session, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "redu_enabled", False)

    def _must_not_ping(st=None):
        pytest.fail("未启用时不该发 ping")

    monkeypatch.setattr(redu_db, "ping", _must_not_ping)
    ok, detail = redu_bridge.report_ping(db, st=st)
    assert ok is True and detail["skipped"] is True
    assert _row(db) is None
