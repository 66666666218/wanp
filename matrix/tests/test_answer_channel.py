# -*- coding: utf-8 -*-
"""知乎答题作为一等内容渠道（2026-11-27）。

钉死两件事：
1. **回答和文章同池占 1 条/24h**。`kind` 只是标注形态、让看板看得见，
   绝不能变成"回答另算一条"的后门；
2. 答题不走养号通道。`warm_catalog` 没有 answer，`PublishedPost` 只由
   `publisher.publish()` 写 —— 绕过它就不会落库、也就不会占名额。
"""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.adapters.zhihu import ZhihuAdapter
from app.api.views import posts
from app.db.database import _migrate_row_values
from app.db.models import Account, Base, PublishedPost, Target
from app.services import publisher
from config.settings import get_settings


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def test_published_kind_distinguishes_answer_from_article() -> None:
    q = SimpleNamespace(kind="question")
    article_target = SimpleNamespace(kind="topic")
    assert publisher.published_kind("zhihu", q) == "answer"
    assert publisher.published_kind("zhihu", article_target) == "article"
    assert publisher.published_kind("zhihu", None) == "article"
    assert publisher.published_kind("tieba", q) == "post"


def test_publish_writes_kind_into_published_post() -> None:
    """`kind` 必须在 publish 成功那条路径上落库，不是只写在 API 里。"""
    src = inspect.getsource(publisher.publish)
    assert "published_kind(acc.platform, target)" in src
    assert "PublishedPost(" in src


def test_answer_and_article_share_one_rolling_24h_slot() -> None:
    db = _db()
    acc = Account(platform="zhihu", nickname="答题号", enabled=True,
                  warm_level=100)
    db.add(acc)
    db.commit()
    st = get_settings()
    at = datetime(2026, 11, 27, 14, 0)
    assert publisher.daily_used(db, acc, st, at) == (0, 1)

    db.add(PublishedPost(account_id=acc.id, platform="zhihu", kind="answer",
                         published_at=at - timedelta(hours=1)))
    db.commit()
    assert publisher.daily_used(db, acc, st, at) == (1, 1), \
        "发过回答就占满当天名额，文章不能再发"

    # 文章和回答必须同一把尺：换 kind 不改变计数口径
    db.add(PublishedPost(account_id=acc.id, platform="zhihu", kind="article",
                         published_at=at - timedelta(hours=23)))
    db.commit()
    assert publisher.daily_used(db, acc, st, at) == (2, 1)


def test_answer_not_in_warm_catalog() -> None:
    """严禁把写回答塞进养号动作池——那会绕开 Gate 和 PublishedPost。"""
    catalog = ZhihuAdapter().warm_catalog()
    assert "answer" not in catalog
    assert "publish" not in catalog
    assert set(catalog) <= {"browse", "page", "search", "like", "follow"}


def test_posts_api_exposes_kind() -> None:
    db = _db()
    acc = Account(id=1, platform="zhihu", label="z", nickname="答题号",
                  state="healthy", enabled=True)
    db.add(acc)
    db.commit()
    db.add(PublishedPost(account_id=1, platform="zhihu", kind="answer",
                         url="https://www.zhihu.com/question/1/answer/2"))
    db.commit()
    out = posts(limit=10, db=db)
    assert out["items"][0]["kind"] == "answer"


def test_legacy_zhihu_posts_backfilled_by_kind() -> None:
    """老库加列默认 `post`，存量知乎帖要按 target 形态回填，否则看板全显示主题帖。"""
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    db = Session(eng)
    db.add(Account(id=1, platform="zhihu", nickname="答题号", enabled=True))
    db.commit()
    q = Target(platform="zhihu", kind="question",
               key="https://www.zhihu.com/question/123456")
    db.add(q)
    db.commit()
    db.add_all([
        PublishedPost(account_id=1, platform="zhihu", target_id=q.id,
                      kind="post", url="http://a"),
        PublishedPost(account_id=1, platform="zhihu", target_id=None,
                      kind="post", url="http://b"),
        PublishedPost(account_id=1, platform="tieba", target_id=None,
                      kind="post", url="http://c"),
    ])
    db.commit()
    db.close()
    assert _migrate_row_values(eng)
    db = Session(eng)
    kinds = sorted(p.kind for p in db.scalars(
        select(PublishedPost)).all())
    assert kinds == ["answer", "article", "post"]
    db.close()
