# -*- coding: utf-8 -*-
"""供给水位的回归测试。

这一组锁的是「**还剩几天**」这句话的判据 —— 它比"还有多少条"难得多，因为
分母（日均消耗）会变，而算错的后果是**两个方向都危险**：

- 算宽了（说还有 20 天）：其实 3 天就断，断供那天 publish 作业"正常执行、
  发布 0 条"，日志一片安宁，人三天后才发现没发出去。
- 算窄了（天天报断供）：告警一有假，运营就开始忽略所有告警，比不报更糟。

所以下面每一条都在钉一个具体口径：
1. 日均来自**真实发布**，不是理论额度；
2. 库存只算**链还活着**的素材（链死了，素材在库里也发不出去）；
3. 库存按**平台文体**分（给知乎写的那 10 条发不到微博）；
4. 两个号同平台**共吃一份库存**，不许各算一遍；
5. 近 14 天没发过的格子**不报断供**（瓶颈是号/门禁，不是料）。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import (Account, AccountProfile, Base, Material, PanLink,  # noqa: E402
                           PublishedPost)
from app.services import supply  # noqa: E402
from app.services.alerting import active_alerts  # noqa: E402
from config.settings import get_settings  # noqa: E402


# ---------------------------------------------------------------- 基建

@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _settings(**kw):
    st = get_settings()
    base = {"supply_warn_days": 5, "supply_critical_days": 2}
    base.update(kw)
    return st.model_copy(update=base)


def _acct(db, aid=1, platform="zhihu", domain="考研资料", enabled=True) -> Account:
    acc = Account(id=aid, platform=platform, label=f"{platform}-{aid}",
                  nickname=f"号{aid}", state="healthy", enabled=enabled,
                  warm_level=90)
    db.add(acc)
    db.add(AccountProfile(account_id=aid, domain=domain))
    db.commit()
    return acc


def _link(db, lid=1, status="done") -> PanLink:
    pan = PanLink(id=lid, origin_url=f"https://pan.x/{lid}", our_url=f"https://my/{lid}",
                  status=status)
    db.add(pan)
    db.commit()
    return pan


def _mat(db, mid, domain="考研资料", hint="", link_id=1) -> Material:
    db.add(Material(id=mid, title=f"标题{mid}", body="正文", domain=domain,
                    platform_hint=hint, state="pending", used_count=0,
                    persona="正常路人", pan_link_id=link_id))
    db.commit()
    return db.get(Material, mid)


def _posts(db, account_id, n, platform="zhihu", days_ago=1) -> None:
    for i in range(n):
        db.add(PublishedPost(account_id=account_id, platform=platform,
                             published_at=datetime.now()
                             - timedelta(days=days_ago, minutes=i)))
    db.commit()


def _one(db, domain="考研资料", platform="zhihu") -> dict:
    items = [i for i in supply.status(db, _settings())["items"]
             if i["domain"] == domain and i["platform"] == platform]
    assert len(items) == 1, f"应恰好一条 {domain}/{platform},实际 {items}"
    return items[0]


# ---------------------------------------------------------------- 日均口径

def test_days_left_uses_real_published_rate(db) -> None:
    """14 天发 14 条 ⇒ 日均 1.0；库存 10 ⇒ 还剩 10 天。"""
    _acct(db)
    _link(db)
    for mid in range(1, 11):
        _mat(db, mid)
    _posts(db, 1, 14)

    it = _one(db)
    assert it["published"] == 14
    assert it["daily"] == 1.0
    assert it["days_left"] == 10.0
    assert it["level"] == "ok"


def test_rate_is_not_theoretical_quota(db) -> None:
    """只发过 2 条就按 2 条算，不许拿日限 5 充数 —— 否则库存永远"不够"。"""
    _acct(db)
    _link(db)
    for mid in range(1, 11):
        _mat(db, mid)
    _posts(db, 1, 2)

    it = _one(db)
    assert it["daily"] == round(2 / 14, 2)
    assert it["days_left"] > 60          # 2 条/14 天 = 0.14/天 → 70 天


def test_old_posts_outside_window_do_not_count(db) -> None:
    """30 天前的发布不算进 14 天窗口 —— 否则封号后停更的号会被判"还在消耗"。"""
    _acct(db)
    _link(db)
    _mat(db, 1)
    _posts(db, 1, 20, days_ago=40)

    it = _one(db)
    assert it["published"] == 0
    assert it["level"] == "idle"


# ---------------------------------------------------------------- 库存口径

def test_dead_link_material_is_not_stock(db) -> None:
    """链已死 ⇒ 素材还在库里，但发不出去（发布前 ensure_link_ready 会拦）。"""
    _acct(db)
    _link(db, status="dead")
    for mid in range(1, 4):
        _mat(db, mid)
    _posts(db, 1, 14)

    it = _one(db)
    assert it["stock"] == 0
    assert it["level"] == "starved"


def test_platform_hint_must_match(db) -> None:
    """给微博写的素材不算知乎的库存：正文是**按平台文体**生成的。"""
    _acct(db, platform="zhihu")
    _link(db)
    for mid in range(1, 4):
        _mat(db, mid, hint="weibo")
    _posts(db, 1, 14)

    it = _one(db)
    assert it["stock"] == 0, "微博体素材出现在知乎的库存里 = 假富裕"
    assert it["level"] == "starved"


def test_empty_hint_counts_for_every_platform(db) -> None:
    """老数据的 `platform_hint` 为空 = 通用，两边都要算。"""
    _acct(db, aid=1, platform="zhihu")
    _acct(db, aid=2, platform="weibo")
    _link(db)
    _mat(db, 1, hint="")
    _posts(db, 1, 7)
    _posts(db, 2, 7, platform="weibo")

    assert _one(db, platform="zhihu")["stock"] == 1
    assert _one(db, platform="weibo")["stock"] == 1


def test_two_accounts_same_platform_share_one_stock(db) -> None:
    """同平台两个号共吃一份库存 —— 分开算会把同一批料数两遍，两行都"够"。"""
    _acct(db, aid=1, platform="zhihu")
    _acct(db, aid=2, platform="zhihu")
    _link(db)
    for mid in range(1, 11):
        _mat(db, mid)
    _posts(db, 1, 7)
    _posts(db, 2, 7)

    it = _one(db)
    assert it["accounts"] == 2
    assert it["daily"] == 1.0, "两个号各 7 条 = 日均 1.0，不是 0.5"
    assert it["days_left"] == 10.0, "库存 10 条只能算一次"


# ---------------------------------------------------------------- 级别与告警

def test_zero_stock_with_demand_is_starved(db) -> None:
    _acct(db)
    _link(db)
    _posts(db, 1, 14)
    assert _one(db)["level"] == "starved"


def test_tight_between_critical_and_warn(db) -> None:
    """库存 4 条、日均 1 条 ⇒ 4 天：在 2~5 之间 = 偏紧，不是断供。"""
    _acct(db)
    _link(db)
    for mid in range(1, 5):
        _mat(db, mid)
    _posts(db, 1, 14)
    assert _one(db)["level"] == "tight"


def test_no_posts_means_idle_not_alarm(db) -> None:
    """近 14 天一条没发时不报断供：瓶颈是号/门禁，不是料。

    ★ 这条防的是"假告警"—— 一个平台没号的时候天天报"素材断供"，
      人会去补料，而真正该做的是补号。
    """
    _acct(db)
    _link(db)
    _mat(db, 1)
    d = supply.check(db, _settings())
    assert d["items"][0]["level"] == "idle"
    assert active_alerts(db) == []


def test_alert_raised_then_resolved(db) -> None:
    """告警必须能撤：只报不撤，一周后一片红，连真的也没人看。"""
    _acct(db)
    _link(db)
    _mat(db, 1)
    _posts(db, 1, 14)

    d = supply.check(db, _settings())
    assert d["items"][0]["level"] == "starved"
    keys = [a.key for a in active_alerts(db) if a.kind == supply.KIND]
    assert keys == ["考研资料:zhihu"]

    for mid in range(2, 12):
        _mat(db, mid)          # 补到 11 条 ⇒ 11 天
    d2 = supply.check(db, _settings())
    assert d2["items"][0]["level"] == "ok"
    assert [a for a in active_alerts(db) if a.kind == supply.KIND] == [], \
        "补足了就要撤警"


def test_alert_key_is_domain_and_platform(db) -> None:
    """同一赛道两个平台各自独立：知乎够了、微博没了，必须只报微博那条。"""
    _acct(db, aid=1, platform="zhihu")
    _acct(db, aid=2, platform="weibo")
    _link(db)
    for mid in range(1, 11):
        _mat(db, mid, hint="zhihu")
    _posts(db, 1, 14)
    _posts(db, 2, 14, platform="weibo")

    supply.check(db, _settings())
    keys = sorted(a.key for a in active_alerts(db) if a.kind == supply.KIND)
    assert keys == ["考研资料:weibo"], f"实际 {keys}"


def test_disabled_account_is_not_a_consumer(db) -> None:
    """停用的号不产生需求 —— 否则停号之后水位永远显示"断供"。"""
    _acct(db, enabled=False)
    _link(db)
    _posts(db, 1, 14)
    assert supply.status(db, _settings())["items"] == []


# ---------------------------------------------------------------- 旁路信息

def test_unconsumed_domain_is_reported_separately(db) -> None:
    """库里有「影视」料但没有影视号 ⇒ 不算故障，但要显示（白采一场）。"""
    _acct(db, domain="考研资料")
    _link(db)
    _mat(db, 1, domain="考研资料")
    _mat(db, 2, domain="影视")
    _posts(db, 1, 7)

    d = supply.status(db, _settings())
    assert [i["domain"] for i in d["items"]] == ["考研资料"]
    assert "影视" in d["unused_domains"]


def test_overall_takes_the_worst_level(db) -> None:
    """整体档取最差的那一格：三个赛道两个充足、一个断供，整体就是断供。"""
    _acct(db, aid=1, platform="zhihu", domain="考研资料")
    _acct(db, aid=2, platform="weibo", domain="影视")
    _link(db)
    for mid in range(1, 11):
        _mat(db, mid, domain="考研资料")
    _posts(db, 1, 14)
    _posts(db, 2, 14, platform="weibo")

    d = supply.status(db, _settings())
    assert d["overall"] == "starved"
    assert d["items"][0]["domain"] == "影视", "最危险的排最前"
