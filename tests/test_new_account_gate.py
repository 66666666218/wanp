# -*- coding: utf-8 -*-
"""新号防封两道闸的回归测试（2026-11-19）。

这一组锁的是**三个死掉的号换来的两条规则**，不是保险值：

| 号 | 注册 → 首发 | 结局 |
|---|---|---|
| #6 | 9 分钟（走 first_post_test） | 37 分钟后被锁帖，永久封 |
| #2 | 395h，但首发后 2.4h/0.6h/0.2h 连发 3 条 | 次日封 |
| #5 | 70.6h（与 #6 同日注册） | 至今 healthy |

判据要点：
1. 新号静默期只判"**一条都没发过**"的号 —— 发过帖的号无论多新都不该被它拦；
2. 首帖观察期只判"**恰好发过一条**"的号，用真实发布记录取首帖时间；
3. 这两条**不给 `first_post_test` 豁免**（那工具正是 #6 的入口）；
4. 计划层与门禁共用同一个判据，不许各写一份。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, Base, Material, PublishedPost  # noqa: E402
from app.services import publisher  # noqa: E402
from config.settings import FROZEN_RISK_FIELDS, get_settings  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    s.add(Material(id=1, title="标题", body="正文内容", state="pending",
                   used_count=0, persona="p", domain="考研资料"))
    s.commit()
    return s


def _acc(db, *, created_h_ago: float = 0.0, warm: int = 90,
         state: str = "healthy") -> Account:
    a = Account(id=100, platform="zhihu", label="zhihu-a", nickname="甲",
                state=state, enabled=True, warm_level=warm,
                created_at=datetime.now() - timedelta(hours=created_h_ago))
    db.add(a)
    db.commit()
    return a


def _post(db, acc, *, hours_ago: float) -> PublishedPost:
    p = PublishedPost(account_id=acc.id, platform=acc.platform,
                      tid=f"t{int(hours_ago * 60)}",
                      published_at=datetime.now() - timedelta(hours=hours_ago))
    db.add(p)
    db.commit()
    return p


def _st(**kw):
    base = {"new_account_rest_h": 72, "first_post_guard_h": 24}
    base.update(kw)
    return get_settings().model_copy(update=base)


# ---------------------------------------------------------------- 静默期

def test_brand_new_account_is_blocked(db) -> None:
    """#6 的形状：注册 9 分钟就想发 —— 必须拦，且原因要写清楚。"""
    acc = _acc(db, created_h_ago=0.15)
    ok, why = publisher.new_account_gate(db, acc, _st())
    assert ok is False
    assert "新号静默期" in why


def test_account_that_waited_is_allowed(db) -> None:
    """#5 的形状：同一天注册但等了三天再发 —— 必须放行。

    ★ 用 73h 而不是 #5 真实的 70.6h：阈值定在 72h，**故意比唯一成功的样本
      再严 1.4 小时**。理由是样本只有一个 —— #5 活了不代表 70.6h 是安全线，
      只代表"它没死"。这种只有一个观测的地方，阈值取在观测值**外侧**。
    """
    acc = _acc(db, created_h_ago=73)
    ok, why = publisher.new_account_gate(db, acc, _st())
    assert ok is True, why


def test_the_only_success_sample_is_just_inside_the_gate(db) -> None:
    """把代价写明：#5 的 70.6h 会被这道闸多押 1.4 小时。

    这是**已知且接受**的代价 —— 少发 1 条 vs 号当场没，不需要权衡。
    这条测试存在的意义是：将来有人想放宽阈值时，必须看见它压在哪个样本上。
    """
    acc = _acc(db, created_h_ago=70.6)
    ok, why = publisher.new_account_gate(db, acc, _st())
    assert ok is False
    assert "新号静默期" in why


def test_rest_period_boundary(db) -> None:
    acc = _acc(db, created_h_ago=71.9)
    assert publisher.new_account_gate(db, acc, _st())[0] is False
    acc.created_at = datetime.now() - timedelta(hours=72.1)
    db.commit()
    assert publisher.new_account_gate(db, acc, _st())[0] is True


def test_old_account_with_posts_is_never_judged_by_age(db) -> None:
    """发过帖的号不进"新号"分支 —— 哪怕它的 created_at 是刚刚。

    ★ 这条防的是**误伤**：一个刚迁移进库、但平台上已经有历史内容的老号，
      created_at 一定是新的。按年龄判它，等于把老号当新号关三天。
    """
    acc = _acc(db, created_h_ago=0)
    _post(db, acc, hours_ago=500)
    assert publisher.new_account_gate(db, acc, _st())[0] is True


def test_missing_created_at_does_not_block(db) -> None:
    """老数据没有 created_at 时不许拦 —— 宁可少一条保护，不许无故停号。

    ⚠️ `accounts.created_at` 是 NOT NULL，所以"空"不可能来自库，只可能来自
    ORM 内存对象（未 flush 的新实例、或旧结构加载的实例）。这里用替身构造
    那个形状 —— 真去 `acc.created_at = None` 会被 autoflush 直接打回。
    """
    class _Bare:
        id = 999                  # 库里没有发布记录
        created_at = None

    assert publisher.new_account_gate(db, _Bare(), _st())[0] is True


