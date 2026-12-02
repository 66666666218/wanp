# -*- coding: utf-8 -*-
"""中低挂账 #9/#10/#11 回归（2026-11-24）。

全内存库 + monkeypatch，**不碰账号、不发请求、不连生产库**。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import AccountEvent, Base  # noqa: E402
from app.infra import circuit  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


# ---------------------------------------------------------------- #9 熔断器重放
def test_circuit_restores_level_after_restart(db: Session) -> None:
    """重启后从事件重建 level —— 否则逐级加重全清零。"""
    now = datetime.now()
    db.add(AccountEvent(account_id=7, kind="circuit",
                        note="level=2 熔断 120min", ts=now - timedelta(minutes=5)))
    db.add(AccountEvent(account_id=7, kind="circuit",
                        note="level=3 熔断 360min", ts=now - timedelta(minutes=1)))
    db.commit()

    circuit.reset_circuit()
    c = circuit.get_circuit(db=db)
    s = c._state[("account", "7")]
    assert s["level"] == 3, "重启后必须恢复到最高级"
    assert c.is_open("account", "7") is True, "未到期的窗口要跟着恢复"
    assert c.cooldown_left("account", "7") > 0


def test_circuit_restore_ignores_stale_events(db: Session) -> None:
    """24h 前的旧熔断不该在重启后把号又关一次。"""
    old = datetime.now() - timedelta(hours=25)
    db.add(AccountEvent(account_id=8, kind="circuit",
                        note="level=3 熔断 360min", ts=old))
    db.commit()
    circuit.reset_circuit()
    c = circuit.get_circuit(db=db)
    assert ("account", "8") not in c._state


# ---------------------------------------------------------------- #11 供给空需求
def test_supply_no_demand_is_not_ok(db: Session) -> None:
    """没有账号参与供给统计时，overall 不许是"充足"。"""
    from config.settings import get_settings

    from app.services import supply

    st = get_settings()
    got = supply.status(db, st)
    assert got["overall"] != "ok", "库里一条需求都没有时显示充足 = 假绿"
    assert got["no_demand"] is True
    assert "账号配置" in got["note"], "note 要点明瓶颈在号/画像，不在料"
