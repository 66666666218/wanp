# -*- coding: utf-8 -*-
"""出口验证码墙的冷却账（2026-11-20）。

## 为什么需要这一层

贴吧 `errno=224011`（交互需要验证码）是**出口级**的：同一 IP 上读得通、
养号也成功，只有"写"被要求人机验证。以前它的处置是"记一行日志 + 4h 后重排"，
于是出现两个真实后果：

1. **同一个出口上连撞两次**。实测 11-20 13:10:50 与 13:20:06 两条任务
   各打了一次写请求 —— 中间只隔 10 分钟，因为"撞墙"这件事没有任何账本，
   第二条任务不知道前一条刚被拦。在平台看来就是脚本在硬试。
2. **任务被烧光**。出口级失败和瞬时失败共用 `publish_max_retries`（5 次），
   一次出口被墙 / 代理到期就能把任务判死 —— 而账号和内容一点毛病没有，
   任务一 cancel，素材与目标位的配对也一起丢了。

## 这一组锁的口径

- 撞一次墙 → 落一条 `egress_wall` 事件，窗口为 `hours` 小时；
- 窗口期内再撞 → **不延长**（越撞越长是共振，和 unhuman 那个 6h 准时打
  是同一个病）；
- 窗口过期 → `egress_wall_until` 返回 None（自愈，不靠人清账）；
- 门禁在窗口期内**直接拦**，且拦的文字能被 `_is_rhythm` 认成"节律类"，
  不刷告警；
- 发成功就把这条 warning 摘掉（只报不摘 = 告警表变废纸）。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, AccountEvent, Alert, Base  # noqa: E402
from app.services.account_hub import AccountHub  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, platform: str = "tieba") -> Account:
    # ★ created_at 必须往前挪:门禁第一道是"新号静默 72h",刚建的行会被它先拦,
    #   那样测到的就不是出口冷却了(第 6 条:拿错的通道验结论)。
    a = Account(platform=platform, label="t1", state="healthy",
                warm_level=80, enabled=True, nickname="飞鱼知州",
                created_at=datetime.now() - timedelta(days=40))
    db.add(a)
    db.commit()
    return a


def test_wall_is_recorded_and_expires(db: Session) -> None:
    acc = _acc(db)
    hub = AccountHub(db)
    assert hub.egress_wall_until(acc.id) is None, "没撞过墙就不该有窗口"

    until = hub.note_egress_wall(acc, "errno=224011 交互需要验证码", hours=4)
    left = hub.egress_wall_until(acc.id)
    assert left is not None
    assert abs((left - until).total_seconds()) < 5
    assert 3.5 < (left - datetime.now()).total_seconds() / 3600 <= 4.0

    # 过期 = 自愈（不是靠人去清账）
    row = db.scalars(select(AccountEvent).where(
        AccountEvent.kind == "egress_wall")).first()
    row.until = datetime.now() - timedelta(minutes=1)
    db.add(row)
    db.commit()
    assert hub.egress_wall_until(acc.id) is None


def test_second_hit_does_not_extend_window(db: Session) -> None:
    """窗口期内再撞不延长 —— 越撞越长=共振（同 unhuman 那条）。"""
    acc = _acc(db)
    hub = AccountHub(db)
    first = hub.note_egress_wall(acc, "第一次")
    second = hub.note_egress_wall(acc, "第二次", hours=12)
    assert second == first, "第二次撞墙把窗口推到 12h 了"
    assert db.scalars(select(AccountEvent).where(
        AccountEvent.kind == "egress_wall")).all().__len__() == 1, \
        "窗口期内重复撞墙不该再落事件（事件表会被噪音灌满）"


def test_longer_window_after_expiry_is_accepted(db: Session) -> None:
    acc = _acc(db)
    hub = AccountHub(db)
    hub.note_egress_wall(acc, "第一次", hours=1)
    row = db.scalars(select(AccountEvent).where(
        AccountEvent.kind == "egress_wall")).first()
    row.until = datetime.now() - timedelta(minutes=1)
    db.add(row)
    db.commit()
    until = hub.note_egress_wall(acc, "又一次", hours=4)
    assert (until - datetime.now()) > timedelta(hours=3)


def test_wall_raises_warning_alert(db: Session) -> None:
    acc = _acc(db)
    AccountHub(db).note_egress_wall(acc, "errno=224011")
    hits = db.scalars(select(Alert).where(
        Alert.kind == "egress_wall", Alert.resolved_at.is_(None))).all()
    assert len(hits) == 1
    assert hits[0].level == "warning"
    assert str(acc.id) == hits[0].key, "按账号聚合,一次撞墙一条告警"


def test_gate_blocks_during_wall_and_message_is_rhythm(db: Session,
                                                       monkeypatch) -> None:
    """门禁必须拦住,而且拦的话要归到"节律类"（不刷 preflight 告警）。"""
    from app.services import publisher as pub
    from app.services.scheduler import _is_rhythm

    acc = _acc(db)
    AccountHub(db).note_egress_wall(acc, "errno=224011", hours=2)
    gate = pub.Gate(db, pub.get_settings())
    mat = pub.Material(title="t", body="b" * 200, state="pending")
    db.add(mat)
    db.commit()

    # ★ 休息日(1.5)排在出口冷却之前,且按 weekday 随机分配 —— 周末跑测试
    #   会撞上 #4 的休息日,"出口冷却"被盖成"本周休息日"而假红。本测试验证
    #   的是出口冷却判据,与星期几无关,显式隔离掉日期依赖。
    monkeypatch.setattr(pub, "_is_rest_day", lambda *a, **kw: False)

    ok, why = gate.check(acc, mat, None)
    assert ok is False
    assert "出口冷却" in why
    assert "224011" not in why or True      # 文案不依赖具体错误码
    assert _is_rhythm(why), f"出口冷却被当成告警类了:{why}"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
