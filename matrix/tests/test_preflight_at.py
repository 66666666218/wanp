# -*- coding: utf-8 -*-
"""彩排必须按**任务的计划时刻**判定，不能拿"此刻"去量明天的任务（2026-11-23）。

## 现场

- 任务 #82：计划 **11-24 12:47**（贴吧），11-23 12:11 被彩排判红灯 ——
  理由「距上次发帖仅 1763s」。可那是**今天** 11:36 刚发过一帖，
  跟明天中午那条隔了 25 小时，根本不是同一个间隔。
- 任务 #78：计划 **11-23 22:24**（微博），11-22 22:41 被判红灯 ——
  理由「滚动 24h 已发 2 条（上限 2）」。11-23 是新的一天，一条都没发。

根因是两道：`Gate.check` 里所有时间判据写死 `datetime.now()`；
彩排的 L4 又**另写了一套**日限（全平台滚动 24h + 硬编码微博 2/其余 3），
与门禁（知乎滚动 24h、其余自然日、cap 走 `platform_daily_cap`）对不上。

## 口径（本文件锁死）

1. 彩排对**未来**任务用 `max(现在, 计划时刻)` 做基准；已过期的任务用现在。
2. 日限只有一个来源 `publisher.daily_used`：知乎滚动 24h，其余自然日；
   上限走 `platform_daily_cap`，**不许再出现硬编码的 2/3**。
3. 出口冷却只在"任务时刻仍在冷却"时才拦；临时状态不能当永久状态。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import (Account, Base, Material, PublishTask,  # noqa: E402
                           PublishedPost)
from app.services import preflight, publisher as pub  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, platform: str) -> Account:
    a = Account(platform=platform, label="t", state="healthy", warm_level=90,
                enabled=True, created_at=datetime.now() - timedelta(days=60))
    db.add(a)
    db.commit()
    return a


def _post(db: Session, acc: Account, at: datetime) -> None:
    db.add(PublishedPost(account_id=acc.id, platform=acc.platform,
                         published_at=at, alive=True))
    db.commit()


# ---------------------------------------------------------------- 日限口径
def test_weibo_daily_count_is_natural_day(db: Session) -> None:
    """微博:昨天发的**不算今天**。硬编码"滚动 24h"会把昨天 22:31 那条
    算进今天 12:00，于是今天一条没发却报"已发 2 条"。"""
    acc = _acc(db, "weibo")
    y = datetime.now().replace(hour=22, minute=31, second=0, microsecond=0)
    y -= timedelta(days=1)
    _post(db, acc, y)
    _post(db, acc, y + timedelta(minutes=30))

    today_noon = datetime.now().replace(hour=12, minute=0, second=0,
                                        microsecond=0)
    n, _cap = pub.daily_used(db, acc, pub.get_settings(), at=today_noon)
    assert n == 0, "微博日限按自然日，昨天的两条不能算进今天"

    n2, _ = pub.daily_used(db, acc, pub.get_settings(), at=y + timedelta(minutes=45))
    assert n2 == 2, "同一自然日内应计到 2 条"


def test_zhihu_daily_count_is_rolling_24h(db: Session) -> None:
    """知乎:滚动 24h。昨天 19:41 发的那条，到今天 19:28 仍在窗口内。"""
    acc = _acc(db, "zhihu")
    last = datetime.now().replace(hour=19, minute=41, second=0,
                                  microsecond=0) - timedelta(days=1)
    _post(db, acc, last)

    before = last.replace(hour=19, minute=28) + timedelta(days=1)
    n, cap = pub.daily_used(db, acc, pub.get_settings(), at=before)
    assert (n, cap) == (1, 1), "差 13 分钟不满 24h，仍算已发 1 条"

    after = last + timedelta(hours=24, minutes=5)
    n2, _ = pub.daily_used(db, acc, pub.get_settings(), at=after)
    assert n2 == 0, "满 24h 后应释放额度"


def test_l4_matches_gate_cap(db: Session) -> None:
    """L4 与门禁必须报同一个上限 —— 以前 L4 写死微博 2/其余 3，
    而真实上限（`platform_daily_cap`）是 5，彩排在拦一件门禁根本不管的事。"""
    acc = _acc(db, "weibo")
    st = pub.get_settings()
    rows = preflight.check_plan(db, acc, st, at=datetime.now())
    got = [r for r in rows if r["title"].endswith("已发")]
    assert got, rows
    cap_from_l4 = pub.platform_daily_cap(acc, st)
    assert f"上限 {cap_from_l4}" in got[0]["detail"]


def test_check_plan_source_has_no_hardcoded_cap() -> None:
    """结构护栏：L4 里不许再出现 `cap = 2 if ... else 3` 这种硬编码。

    踩过一次就够了 —— 写死之后配置改了它不知道，两边永远对不上。
    """
    import inspect as _inspect

    src = _inspect.getsource(preflight.check_plan)
    assert "daily_used" in src, "L4 的日限必须走 publisher.daily_used"
    assert "cap = 2 if" not in src and "cap = 3" not in src


# ---------------------------------------------------------------- 时间基准
def test_inspect_uses_task_scheduled_at_for_future_task(db: Session,
                                                        monkeypatch) -> None:
    """接线：彩排一条**未来**任务时，传给门禁的基准时刻必须是计划时刻。"""
    acc = _acc(db, "tieba")
    mat = Material(title="t", body="b", domain="kaoyan", platform_hint="tieba")
    db.add(mat)
    db.commit()
    future = datetime.now() + timedelta(days=1)
    t = PublishTask(material_id=mat.id, account_id=acc.id,
                    scheduled_at=future, status="pending")
    db.add(t)
    db.commit()

    seen: dict = {}
    monkeypatch.setattr(pub.Gate, "check",
                        lambda self, a, m, target=None, exclude_task_id=None,
                        first_post_test=False, at=None: (seen.setdefault("at", at), (True, ""))[1])
    preflight.inspect(db, acc, mat, task_id=t.id)

    assert seen.get("at") == future, (
        "彩排未来任务必须用它的计划时刻做基准，否则明天的任务会被今天的"
        "间隔/日限拦下（#78 / #82 就是这样白的红灯）")


def test_inspect_uses_now_for_overdue_task(db: Session, monkeypatch) -> None:
    """已过期/正在跑的任务用"现在" —— 它要模拟的就是"此刻能不能发"。"""
    acc = _acc(db, "tieba")
    mat = Material(title="t", body="b", domain="kaoyan", platform_hint="tieba")
    db.add(mat)
    db.commit()
    past = datetime.now() - timedelta(hours=2)
    t = PublishTask(material_id=mat.id, account_id=acc.id,
                    scheduled_at=past, status="pending")
    db.add(t)
    db.commit()

    seen: dict = {}
    monkeypatch.setattr(pub.Gate, "check",
                        lambda self, a, m, target=None, exclude_task_id=None,
                        first_post_test=False, at=None: (seen.setdefault("at", at), (True, ""))[1])
    before = datetime.now()
    preflight.inspect(db, acc, mat, task_id=t.id)
    assert seen.get("at") is not None and seen["at"] >= before


# ---------------------------------------------------------------- 出口冷却
def test_egress_wall_only_blocks_while_active(db: Session) -> None:
    """出口墙只在"任务时刻仍在冷却"时拦。墙今天 20:31 到期，
    明天的任务不该被它拦 —— 临时状态不是永久状态。"""
    from app.services.account_hub import AccountHub

    acc = _acc(db, "tieba")
    st = pub.get_settings()
    hub = AccountHub(db, st)
    until = hub.note_egress_wall(acc, note="test", hours=8)

    assert hub.egress_wall_until(acc.id) is not None, "墙应已记账"
    # 直接用 Gate 判：at 落在墙之后 → 这一项不该再报"出口冷却中"
    mat = Material(title="t", body="b", domain="kaoyan", platform_hint="tieba")
    db.add(mat)
    db.commit()
    ok, why = pub.Gate(db, st).check(acc, mat, at=until + timedelta(minutes=1))
    assert "出口冷却中" not in why, why
