# -*- coding: utf-8 -*-
"""告警去噪回归（§5.3）：持续状态不刷屏，事件型语义不变。内存库 + monkeypatch。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db.models import Alert, Base  # noqa: E402
from app.services import alerting, scheduler, supply  # noqa: E402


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


def _alert(db: Session, kind: str, key: str) -> Alert:
    return db.scalars(select(Alert).where(
        Alert.kind == kind, Alert.key == key)).first()


def test_stateful_same_level_does_not_count_again(db: Session):
    for _ in range(25):
        alerting.raise_alert(db, "supply_low", "考研:微博", "只剩 3 条",
                             level="warning", stateful=True)
    row = _alert(db, "supply_low", "考研:微博")
    assert row is not None and row.count == 1, "持续状态每轮巡检不是新故障"


def test_stateful_still_escalates(db: Session):
    hits = []
    alerting._webhook = lambda *a: hits.append(a)
    alerting.raise_alert(db, "supply_low", "考研:微博", "偏紧",
                         level="warning", stateful=True)
    alerting.raise_alert(db, "supply_low", "考研:微博", "断供在即",
                         level="critical", stateful=True)
    row = _alert(db, "supply_low", "考研:微博")
    assert row.level == "critical"
    assert row.count == 2, "升级本身要留一次记录"
    assert len(hits) == 2, "升级必须重发通知"


def test_event_alert_default_keeps_counting(db: Session):
    for _ in range(3):
        alerting.raise_alert(db, "publish_fail", "7", "发帖失败")
    assert _alert(db, "publish_fail", "7").count == 3


def test_supply_check_passes_stateful(db: Session, monkeypatch):
    seen = {}

    def _fake(db_, kind, key, msg, level="warning", st=None, stateful=False):
        seen["stateful"] = stateful
        return alerting.Alert(kind=kind, key=key, message=msg, level=level,
                              count=1)

    monkeypatch.setattr("app.services.alerting.raise_alert", _fake)
    monkeypatch.setattr(supply, "status", lambda db_, st=None: {
        "items": [{"domain": "考研资料", "platform": "微博", "level": "tight",
                   "days_left": 3.0, "stock": 3, "daily": 1.0, "accounts": 2}],
        "window_days": 14,
        # supply.check() 的告警文案会引用真实 threshold(2026-11-27 改成
        # 与补料线同源),mock 必须带上,否则 KeyError 被误读成产品 bug。
        "warn_days": 5})
    supply.check(db)
    assert seen.get("stateful") is True


def test_collect_resting_clears_old_red_but_does_not_warn(monkeypatch):
    cleared, warned = [], []
    monkeypatch.setattr(scheduler, "_job_ok", lambda key: cleared.append(key))
    monkeypatch.setattr(scheduler, "_job_warn",
                        lambda key, msg: warned.append(key))
    scheduler._report_resting("zhihu", "，最早 11-24 22:20 解退")
    assert cleared == ["collect:zhihu"]
    assert warned == []
