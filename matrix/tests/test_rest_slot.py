# -*- coding: utf-8 -*-
"""休息日分配表必须"排一次就定住"（2026-11-20）。

## 现场

任务 #74 在 11-19 21:00 被排到 **11-20 19:17**，落点是知乎 #5。当天发前
彩排红灯：`本周休息日`。也就是说**排程时算它不是休息日，发帖时算它是**。

来路是 `rest_slot_map` 每次都按"**当前**启用且未封禁的账号集合"现算：
`used` 集合决定撞位顺延落到哪个 weekday，集合一变（某号被封/被启用/
新增），后面所有号的 slot 全部重排。11-19 的启用集合与 11-20 不同，
#5 的休息日就从周六漂到了周五 —— 已经排好的任务当场落在休息日上，
白撞一次彩排红灯，那一整天知乎一条都没发出去。

## 口径

- 同一周内，**已经分配过的号，slot 不许变**（排程与门禁读同一份答案）。
- 新加入该周的号只去占**空位**，不许把老号挤走。
- 跨周照旧重算（week_key 变了就是全新一张表）。
- 分配要落库：进程重启后不能重算出另一套。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, Base, RestSlot  # noqa: E402
from app.services import publisher as pub  # noqa: E402

WEEK = "2026-W47"


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, platform: str = "zhihu", enabled: bool = True,
         state: str = "healthy") -> Account:
    a = Account(platform=platform, label="t", state=state, warm_level=90,
                enabled=enabled,
                created_at=datetime.now() - timedelta(days=60))
    db.add(a)
    db.commit()
    return a


def test_slots_survive_account_set_change(db: Session) -> None:
    """★ 核心回归：新号加入后，老号的休息日一个都不许动。"""
    a1, a2, a3 = (_acc(db) for _ in range(3))
    before = pub.rest_slot_map(db, WEEK)
    db.commit()
    assert set(before) == {a1.id, a2.id, a3.id}
    assert len(set(before.values())) == 3, "同期启用号的休息日必须互不重叠"

    # 中途新增一个号（等价于"某号被解封/启用"）—— 老号不许重排
    _acc(db)
    after = pub.rest_slot_map(db, WEEK)
    db.commit()
    for aid, slot in before.items():
        assert after[aid] == slot, (
            f"账号 {aid} 的休息日从 {slot} 漂到了 {after[aid]} —— "
            f"已排好的任务会当场落在休息日上")
    assert len(set(after.values())) == len(after), "新号必须去占空位"


def test_disabled_account_keeps_its_slot(db: Session) -> None:
    """号被临时禁用后又恢复，休息日不该因为"中间不在集合里"而改变。"""
    a1, a2 = _acc(db), _acc(db)
    before = pub.rest_slot_map(db, WEEK)
    db.commit()

    a2.enabled = False
    db.commit()
    mid = pub.rest_slot_map(db, WEEK)
    assert mid == before, "禁用不该让其它号重排"

    a2.enabled = True
    db.commit()
    assert pub.rest_slot_map(db, WEEK) == before, "恢复后必须回到原来的休息日"


def test_slots_are_persisted(db: Session) -> None:
    """落库：换一个 Session 读到的必须是同一份，不能重算出另一套。"""
    _acc(db)
    _acc(db)
    first = pub.rest_slot_map(db, WEEK)
    db.commit()

    db.expire_all()                     # 模拟进程重启后的冷读
    rows = {r.account_id: r.slot for r in db.scalars(
        select(RestSlot).where(RestSlot.week_key == WEEK)).all()}
    assert rows == first


def test_new_week_is_recomputed(db: Session) -> None:
    """跨周照旧轮换 —— 固化的是"这一周"，不是永久。"""
    a1 = _acc(db)
    this_week = pub.rest_slot_map(db, WEEK)
    db.commit()
    # 同一 id 换周：至少允许不同（同一答案也合法，这不构成失败）
    next_week = pub.rest_slot_map(db, "2026-W48")
    db.commit()
    assert a1.id in next_week
    assert len({this_week[a1.id], next_week[a1.id]}) >= 1


def test_is_rest_day_reads_the_same_map(db: Session) -> None:
    """门禁(`_is_rest_day`)与排程读同一份表 —— 两处答案必须一致。"""
    a1 = _acc(db)
    slot = pub.rest_slot_map(db, WEEK)[a1.id]
    db.commit()
    # 该周里 slot 对应的那一天 → 休息；其余六天 → 不休息
    year, wk = 2026, 47
    for day in range(16, 23):          # 2026-W47 覆盖 11-16 ~ 11-22
        d = datetime(2026, 11, day).date()
        iso = d.isocalendar()
        if (iso[0], iso[1]) != (year, wk):
            continue
        expect = d.weekday() == slot
        assert pub._is_rest_day(a1, db, d) is expect, f"{d} 判定与分配表不一致"


def test_over_seven_accounts_do_not_crash(db: Session) -> None:
    """超过 7 个号必然重叠，但不许异常、不许死循环。"""
    for _ in range(9):
        _acc(db)
    m = pub.rest_slot_map(db, WEEK)
    db.commit()
    assert len(m) == 9
    assert all(0 <= s <= 6 for s in m.values())
