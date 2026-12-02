# -*- coding: utf-8 -*-
"""/api/posts 每帖带最新指标（2026-11-27 用户要"能看到数据"）。

钉的坑：
1. `post_metrics` 每帖有几十条快照，必须只取**最新一条**，不是随便一条、
   也不是全部（那样列表会被撑爆）。
2. 没指标的帖（没回流/没采到）`metric=None`，不许编 0 —— 0 会被前端
   显示成"0 浏览"，与"平台不公开"混淆。
3. 多帖混在一起时不能串台：A 帖的指标不能落到 B 帖上（window 分区）。
"""
from __future__ import annotations

import sys
from pathlib import Path

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.api.views import posts  # noqa: E402
from app.db.database import Base  # noqa: E402
from app.db.models import Account, PostMetric, PublishedPost  # noqa: E402


def _fresh_db() -> Session:
    """★ 2026-11-27 改内存库:原来用 `get_session_factory()` 直连生产
    `data/matrix.db`,虽然 rollback 了假帖,但 session factory 首次创建会
    在生产库上跑 `create_all` + 迁移 DDL —— 测试对生产库的 DDL 写入是
    不能接受的副作用。这里自建内存库,跟项目里其他测试一致。
    """
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    db = Session(eng)
    db.add(Account(id=1, platform="weibo", label="test", nickname="测试号",
                   state="healthy", enabled=True))
    db.commit()
    return db


def test_posts_carry_latest_metric(monkeypatch):
    """造 2 帖 + 每帖 2 条快照，断言取最新且不串台。"""
    db = _fresh_db()
    try:
        p1 = PublishedPost(account_id=1, platform="weibo", url="http://x/1",
                           tid="1", alive=True)
        p2 = PublishedPost(account_id=1, platform="tieba", url="http://x/2",
                           tid="2", alive=True)
        db.add_all([p1, p2])
        db.flush()
        # p1：旧 10 → 新 20；p2：只有一条 7
        db.add_all([
            PostMetric(post_id=p1.id, views=10, replies=1, likes=0),
            PostMetric(post_id=p1.id, views=20, replies=2, likes=3),
            PostMetric(post_id=p2.id, views=7, replies=4, likes=5),
        ])
        db.flush()
        out = posts(alive=True, limit=10, db=db)
        by_id = {r["id"]: r for r in out["items"]}
        assert by_id[p1.id]["metric"]["views"] == 20, "必须取最新一条"
        assert by_id[p1.id]["metric"]["likes"] == 3
        assert by_id[p2.id]["metric"]["views"] == 7, "不能串台"
        assert by_id[p2.id]["metric"]["likes"] == 5
        assert "ts" in by_id[p1.id]["metric"], "要有采样时间"
    finally:
        db.close()


def test_posts_without_metric_is_none():
    """没指标的帖 metric=None，不是 0。"""
    db = _fresh_db()
    try:
        p = PublishedPost(account_id=1, platform="zhihu",
                          url="http://x/none", tid="none", alive=True)
        db.add(p)
        db.flush()
        out = posts(alive=True, limit=10, db=db)
        by_id = {r["id"]: r for r in out["items"]}
        assert by_id[p.id]["metric"] is None
    finally:
        db.close()