# ---------------------------------------------------------------- 首帖观察期

def test_first_post_watch_blocks_second_post(db) -> None:
    """#2 的形状：首帖 2 小时后就发第二条 —— 必须拦。"""
    acc = _acc(db, created_h_ago=400)
    _post(db, acc, hours_ago=2)
    ok, why = publisher.new_account_gate(db, acc, _st())
    assert ok is False
    assert "首帖观察期" in why


def test_first_post_watch_expires(db) -> None:
    acc = _acc(db, created_h_ago=400)
    _post(db, acc, hours_ago=30)
    assert publisher.new_account_gate(db, acc, _st())[0] is True


def test_watch_uses_earliest_post_not_latest(db) -> None:
    """★ 判据必须取**首帖**，不是 `last_post_at`。

    两帖分别 40h / 2h 前：取最近一条会算出 2h 从而拦住，但它早就过观察期了 ——
    这条锁的就是"用错字段"这种错。
    """
    acc = _acc(db, created_h_ago=400)
    _post(db, acc, hours_ago=40)
    _post(db, acc, hours_ago=2)
    assert publisher.new_account_gate(db, acc, _st())[0] is True


def test_three_posts_skip_watch(db) -> None:
    acc = _acc(db, created_h_ago=400)
    for h in (60, 40, 1):
        _post(db, acc, hours_ago=h)
    assert publisher.new_account_gate(db, acc, _st())[0] is True


# ---------------------------------------------------------------- 接线：门禁与计划层

class _Circuit:
    def record_fail(self, *a, **kw):
        pass

    def record_success(self, *a, **kw):
        pass

    def is_open(self, *a, **kw):
        return False


def test_gate_rejects_new_account_even_with_first_post_test(db, monkeypatch) -> None:
    """★ `first_post_test` 不豁免这条 —— #6 就是从那个口子出去的。

    断言点：`first_post_test=True` 能把 warm/state 两道闸让开（老行为保留），
    但**走不到那两步**就已经被静默期拦下了。
    """
    acc = _acc(db, created_h_ago=0.15, warm=0, state="unknown")
    mat = db.get(Material, 1)
    monkeypatch.setattr(publisher, "get_circuit", lambda *a, **kw: _Circuit())
    ok, why = publisher.Gate(db, _st()).check(acc, mat, first_post_test=True)
    assert ok is False
    assert "新号静默期" in why


def test_usable_accounts_excludes_new_account(db, monkeypatch) -> None:
    """计划层口径必须和门禁一致 —— 否则又是"能排却发不出/能发却排不出"。"""
    from app.services import strategist

    newb = _acc(db, created_h_ago=0.2)
    monkeypatch.setattr("app.services.transport.publish_right_of",
                        lambda *a, **kw: "full")
    assert [a.id for a in strategist.usable_accounts(db, _st())] == []
    newb.created_at = datetime.now() - timedelta(hours=100)
    db.commit()
    assert [a.id for a in strategist.usable_accounts(db, _st())] == [newb.id]


def test_channels_report_says_why(db) -> None:
    """看板归因要能说"新号静默期"，不能只给一个 0。"""
    from app.api.system import _why_no_usable

    acc = _acc(db, created_h_ago=0.2)
    why = _why_no_usable(db, [acc], set(), _st())
    assert "新号静默期" in why


# ---------------------------------------------------------------- 参数保护

def test_knobs_are_frozen() -> None:
    """这两个参数不许 Agent 自己改松 —— 加进冻结表就得真在里面。"""
    assert "new_account_rest_h" in FROZEN_RISK_FIELDS
    assert "first_post_guard_h" in FROZEN_RISK_FIELDS


# ---------------------------------------------------------------- at 基准时刻

def test_at_basis_for_rest_period(db) -> None:
    """★ 审计 #6:彩排用 at 判,不能用 now —— 否则明天的任务被今天拦。"""
    acc = _acc(db, created_h_ago=70.6)   # 今天还差 1.4h 才满 72h
    assert publisher.new_account_gate(db, acc, _st())[0] is False
    # 彩排明天的时刻:同样这个号已经过了静默期
    tomorrow = datetime.now() + timedelta(hours=2)
    ok, why = publisher.new_account_gate(db, acc, _st(), at=tomorrow)
    assert ok is True, why


def test_at_basis_for_first_post_guard(db) -> None:
    """首帖观察期同样吃 at —— 提前一天的彩排不该被今天的 24h 观察期拦。"""
    acc = _acc(db, created_h_ago=200)
    _post(db, acc, hours_ago=23)         # 今天看还差 1h 满 24h
    assert publisher.new_account_gate(db, acc, _st())[0] is False
    later = datetime.now() + timedelta(hours=2)
    ok, why = publisher.new_account_gate(db, acc, _st(), at=later)
    assert ok is True, why
