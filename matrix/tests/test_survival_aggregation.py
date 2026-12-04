# -*- coding: utf-8 -*-
"""账号级 unhuman 决策按轮聚合，不被帖子遍历顺序左右（§5.2 回归）。

## 现场
`account_events` #5 在 16:20 两秒内：
    809 unhuman  until 22:20:02   帖子#19
    810 clear                     帖子#20（探测恢复正常）
    811 unhuman  until 22:20:05   帖子#21
`check_post` 每帖 mark/clear 一次，同轮结论相反就来回覆盖 ——
最后一条 unhuman 的窗口挡住当晚 20:40 的排程。

本测试只用内存库 + 直接调 `apply_account_decisions`，**不发任何请求**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import (Account, AccountEvent, Alert, Base,  # noqa: E402
                           PublishedPost)
from app.services import survival  # noqa: E402
from app.services.account_hub import AccountHub  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture()
def db() -> Session:
    return _db()


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session) -> Account:
    a = Account(platform="zhihu", nickname="聚合测试号", enabled=True)
    db.add(a)
    db.commit()
    return a


def _count(db: Session, acc: Account, kind: str) -> int:
    return db.query(AccountEvent).filter_by(account_id=acc.id, kind=kind).count()


def test_all_unhuman_marks_exactly_once(db: Session) -> None:
    """全失败 → mark 一次（不是 N 次，也不按最后一帖的时间算窗口）。"""
    acc = _acc(db)
    out = survival.apply_account_decisions(
        db, {acc.id: {"unhuman": 3, "ok": 0}})
    assert out["marked"] == [acc.id]
    assert _count(db, acc, "unhuman") == 1
    assert _count(db, acc, "unhuman_clear") == 0


def test_any_success_clears_not_marks(db: Session) -> None:
    """任一成功 → clear，即使同轮有多条 unhuman（clear 优先）。"""
    acc = _acc(db)
    AccountHub(db).mark_unhuman(acc)          # 先挂一笔账
    assert _count(db, acc, "unhuman") == 1

    out = survival.apply_account_decisions(
        db, {acc.id: {"unhuman": 2, "ok": 1}})
    assert out["cleared"] == [acc.id]
    assert out["marked"] == []
    assert _count(db, acc, "unhuman") == 1, "不许再 mark"
    assert _count(db, acc, "unhuman_clear") == 1, "只落一次 clear"
    alert = db.query(Alert).filter_by(kind="account_unhuman").first()
    assert alert is not None and alert.resolved_at is not None


def test_order_independent(db: Session) -> None:
    """成功在前/在后，结论必须一样 —— 这才是"按账号聚合"的意义。"""
    a1, a2 = _acc(db), _acc(db)
    # 都先挂一笔账，否则 clear_unhuman 幂等（没账可清不写事件）
    AccountHub(db).mark_unhuman(a1)
    AccountHub(db).mark_unhuman(a2)
    survival.apply_account_decisions(db, {a1.id: {"unhuman": 1, "ok": 1},
                                          a2.id: {"ok": 1, "unhuman": 1}})
    for a in (a1, a2):
        assert _count(db, a, "unhuman_clear") == 1, "两号都该清账"
        # 只 mark 了一次（之前挂的那笔），聚合不许再追加 mark
        assert _count(db, a, "unhuman") == 1


def test_check_post_aggregates_instead_of_immediate(db: Session, monkeypatch) -> None:
    """传 agg 时单帖不落账号事件，由轮末统一决策。"""
    acc = _acc(db)
    for i in range(2):
        db.add(PublishedPost(
            account_id=acc.id, platform="zhihu",
            url=f"https://www.zhihu.com/answer/{i}", tid=str(i)))
    db.commit()
    posts = db.query(PublishedPost).all()

    class _Fake:
        def probe(self, url, cookie="", account=None):
            return (True, "unhuman", None)

    monkeypatch.setattr(survival, "get_adapter", lambda platform: _Fake())
    agg: dict[int, dict] = {}
    for p in posts:
        survival.check_post(db, p, agg=agg)

    assert agg[acc.id] == {"unhuman": 2, "ok": 0}
    assert _count(db, acc, "unhuman") == 0, "agg 模式下单帖不许落事件"
    survival.apply_account_decisions(db, agg)
    assert _count(db, acc, "unhuman") == 1
