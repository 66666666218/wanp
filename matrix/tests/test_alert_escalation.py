# -*- coding: utf-8 -*-
"""告警升级 warning→critical 不许丢（审计 #2 回归）。

## 现场
`raise_alert` 对同 `(kind,key)` 只累加 count、不更新 level、不重发 webhook。
`supply.py` 用同一 key 按饥饿程度传不同 level —— 从 tight 恶化到 starved
时 critical 被静默吞掉，运营永远收不到"断供在即"的升级通知。

本测试全部内存库 + monkeypatch webhook，**不碰账号、不发真实通知**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Alert, Base  # noqa: E402
from app.services import alerting  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def _no_webhook(monkeypatch, calls: list) -> None:
    monkeypatch.setattr(alerting, "_webhook",
                        lambda st, kind, key, msg, level: calls.append(level))


def test_escalation_upgrades_level_and_refires(db: Session, monkeypatch) -> None:
    sent: list[str] = []
    _no_webhook(monkeypatch, sent)

    first = alerting.raise_alert(db, "supply_low", "考研资料", "库存紧张",
                                 level="warning")
    assert first.level == "warning" and first.count == 1
    assert sent == ["warning"]

    second = alerting.raise_alert(db, "supply_low", "考研资料", "断供在即",
                                  level="critical")
    assert second.id == first.id, "同一 (kind,key) 不该新开一条"
    assert second.level == "critical", "升级必须落库"
    assert second.count == 2, "累加语义保留"
    assert sent == ["warning", "critical"], "升级必须重发通知"


def test_same_or_lower_level_only_counts(db: Session, monkeypatch) -> None:
    sent: list[str] = []
    _no_webhook(monkeypatch, sent)

    alerting.raise_alert(db, "supply_low", "影视", "断供在即", level="critical")
    alerting.raise_alert(db, "supply_low", "影视", "又紧了一点", level="warning")
    row = db.query(Alert).one()
    assert row.level == "critical", "低级别不许把高级别降回去"
    assert row.count == 2
    assert sent == ["critical"], "同级/更轻不刷屏"

    alerting.raise_alert(db, "supply_low", "影视", "还是断供", level="critical")
    assert sent == ["critical"], "同级重复不重发"
    assert db.query(Alert).one().count == 3
