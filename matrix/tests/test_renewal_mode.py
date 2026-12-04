# -*- coding: utf-8 -*-
"""续费模式测试（2026-11-20）。

这条边界划错会双向出事：
- 划太松：改个日期就能进控制台（虽然拿不到业务能力，但也是不该给的口子）；
- 划太紧：客户过期后连买卡的地方都没有，只能找客服 —— 这次改动就是为了
  消掉这个死锁。

所以判定口径必须钉死：**"该付钱了"放行，"机器不对劲"直接退出**。
"""
from __future__ import annotations

import pytest

from app.infra import license as lic


@pytest.fixture()
def card(monkeypatch):
    """伪造本地授权缓存。所有字段都能单独覆盖。"""

    def _set(**kw):
        d = {"card_key": "k" * 20, "machine_code": "m",
             "expires_at": "2099-01-01 00:00:00", "sig": "s",
             "ts": "2026-01-01 00:00:00"}
        d.update(kw)
        monkeypatch.setattr(lic, "_load", lambda: d)
        return d

    return _set


@pytest.fixture(autouse=True)
def _restore_mode():
    """每个用例后都回到 full —— 这是模块级全局状态，漏了会污染后面的用例。"""
    yield
    lic.set_mode("full")


def test_mode_is_one_of_two():
    assert lic.current_mode() in ("full", "renewal")


def test_set_mode_rejects_unknown():
    """非法值不能悄悄生效：写错一个字母就变成 full，等于自己拆了闸。"""
    assert lic.set_mode("hacked") == "full"
    assert lic.current_mode() == "full"


def test_set_mode_roundtrip():
    assert lic.set_mode("renewal") == "renewal"
    assert lic.current_mode() == "renewal"
    assert lic.set_mode("full") == "full"
    assert lic.current_mode() == "full"


# ---------------------------------------------------------------- 该付钱了
def test_no_card_is_renewable(card):
    """未激活 = 第一次装机，正好要买卡。"""
    card(card_key="")
    assert lic._renewable("未激活(没有本地授权缓存)") is True


def test_expired_is_renewable(card):
    card(expires_at="2020-01-01 00:00:00")
    assert lic._renewable("卡密已过期") is True


def test_offline_grace_is_renewable(card):
    """有效期还在、只是太久没联网 —— 给入口让人自己点一下，别逼他找客服。"""
    card(expires_at="2099-01-01 00:00:00")
    assert lic._renewable("离线超过宽限期(72h),需要联网重新校验") is True


# ---------------------------------------------------------------- 机器不对劲
def test_tampered_is_not_renewable(card):
    """签名无效：这是在改缓存，不是来买卡的。"""
    card(expires_at="2099-01-01 00:00:00")
    assert lic._renewable("授权缓存被篡改(签名无效)") is False


def test_machine_mismatch_is_not_renewable(card):
    """缓存来自别的机器：把卡拷过来用，同样不是买卡。"""
    card(expires_at="2099-01-01 00:00:00")
    assert lic._renewable("机器码不匹配(缓存来自其他机器)") is False


def test_clock_rollback_is_not_renewable(card):
    card(expires_at="2099-01-01 00:00:00")
    assert lic._renewable("检测到系统时间异常(早于授权服务器校准时间)") is False


# ---------------------------------------------------------------- 装配
def test_renewal_app_mounts_only_base_and_buy():
    """续费模式下业务路由**不存在**，不是"存在但返 403"。"""
    lic.set_mode("renewal")
    from app.platform import create_app

    # ★ 用 openapi() 取路径:FastAPI 新版把 include_router 存成延迟展开的
    #   `_IncludedRouter`,直接遍历 `app.routes` 拿不到 .path。
    paths = set(create_app().openapi()["paths"])
    assert "/api/health" in paths
    assert "/api/license" in paths
    assert "/api/buy/plans" in paths
    assert "/api/buy/order" in paths
    # 业务:一个都不该在
    for gone in ("/api/dashboard", "/api/accounts", "/api/proxies",
                 "/api/pipeline/publish", "/api/tasks"):
        assert gone not in paths, f"续费模式不该挂载 {gone}"


def test_full_app_has_business_routes():
    """对照:full 模式必须照常全挂，否则这次拆分把正常路径拆坏了。"""
    lic.set_mode("full")
    from app.platform import create_app

    paths = set(create_app().openapi()["paths"])
    assert "/api/dashboard" in paths
    assert "/api/accounts" in paths
    assert "/api/buy/plans" in paths


def test_health_reports_mode():
    """/api/health 必须把模式说出来 —— 前端全靠它决定加载哪些面板。"""
    from app.api import base

    lic.set_mode("renewal")
    assert base.health()["mode"] == "renewal"
    lic.set_mode("full")
    assert base.health()["mode"] == "full"


# ---------------------------------------------------------------- guard 决策
@pytest.fixture()
def guarded(monkeypatch, tmp_path):
    """把 guard 的外部依赖全替掉，只留决策逻辑本身。

    `DEV_MARKER` 指到不存在的路径是必须的：开发机上若有 `data/.dev_mode`，
    guard 会走"自用放行"直接返回 full，测试就测了个寂寞。
    """
    monkeypatch.setattr(lic, "DEV_MARKER", tmp_path / ".dev_mode")
    monkeypatch.setattr(lic, "_server_url_safe", lambda st=None: (True, ""))
    monkeypatch.setattr(lic, "_check_injection", lambda: (True, ""))
    monkeypatch.setattr(lic, "verify_integrity", lambda: (True, ""))
    monkeypatch.setattr(lic, "start_heartbeat_thread", lambda: None)
    return monkeypatch


def test_guard_enters_renewal_when_expired(guarded, card):
    """★ 这次改动的核心：过期不再 sys.exit，而是起来进续费模式。"""
    card(expires_at="2020-01-01 00:00:00")
    guarded.setattr(lic, "check_local",
                    lambda st=None: (False, "授权已于 2020-01-01 00:00:00 过期"))
    guarded.setattr(lic, "heartbeat", lambda st=None: (False, "卡密已过期"))
    assert lic.guard() == "renewal"
    assert lic.current_mode() == "renewal"


def test_guard_enters_renewal_when_never_activated(guarded, card):
    """新客户第一次装机：没有卡密，需要能打开控制台买卡。"""
    card(card_key="")
    guarded.setattr(lic, "check_local",
                    lambda st=None: (False, "未激活(没有本地授权缓存)"))
    assert lic.guard() == "renewal"


def test_guard_still_exits_when_tampered(guarded, card):
    """篡改必须仍然一退了之 —— 续费模式不是给破解准备的后门。"""
    card(expires_at="2099-01-01 00:00:00")
    guarded.setattr(lic, "check_local",
                    lambda st=None: (False, "授权缓存被篡改(签名无效)"))
    guarded.setattr(lic, "heartbeat",
                    lambda st=None: (False, "授权缓存被篡改(签名无效)"))
    with pytest.raises(SystemExit) as ei:
        lic.guard()
    assert ei.value.code == 2
    assert lic.current_mode() == "full"      # 没被偷偷设成 renewal


def test_guard_returns_full_when_valid(guarded, card):
    card()
    guarded.setattr(lic, "check_local", lambda st=None: (True, ""))
    assert lic.guard() == "full"
    assert lic.current_mode() == "full"
