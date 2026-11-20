"""出口隔离硬约束测试(全离线)。

需求: 把"本机 IP 多号共用"从软告警升级为可配置硬闸(方案 C)。
关键设计约束 —— **单号独享本机 IP 不能拦**, 否则本机自用会全线停摆。
"""
from __future__ import annotations

import pytest

from config.settings import settings
from pipeline import egress
from publishers.mp_session import MPAccount


def _acct(aid: int, proxy: str = "", enabled: bool = True) -> MPAccount:
    return MPAccount(id=aid, name=f"号{aid}", bizuin=f"b{aid}",
                     proxy=proxy, enabled=enabled)


@pytest.fixture(autouse=True)
def _clear_allow(monkeypatch):
    monkeypatch.setattr(settings, "egress_allow_accounts", [])


def test_two_local_ip_accounts_blocks_in_block_mode(monkeypatch):
    monkeypatch.setattr(settings, "egress_guard", "block")
    accts = [_acct(1), _acct(2)]
    ok, why = egress.guard(1, accounts=accts)
    assert not ok
    assert "共用本机 IP" in why
    assert "mpproxy assign" in why


def test_single_local_ip_account_allowed(monkeypatch):
    """本机自用一个号是正常用法, block 档下也不能拦。"""
    monkeypatch.setattr(settings, "egress_guard", "block")
    accts = [_acct(1)]
    ok, why = egress.guard(1, accounts=accts)
    assert ok and why == ""


def test_account_with_proxy_allowed_even_if_peer_on_local_ip(monkeypatch):
    monkeypatch.setattr(settings, "egress_guard", "block")
    accts = [_acct(1, proxy="socks5://h:1"), _acct(2), _acct(3)]
    ok, why = egress.guard(1, accounts=accts)
    assert ok and why == ""


def test_local_account_blocked_when_peer_has_proxy(monkeypatch):
    """另一个在用号有独立代理, 本机号仍与其他本机号冲突时才拦。"""
    monkeypatch.setattr(settings, "egress_guard", "block")
    accts = [_acct(1), _acct(2, proxy="socks5://h:1")]
    ok, _ = egress.guard(1, accounts=accts)
    assert ok, "只剩一个本机号时应放行"


def test_disabled_accounts_not_counted(monkeypatch):
    monkeypatch.setattr(settings, "egress_guard", "block")
    accts = [_acct(1), _acct(9, enabled=False)]
    ok, _ = egress.guard(1, accounts=accts)
    assert ok, "停用号不参与关联判定"


def test_warn_mode_allows_but_explains(monkeypatch):
    monkeypatch.setattr(settings, "egress_guard", "warn")
    accts = [_acct(1), _acct(2)]
    ok, why = egress.guard(1, accounts=accts)
    assert ok
    assert why, "warn 档要给原因, 调用方才能打日志"


def test_off_mode_skips_everything(monkeypatch):
    monkeypatch.setattr(settings, "egress_guard", "off")
    accts = [_acct(1), _acct(2)]
    ok, why = egress.guard(1, accounts=accts)
    assert ok and why == ""


def test_force_bypasses_block(monkeypatch):
    monkeypatch.setattr(settings, "egress_guard", "block")
    accts = [_acct(1), _acct(2)]
    ok, why = egress.guard(1, force=True, accounts=accts)
    assert ok and why == ""


def test_allow_list_bypasses_block(monkeypatch):
    monkeypatch.setattr(settings, "egress_guard", "block")
    monkeypatch.setattr(settings, "egress_allow_accounts", [1])
    accts = [_acct(1), _acct(2)]
    ok, _ = egress.guard(1, accounts=accts)
    assert ok


def test_unknown_account_not_applicable(monkeypatch):
    """不在 mp 账号表里的号(官方 API 号/已停用)不适用本规则。"""
    monkeypatch.setattr(settings, "egress_guard", "block")
    accts = [_acct(1), _acct(2)]
    ok, _ = egress.guard(99, accounts=accts)
    assert ok


def test_local_ip_accounts_listing(monkeypatch):
    accts = [_acct(1), _acct(2, proxy="socks5://h:1"), _acct(3),
             _acct(4, enabled=False)]
    assert egress.local_ip_accounts(accts) == [1, 3]
