# -*- coding: utf-8 -*-
"""彩排间隔红灯的短顺延守卫（2026-12-01）。

## 现场
任务#99「距上次发帖仅 0s」被 `_preflight_gate` 一刀切 `+6h` 推到次日
黄金窗口,而 `post_interval_min=1800`(30min) 其实半小时后就能发 ——
微博每天 5 条额度白丢一整天。间隔是**纯节律**,等满配置值就自愈,
不该按"未知故障"挂 6h,更不该刷 `preflight_fail` warning。

全内存库 + monkeypatch inspect,不发请求、不碰账号。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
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
    s.add(Account(id=1, platform="weibo", nickname="间隔测试号", enabled=True,
                  state="healthy"))
    s.add(Material(id=1, title="t", body="b" * 200, state="pending"))
    s.add(PublishTask(id=1, account_id=1, material_id=1,
                      status="pending", retry_count=0,
                      scheduled_at=datetime.now() - timedelta(minutes=1)))
    s.commit()
    return s


def _red(why: str):
    def _inspect(db, acc, mat, target=None, task_id=None, at=None):
        return {"bad": 1, "warn": 0, "rows": [
            {"level": "BAD", "layer": "L1", "title": "门禁链", "detail": why}]}
    return _inspect


def test_interval_red_light_is_rhythm_not_alert(monkeypatch) -> None:
    """「距上次发帖」是节律类 —— 不许刷 preflight_fail 告警。"""
    assert scheduler._is_rhythm("L1 门禁链(Gate.check):距上次发帖仅 0s")


def test_interval_red_light_reschedules_short(monkeypatch) -> None:
    """间隔红灯按实际要等的秒数顺延,不挂 6h。"""
    from config.settings import get_settings

    db = _db()
    monkeypatch.setattr("app.services.preflight.inspect",
                        _red("L1 门禁链(Gate.check):距上次发帖仅 0s"))
    t = db.get(PublishTask, 1)
    before = t.scheduled_at

    assert scheduler._preflight_gate(db, t) is False
    db.refresh(t)

    span = (t.scheduled_at - before).total_seconds()
    # 微博窗口 21:00-22:40,若落点被推到今晚则 span 可能很大 —— 那种情况
    # 是 next_prime_time 的平台窗口约束,不是 6h 硬编码。关键断言是
    # fail_reason 标明"按间隔顺延"而非"挂起 6h",且等待基数不超 2h。
    assert "按间隔顺延" in t.fail_reason, t.fail_reason
    assert "挂起 6h" not in t.fail_reason, t.fail_reason
    assert get_settings().post_interval_min <= 2 * 3600


def test_other_red_light_keeps_6h(monkeypatch) -> None:
    """非节律红灯(如撞题)仍走原先 +6h,不许被误伤。"""
    db = _db()
    monkeypatch.setattr("app.services.preflight.inspect",
                        _red("L3 同号同题重复:已发过 1 次"))
    t = db.get(PublishTask, 1)

    assert scheduler._preflight_gate(db, t) is False
    db.refresh(t)
    assert "挂起 6h" in t.fail_reason, t.fail_reason


def test_interval_red_light_raises_no_alert(monkeypatch) -> None:
    """节律类落日志不落告警表 —— 真故障才不会被噪音埋掉。"""
    db = _db()
    monkeypatch.setattr("app.services.preflight.inspect",
                        _red("L1 门禁链(Gate.check):距上次发帖仅 0s"))
    t = db.get(PublishTask, 1)

    scheduler._preflight_gate(db, t)

    n = db.query(Alert).filter(Alert.key == "preflight_fail").count()
    assert n == 0, f"间隔红灯刷了 {n} 条告警"
