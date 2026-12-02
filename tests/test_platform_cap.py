"""平台级日额钳制 —— 锁死「贴吧/知乎每天每号 1 条」的实证依据。

## 为什么这两个平台要单独钳到 1

不是保守,是踩出来的:

- **知乎**(2026-11-05):zh2 号 11:25 发成功,11:35(隔 10 分钟)再发即撞
  「行为异常,请进行安全验证」。掘金「无人值守AI内容矩阵」的外部实证同向。
- **贴吧**(2026-11-24 复盘):11-23 11:36「河南农业大学吧」成功,12:31(55
  分钟后)同号第二条直接 `errno=224011 交互需要验证码`,同一时刻网页路也是
  滑块墙。更贵的是后效:11-22 那条连撞 5 次之后,出口 `219.135.168.160`
  从此**一直**要人机验证,11-24 11:40 连当天第一条都发不出去了。
  ⇒ 同号一天发第二条不是"容易失败",而是**把出口 IP 打成需要验证**。

所以这两条钳制是保链路的下限。任何人想放宽,先拿"同号一天连发两条都成功"
的实证来换。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, Base  # noqa: E402
from app.services import publisher as pub  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, platform: str, warm: int = 90) -> Account:
    """warm=90 的时候 `_cap_by_warm` 会放开到 `daily_post_limit`,
    所以下面测到的 1 必然是**平台钳制**在起作用,不是发育分。"""
    a = Account(platform=platform, label="t", state="healthy", warm_level=warm,
                enabled=True, created_at=datetime.now() - timedelta(days=60))
    db.add(a)
    db.commit()
    return a


def test_tieba_capped_to_one_per_day(db: Session) -> None:
    acc = _acc(db, "tieba")
    st = pub.get_settings()
    assert pub.platform_daily_cap(acc, st) == 1


def test_zhihu_capped_to_one_per_day(db: Session) -> None:
    acc = _acc(db, "zhihu")
    st = pub.get_settings()
    assert pub.platform_daily_cap(acc, st) == 1


def test_weibo_still_follows_warm_level(db: Session) -> None:
    """微博没被钳 —— 它一天发 2 条是常态,别被这次改动连坐。
    8/8 成功的记录在 11-23 那一批里。"""
    acc = _acc(db, "weibo")
    st = pub.get_settings()
    assert pub.platform_daily_cap(acc, st) > 1


def test_cap_never_exceeds_global_limit(db: Session) -> None:
    """钳制只会收紧,不会放宽 —— 任何平台都不许超过 `daily_post_limit`。"""
    st = pub.get_settings()
    for platform in ("tieba", "zhihu", "weibo"):
        acc = _acc(db, platform)
        assert pub.platform_daily_cap(acc, st) <= st.daily_post_limit
