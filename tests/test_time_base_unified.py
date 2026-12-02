# -*- coding: utf-8 -*-
"""架构审查 P2 回归：门禁时间基准统一（2026-11-24）。

彩排传未来 at 时，目标位间隔/素材复用/相似度窗口都按 at 算，
而不是被当下的 now 误拦。全内存库，**不碰账号、不发请求**。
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
                           PublishedPost, Target)
from app.services.matrix import material_reuse_ok, target_cooldown_ok  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def test_target_cooldown_respects_future_at(db: Session):
    """昨天发过、任务排明天：按 at 算间隔已过，不该被拦。"""
    db.add(Target(id=1, key="t", platform="tieba"))
    db.add(PublishedPost(target_id=1, account_id=1, platform="tieba",
                         published_at=datetime.now() - timedelta(minutes=30)))
    db.commit()
    st = type("S", (), {"target_interval_min": 60})()
    now = datetime.now()
    # 按 now：30 分钟前发的，间隔 60min → 未到 → 拦
    assert target_cooldown_ok(db, 1, st, at=now)[0] is False
    # 按 2 小时后的 at（彩排明天任务）：窗口早过 → 放行
    assert target_cooldown_ok(db, 1, st,
                              at=now + timedelta(hours=2))[0] is True


def test_material_reuse_respects_at(db: Session):
    """素材复用窗口按传入 at 计算。"""
    db.add(Account(id=1, platform="weibo", nickname="a"))
    db.add(Material(id=1, body="x" * 100, state="used"))
    db.add(PublishTask(id=1, material_id=1, account_id=1,
                       scheduled_at=datetime.now()))
    db.add(PublishedPost(task_id=1, account_id=1, platform="weibo",
                         published_at=datetime.now() - timedelta(hours=2)))
    db.commit()
    st = type("S", (), {"material_reuse_interval_h": 4})()
    # at=now：2h 前发过，间隔 4h → 拦
    assert material_reuse_ok(db, 1, st, at=datetime.now())[0] is False
    # at=明天：窗口早过 → 放行
    assert material_reuse_ok(db, 1, st,
                             at=datetime.now() + timedelta(days=1))[0] is True


def test_default_at_keeps_now_behavior(db: Session):
    """不传 at 时行为不变（向后兼容）。"""
    st = type("S", (), {"target_interval_min": 60,
                        "material_reuse_interval_h": 4})()
    assert target_cooldown_ok(db, 999, st)[0] is True
    assert material_reuse_ok(db, 999, st)[0] is True
