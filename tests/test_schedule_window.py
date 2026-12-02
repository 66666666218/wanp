# -*- coding: utf-8 -*-
"""发帖落点必须落在当天的黄金窗口里（2026-11-20）。

## 现场

库里两条微博任务落在 **23:07 / 23:55**，而微博窗口是 21:00–22:40。

来路是 `next_post_day` 的"错开"逻辑：同号多条任务要错开 45~110 分钟，它
一路加到越过窗口末尾还是照 `return cand` —— 于是名义上"避开了同一分钟"，
实际是熬夜发文，窗口设计（躲夜间机审 / 贴高峰）整个被绕过。一个晚上堆
4 条、白天一条没有，这本身就是与"真人"相反的形状。

## 口径

- 窗口**边界**和窗口内取点必须是**同一份定义**（`prime_window_in_day`）；
  以前只有"窗口内随机一点"那一半，没人能回答"这还在窗口里吗"。
- 错开越过窗口末尾 → 换**下一天**，不许原地返回。
"""
from __future__ import annotations

import inspect
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, AccountProfile, Base  # noqa: E402
from app.services import publisher as pub  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, platform: str, chrono: str = "day") -> Account:
    a = Account(platform=platform, label="t", state="healthy", warm_level=90,
                enabled=True,
                created_at=datetime.now() - timedelta(days=60))
    db.add(a)
    db.flush()
    db.add(AccountProfile(account_id=a.id, domain="考研资料",
                          consistency_score=1.0, chronotype=chrono))
    db.commit()
    return a


def test_window_edges_are_single_source(db: Session) -> None:
    day = datetime(2026, 11, 21).date()
    start, end = pub.prime_window_in_day(_acc(db, "weibo"), day)
    assert (start.hour, start.minute) == (21, 0)
    assert (end.hour, end.minute) == (22, 40)


def test_chronotype_shifts_window(db: Session) -> None:
    """night 档整体推后 1h —— 窗口边界也要跟着动,否则"窗口内"是假的。"""
    day = datetime(2026, 11, 21).date()
    start, end = pub.prime_window_in_day(_acc(db, "weibo", "night"), day)
    assert start.hour == 22
    assert end.hour >= 23


def test_platform_without_window_keeps_old_behaviour(db: Session) -> None:
    day = datetime(2026, 11, 21).date()
    start, end = pub.prime_window_in_day(_acc(db, "unknown_platform"), day)
    assert (start.hour, start.minute) == (9, 0)
    assert (end - start) == timedelta(hours=2)


def test_prime_time_in_day_uses_the_same_edges(db: Session) -> None:
    acc = _acc(db, "tieba")
    day = datetime(2026, 11, 21).date()
    start, end = pub.prime_window_in_day(acc, day)
    for _ in range(30):
        got = pub.prime_time_in_day(acc, day)
        assert start <= got <= end, got


def test_spread_never_returns_outside_window() -> None:
    """错开越过窗口末尾 → 换天,不许原地 return（结构级回归）。

    这条用 AST 断言而不是跑数据:要稳定复现"窗口被塞满"需要 8 天都排满，
    造起来比断言本身还脆（第 15 条：别把自己的实现对抄一遍当测试）。
    """
    import ast
    import textwrap

    src = textwrap.dedent(inspect.getsource(pub.next_post_day))
    tree = ast.parse(src)
    fn = tree.body[0]
    # 找 `for _ in range(6):`（错开循环）
    loops = [n for n in ast.walk(fn) if isinstance(n, ast.For)
             and isinstance(n.iter, ast.Call)
             and getattr(n.iter.func, "id", "") == "range"]
    #: 认错的循环会把断言验到外层 `for i in range(1, 9)` 上（假绿）——
    #: 用"体内有 break"这一特征锁到错开循环本身。
    spread = next((l for l in loops if any(
        isinstance(s, ast.If) and any(isinstance(x, ast.Break) for x in s.body)
        for s in l.body)), None)
    assert spread is not None, "错开循环找不到了"
    # ① 循环里必须有"越过窗口末尾就 break"的判据
    has_break = any(
        isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
        and isinstance(n.body[0], ast.Break)
        for n in spread.body)
    assert has_break, "没有『越过窗口就 break』的判据"
    # ② 循环之后必须紧跟 `continue`（换下一天），不是 `return cand`
    parent_body = next(n.body for n in ast.walk(fn)
                       if isinstance(n, ast.If) and spread in n.body)
    after = parent_body[parent_body.index(spread) + 1]
    assert isinstance(after, ast.Continue), \
        f"循环之后是 {type(after).__name__},应该是 continue(换天)"
