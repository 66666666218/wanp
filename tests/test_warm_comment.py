# -*- coding: utf-8 -*-
"""贴吧养号评论灰度守卫（2026-11-27）。

这条链路上最容易出的不是"没写"，而是"写了半截"：

- `SCORES` 有 comment、`GATE` 有 comment、三平台 `comment()` 都有，但
  `warm_catalog()` 不列 ⇒ 排程层静默过滤，整条线看起来正常、实际零执行；
- 评论发出去了但文案跨号复用/带链接 ⇒ 把风险直接贴到别人帖子上；
- 验证码是出口级，回帖撞了就罚号 ⇒ 一次验证墙停摆 4 小时。

这里把这三点全部钉死，并确认**只有贴吧灰度**，微博/知乎不受影响。
"""
from __future__ import annotations

import random

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.adapters.base import PublishResult, WarmAction
from app.adapters.tieba import TiebaAdapter
from app.adapters.weibo import WeiboAdapter
from app.adapters.zhihu import ZhihuAdapter
from app.db.models import (Account, AccountProfile, Base, SourcePost,
                           WarmLog)
from app.infra.browser import WallBlocked
from app.services import warm_comment, warmer
from config.settings import get_settings


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, platform: str = "tieba", *, warm_level: int = 80):
    acc = Account(platform=platform, nickname="测试号", enabled=True,
                  warm_level=warm_level)
    db.add(acc)
    db.commit()
    db.add(AccountProfile(account_id=acc.id, domain="考研", target_pool="[]"))
    db.commit()
    return acc


def _posts(db: Session, n: int = 8, platform: str = "tieba"):
    rows = []
    for i in range(n):
        rows.append(SourcePost(
            platform=platform,
            origin_url=f"https://tieba.baidu.com/p/{100000 + i}",
            title=f"第{i}条 考研复习节奏怎么安排",
            snippet="这条帖子讲的是备考安排", forum_name="考研吧"))
    db.add_all(rows)
    db.commit()
    return rows


# ---------------------------------------------------------------- 灰度范围

def test_only_tieba_catalog_lists_comment() -> None:
    """灰度定义：只有贴吧把 comment 加进动作池，微博/知乎保持原样。"""
    assert "comment" in TiebaAdapter().warm_catalog()
    assert "comment" not in WeiboAdapter().warm_catalog()
    assert "comment" not in ZhihuAdapter().warm_catalog()


def test_comment_score_and_gate_were_already_wired() -> None:
    """这次不是新造机制：积分/门槛本来就在，缺的只是 catalog 与文案。"""
    assert warmer.SCORES["comment"][0] == 3
    assert warmer.SCORES["comment"][1] == 3
    assert warmer.GATE["comment"] == 60
    assert warmer.PROB["comment"] < 1.0


# ---------------------------------------------------------------- 文案安全闸

def test_validate_comment_rejects_links_and_promotion() -> None:
    bad = (
        "这个资料挺好的，加我发你网盘链接",
        "我见过80%的人死在三月，别学他们",
        "资源均整理自网络，如有侵权联系删除",
        "说点实在的，这个帖子值得一看",
    )
    for text in bad:
        assert warm_comment.validate_comment(text, set()) == "", text


def test_validate_comment_rejects_reuse_across_accounts() -> None:
    text = "这楼的考研讲得挺实在，之前也卡在这一步。"
    assert warm_comment.validate_comment(text, set()) == text
    assert warm_comment.validate_comment(text, {text}) == ""
    assert warm_comment.validate_comment(text + "。", {text}) == ""


def test_make_comment_is_contextual_and_deterministic(monkeypatch) -> None:
    monkeypatch.setattr(warm_comment, "_llm_ready", lambda st: False)
    db = _db()
    acc = _acc(db)
    _posts(db)
    text = warm_comment.make_comment(db, acc, "100000", get_settings())
    assert text and 6 <= len(text) <= 80
    assert "链接" not in text and "网盘" not in text
    assert warm_comment.make_comment(db, acc, "100000", get_settings()) == text


