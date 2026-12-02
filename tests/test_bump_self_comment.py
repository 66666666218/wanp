# -*- coding: utf-8 -*-
"""自顶不能污染流量数据（2026-11-23）。

## 现场

`post_metrics` 里微博 11 条帖的 `comments_count` **恒等于 `bump_count`(=5)**。
把评论正文拉出来看，全是同一个号发的：

    是非不良: 帮顶,这波整理挺用心的
    是非不良: 内容挺全的,收藏了
    是非不良: 看得出来花了不少功夫,顶
    ...

都是 `BUMP_POOL` 里的模板话术。后果有两层：

1. **数据假**。回流判据 `_has_engagement` 只认 `replies + likes > 0`，
   而 replies 恒 ≥ 5 ⇒ 每一条都判"有互动"，老虎机收到的全是假成功，
   回流学习一直在吃空气。
2. **画像脏**。同一个号在一条帖下连说 5 句营销腔，是最典型的刷量形态，
   比不顶更糟 —— 很可能正是微博权重起不来的原因之一。

## 口径（本文件锁死）

- 顶帖次数按平台：贴吧 2（回复真能顶起来），微博/知乎各 1。
- 顶帖间隔 ≥ 24h（原来是 4h，5 次在 20 小时内铺完）。
- 话术里不许再有"顶"字（营销腔）。
- 互动判据扣的是 `own_comments`（只记真发出去的），**不是 `bump_count`**
  —— 后者有 3 处失败分支会置 5 而实际一条都没发。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, Base, PostMetric, PublishedPost  # noqa: E402
from app.services import publisher as pub  # noqa: E402
from app.services.strategist import _has_engagement  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _post(db: Session, platform: str = "weibo", bump: int = 0,
          own: int = 0) -> PublishedPost:
    a = Account(platform=platform, label="t", state="healthy", warm_level=90,
                enabled=True, created_at=datetime.now())
    db.add(a)
    db.commit()
    p = PublishedPost(account_id=a.id, platform=platform, alive=True,
                      bump_count=bump, own_comments=own,
                      published_at=datetime.now())
    db.add(p)
    db.commit()
    return p


def _metric(db: Session, post: PublishedPost, replies: int, likes: int = 0) -> None:
    db.add(PostMetric(post_id=post.id, ts=datetime.now(), views=0,
                      replies=replies, likes=likes, alive=True))
    db.commit()


# ---------------------------------------------------------------- 顶帖强度
def test_bump_cap_by_platform() -> None:
    assert pub._bump_max_for("tieba") == 2
    assert pub._bump_max_for("weibo") == 1
    assert pub._bump_max_for("zhihu") == 1
    assert pub._bump_max_for("unknown_platform") == 1


def test_bump_interval_at_least_one_day() -> None:
    """4h × 5 次 = 20 小时内自导自演五幕。至少拉到 24h。"""
    from config.settings import get_settings

    assert get_settings().bump_interval_min >= 86400


def test_bump_pool_has_no_marketing_words() -> None:
    """话术里不许再有"顶" —— 上一版 8 条全是"顶",连发 5 条就是刷量画像。"""
    assert pub.BUMP_POOL, "话术池不能为空"
    for s in pub.BUMP_POOL:
        assert "顶" not in s, f"话术仍带营销腔: {s}"


# ---------------------------------------------------------------- 互动判据
def test_engagement_subtracts_own_comments(db: Session) -> None:
    """replies 5 条全是我们自己发的 → 不算互动。"""
    p = _post(db, bump=5, own=5)
    _metric(db, p, replies=5)
    assert _has_engagement(db, p.id) is False


def test_engagement_counts_real_replies(db: Session) -> None:
    """replies 5、自评 2 → 3 条是真读者，算互动。"""
    p = _post(db, bump=2, own=2)
    _metric(db, p, replies=5)
    assert _has_engagement(db, p.id) is True


def test_engagement_uses_own_comments_not_bump_count(db: Session) -> None:
    """★ `bump_count` 有失败分支会置 5（`bad_target:`/`needs_human`/`banned:`），
    那时**一条自评都没发出去**。拿它扣会把 5 条真实回复扣成 0 —— 这就是
    为什么要单独记 `own_comments`。"""
    p = _post(db, bump=5, own=0)          # 顶帖全失败，但计数被置 5
    _metric(db, p, replies=5)
    assert _has_engagement(db, p.id) is True, (
        "bump_count=5 但 own_comments=0，那 5 条回复是真读者的，不能扣")


def test_engagement_likes_always_count(db: Session) -> None:
    """点赞不是我们发的（没有自赞逻辑），不扣。"""
    p = _post(db, bump=1, own=1)
    _metric(db, p, replies=1, likes=1)
    assert _has_engagement(db, p.id) is True


def test_engagement_without_snapshot_is_true(db: Session) -> None:
    """没数据不判失败 —— 判词接一个取不到的信号，比不接更糟。"""
    p = _post(db)
    assert _has_engagement(db, p.id) is True


def test_engagement_never_negative(db: Session) -> None:
    """自评数大于平台回报（探测滞后）时不许出现负数，按 0 算。"""
    p = _post(db, bump=2, own=5)
    _metric(db, p, replies=2, likes=0)
    assert _has_engagement(db, p.id) is False
