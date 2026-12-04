# -*- coding: utf-8 -*-
"""彩排自身异常：放行但必须可见（审计 #5 回归）。

## 现场
`_preflight_gate` 的 `except Exception: return True` 让 L2 登录态 / L3
外链撞题任一抛错都当"彩排通过" —— 观测坏了假装观测过。但不能因旁路
观测挂掉就停发帖（那才是新单点）。折中：放行 + 落 `preflight_error`
告警，让失败可追。

全内存库 + monkeypatch inspect，**不碰账号、不发请求**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, Alert, Base, Material, PublishTask  # noqa: E402
from app.services import scheduler  # noqa: E402


def _db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    s.add(Account(id=1, platform="weibo", label="彩排测试号", enabled=True))
    s.add(Material(id=1, title="t", body="b", state="pending"))
    s.add(PublishTask(id=1, account_id=1, material_id=1,
                      status="pending", retry_count=0))
    s.commit()
    return s


def test_preflight_exception_passes_but_alerts(monkeypatch) -> None:
    db = _db()

    def _boom(*a, **kw):
        raise RuntimeError("login_state 崩了")

    monkeypatch.setattr("app.services.preflight.inspect", _boom)
    t = db.get(PublishTask, 1)

    ok = scheduler._preflight_gate(db, t)
    assert ok is True, "旁路观测出错不能停发帖"
    alerts = db.query(Alert).filter_by(kind="preflight_error").all()
    assert len(alerts) == 1, "但必须落一条可见告警，不能静默放行"
    assert "login_state 崩了" in alerts[0].message
    db.close()