def test_make_comment_skips_used_text(monkeypatch) -> None:
    monkeypatch.setattr(warm_comment, "_llm_ready", lambda st: False)
    db = _db()
    acc = _acc(db)
    _posts(db)
    st = get_settings()
    first = warm_comment.make_comment(db, acc, "100000", st)
    db.add(WarmLog(account_id=acc.id, action="comment", target="100000",
                   payload=first, ok=True))
    db.commit()
    second = warm_comment.make_comment(db, acc, "100000", st)
    assert second and second != first


def test_llm_output_must_pass_safety_gate(monkeypatch) -> None:
    monkeypatch.setattr(warm_comment, "_llm_ready", lambda st: True)
    monkeypatch.setattr(warm_comment, "_llm_endpoint", lambda st: ("", ""))
    monkeypatch.setattr(warm_comment, "_chat",
                        lambda *a, **kw: "看我主页拿网盘链接")
    db = _db()
    acc = _acc(db)
    _posts(db)
    text = warm_comment.make_comment(db, acc, "100001", get_settings())
    assert text and "链接" not in text       # 降级到兜底池，不放行 LLM 原文


# ---------------------------------------------------------------- 排程接线

def test_no_repeat_comment_on_same_thread(monkeypatch) -> None:
    monkeypatch.setattr(warm_comment, "_llm_ready", lambda st: False)
    db = _db()
    acc = _acc(db)
    _posts(db, n=1)
    db.add(WarmLog(account_id=acc.id, action="comment", target="100000",
                   payload="已经评过的一条", ok=True))
    db.commit()
    for _ in range(40):
        acts = warmer.pick_actions(db, acc, get_settings())
        assert not [a for a in acts if a.kind == "comment"]


def test_comment_action_carries_text(monkeypatch) -> None:
    monkeypatch.setattr(warm_comment, "_llm_ready", lambda st: False)
    monkeypatch.setitem(warmer.PROB, "comment", 1.0)
    db = _db()
    acc = _acc(db)
    _posts(db)
    random.seed(20261127)
    seen = []
    for _ in range(60):
        seen.extend(a for a in warmer.pick_actions(db, acc, get_settings())
                    if a.kind == "comment")
    assert seen, "概率门放到 1.0 仍排不出 comment"
    for a in seen:
        assert a.target.isdigit()
        assert a.payload and warm_comment.validate_comment(a.payload, set())


def test_comment_action_blocked_on_low_warm_level(monkeypatch) -> None:
    monkeypatch.setattr(warm_comment, "_llm_ready", lambda st: False)
    monkeypatch.setitem(warmer.PROB, "comment", 1.0)
    db = _db()
    acc = _acc(db, warm_level=59)
    _posts(db)
    random.seed(20261127)
    for _ in range(40):
        assert not [a for a in warmer.pick_actions(db, acc, get_settings())
                    if a.kind == "comment"]


# ---------------------------------------------------------------- 适配器分支

def test_tieba_warm_comment_calls_protocol(monkeypatch) -> None:
    adapter = TiebaAdapter()
    calls = []
    monkeypatch.setattr(
        adapter, "comment",
        lambda account, tid, text: (calls.append((tid, text)) or
                                    PublishResult(True, tid=tid)))
    ok = adapter._warm_comment(object(), WarmAction(
        kind="comment", target="100000", payload="这楼的考研讲得挺实在"))
    assert ok is True
    assert calls == [("100000", "这楼的考研讲得挺实在")]


def test_tieba_warm_comment_env_block_not_punished(monkeypatch) -> None:
    adapter = TiebaAdapter()
    monkeypatch.setattr(
        adapter, "comment",
        lambda account, tid, text: PublishResult(
            False, error="retry-later:出口被要求人机验证"))
    with pytest.raises(WallBlocked):
        adapter._warm_comment(object(), WarmAction(
            kind="comment", target="100000", payload="这个点挺关键的"))


def test_tieba_warm_comment_without_text_is_skipped(monkeypatch) -> None:
    adapter = TiebaAdapter()

    def _boom(*args, **kwargs):
        raise AssertionError("没有文案就不该发请求")

    monkeypatch.setattr(adapter, "comment", _boom)
    assert adapter._warm_comment(object(), WarmAction(
        kind="comment", target="100000", payload="")) is False
