# -*- coding: utf-8 -*-
"""体检发现登录态丢失 → 必须落库 + 告警（审计 #1 回归）。

## 现场
`_probe_weibo_login` 2026-11-10 就正确返回 `need_verify`（cookie 掉线），
但 `check_all()` 的分支只有 banned/expired/restricted —— 结论被算进 `row`
后直接丢弃：不改状态、不写事件、不告警。号继续在库里当 healthy，
发帖才以 `errno=100006` 现形，养号每天照喂。

本测试用 monkeypatch 替掉探针，**不发任何真实请求、不碰账号**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, AccountEvent, Base  # noqa: E402
from app.services import account_probe as ap  # noqa: E402
from app.services.alerting import active_alerts  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def _acc(db: Session, state: str = "healthy") -> Account:
    a = Account(platform="weibo", label="掉登录测试号", nickname="测试号",
                state=state, enabled=True)
    db.add(a)
    db.commit()
    return a


def test_need_verify_lands_state_event_and_alert(db: Session, monkeypatch) -> None:
    """掉登录结论不许被丢弃：状态 + 事件 + 告警三样都要有。"""
    acc = _acc(db)
    monkeypatch.setattr(ap, "_PROBES", {
        "weibo": lambda a, headless: ("need_verify", "平台要求重新登录(ok=-100)")
    })

    rows = ap.check_all(db, headless=True)

    db.refresh(acc)
    assert acc.state == "need_verify", "掉登录必须落状态，不能继续当 healthy"
    assert acc.cooldown_until is None, "不该设冷却——到期只会再放出去撞墙"
    assert rows[0]["action"] == "need_verify"

    ev = db.scalars(select(AccountEvent).where(
        AccountEvent.account_id == acc.id,
        AccountEvent.kind == "need_verify")).all()
    assert len(ev) == 1, "必须留一条事件，否则看板查不到为什么停"

    alerts = active_alerts(db)
    assert any(a.kind == "account_login_lost" and a.key == str(acc.id)
               for a in alerts), "必须告警——这是要人扫码的事，系统无自救"


def test_other_states_still_work(db: Session, monkeypatch) -> None:
    """补分支不能碰坏原有的 banned/expired/restricted 路径。"""
    acc = _acc(db)
    monkeypatch.setattr(ap, "_PROBES", {
        "weibo": lambda a, headless: ("expired", "登录态失效")
    })
    rows = ap.check_all(db, headless=True)
    db.refresh(acc)
    assert acc.state == "expired" and rows[0]["action"] == "expired"
    assert not any(a.kind == "account_login_lost" for a in active_alerts(db))
