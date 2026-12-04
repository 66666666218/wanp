# -*- coding: utf-8 -*-
"""养号读侧退避守卫（2026-12-01）。

#5 实测:12-01 02:01 被标 unhuman 退避至 14:01,而 `next_warm_at=10:02`。
采集侧 `scheduler._run_collect` 早有 `unhuman_until` 闸,养号侧漏了 ——
窗口内照常上号,browse/search/follow 全是读请求,每打一次都是一次
负面互动,等于替 imfrozen 限制续期。

钉死两条:
1. 退避窗口内 `warm_account` 整轮跳过,**不罚号不告警**;
2. 不推进 `next_warm_at` —— 窗口到期后下一轮立即可养,不许白等
   一个 0.7~2.6h 的随机间隔。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import Account, AccountEvent, AccountProfile, Base
from app.services import warmer


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, *, platform: str = "zhihu") -> Account:
    acc = Account(platform=platform, nickname="测试号", enabled=True,
                  state="healthy", warm_level=100,
                  next_warm_at=datetime.now() - timedelta(minutes=1))
    db.add(acc)
    db.commit()
    db.add(AccountProfile(account_id=acc.id, domain="考研", target_pool="[]"))
    db.commit()
    return acc


def _resting(db: Session, acc: Account, hours: float = 4) -> None:
    db.add(AccountEvent(account_id=acc.id, kind="unhuman",
                        until=datetime.now() + timedelta(hours=hours),
                        note="测试:读侧被 unhuman"))
    db.commit()


def test_warm_skipped_in_read_rest_window() -> None:
    """窗口内整轮跳过,返回 skipped;账号状态一点不动。"""
    db = _db()
    acc = _acc(db)
    _resting(db, acc)
    before = (acc.state, acc.cooldown_until, acc.warm_level)

    r = warmer.warm_account(db, acc)

    assert r.get("skipped") and "读侧退避" in r["skipped"], r
    db.refresh(acc)
    assert (acc.state, acc.cooldown_until, acc.warm_level) == before, \
        "退避是读侧状态,不许罚账号(改 state/冷却/发育分)"


def test_rest_window_does_not_push_next_warm_at() -> None:
    """★ 不推进 next_warm_at:14:01 到期,next 还是 10:02 ⇒ 到期即可养。"""
    db = _db()
    acc = _acc(db)
    _resting(db, acc)
    nxt = acc.next_warm_at

    warmer.warm_account(db, acc)

    db.refresh(acc)
    assert acc.next_warm_at == nxt, \
        f"跳过却把 next_warm_at 推到 {acc.next_warm_at},窗口到期后白等"


def test_clear_event_releases_the_gate() -> None:
    """`unhuman_clear` 在前 → 窗口已摘 → 养号照常(不信过期的 unhuman)。"""
    db = _db()
    acc = _acc(db)
    _resting(db, acc)
    db.add(AccountEvent(account_id=acc.id, kind="unhuman_clear", until=None,
                        note="测试:已恢复"))
    db.commit()

    assert warmer._read_rest_until(db, acc) is None


def test_expired_window_releases_the_gate() -> None:
    db = _db()
    acc = _acc(db)
    db.add(AccountEvent(account_id=acc.id, kind="unhuman",
                        until=datetime.now() - timedelta(minutes=1)))
    db.commit()

    assert warmer._read_rest_until(db, acc) is None


def test_read_rest_gate_is_platform_agnostic() -> None:
    """判据按账号事件,不写死平台 —— 贴吧/微博若被标 unhuman 同样停读。"""
    db = _db()
    acc = _acc(db, platform="tieba")
    _resting(db, acc)

    assert warmer._read_rest_until(db, acc) is not None
    assert warmer.warm_account(db, acc).get("skipped")
