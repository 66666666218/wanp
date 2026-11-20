"""出口隔离硬约束：多个在用号共用本机 IP 时拒绝出稿。

## 为什么要这一层

同一个本机出口跑多个公众号，是平台判定"同一人批量操作"最直接的证据之一。
`core/alerts.py` 早就对每个无代理号发过 `acct:<id>:no_proxy` 的 **warn** 告警，
但它只是运营建议 —— 号照发，告警挂在那儿没人看。

2026-11-20 封号复盘：号 3（测试号）被封，而当时 5 个在用号（1/2/4/6/8）
全部走本机 IP。告警一条不缺，但没有一处代码因为它停下来。所以这一层把
"多号共用本机 IP"从提示升级成可配置的**硬闸**。

## 判定口径

  * 只看**在用号**（`enabled=1`）—— 停用号不投递，谈不上关联。
  * `proxy` 为空 = 走本机出口（与 `mp_session._apply_identity` 的实际行为一致：
    账号级 proxy 为空时才回落到全局 `MP_PROXY`，全局也空就是本机直连）。
  * 只有在**同时 ≥2 个在用号**都走本机出口时才触发。
    单号独享本机 IP 不拦 —— 本机自用一个号是完全正常的使用方式，
    拦掉它等于让单号用户完全无法出稿。
  * 显式豁免（`EGRESS_ALLOW_ACCOUNTS`）与 `force` 放行优先于拦截。

## 配置

  EGRESS_GUARD=off|warn|block   默认 warn
      off  = 完全不检查
      warn = 只在日志里说明，不阻断（保持历史行为，避免一上线就停掉现有号）
      block= 拒绝出稿/投放
  EGRESS_ALLOW_ACCOUNTS=1,2,4   显式放行的号（例如还没配代理但必须先发）
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from config.settings import settings
from publishers import mp_store
from publishers.mp_session import MPAccount


def _enabled_accounts(accounts: Iterable[MPAccount] | None = None) -> list[MPAccount]:
    rows = list(accounts if accounts is not None else mp_store.list_enabled())
    return [a for a in rows if a.enabled]


def local_ip_accounts(accounts: Iterable[MPAccount] | None = None) -> list[int]:
    """在用号里走本机出口（proxy 为空）的号 id 列表。"""
    return [int(a.id) for a in _enabled_accounts(accounts) if not (a.proxy or "").strip()]


def guard(account_id: int | None, *, force: bool = False,
          accounts: Iterable[MPAccount] | None = None) -> tuple[bool, str]:
    """判断这个号能不能出稿。返回 (是否放行, 原因)。

    原因在放行时也可能非空 —— warn 档要靠它打日志。
    """
    mode = str(getattr(settings, "egress_guard", "warn") or "warn").strip().lower()
    if mode == "off":
        return True, ""
    if force:
        return True, ""

    aid = int(account_id or 0)
    if aid <= 0:
        return True, ""
    allow = set(getattr(settings, "egress_allow_accounts", []) or [])
    if aid in allow:
        return True, ""

    rows = _enabled_accounts(accounts)
    me = next((a for a in rows if int(a.id) == aid), None)
    if me is None:
        # 不在 mp 账号表里（官方 API 号 / 已停用）—— 不适用本规则
        return True, ""
    if (me.proxy or "").strip():
        return True, ""   # 已绑定独立代理

    peers = [int(a.id) for a in rows
             if int(a.id) != aid and not (a.proxy or "").strip()]
    if not peers:
        return True, ""   # 单号独享本机 IP，正常

    why = (f"号{aid} 与 号{'/'.join(str(p) for p in peers[:5])} "
           f"共用本机 IP（{len(peers) + 1} 个在用号无独立代理）；"
           f"多号同出口容易被关联。给它分配独立代理后再发: "
           f"python main.py mpproxy assign --account {aid} --proxy-id <id>"
           f"（或设 EGRESS_ALLOW_ACCOUNTS={aid} 显式放行）")
    if mode == "block":
        return False, why
    return True, why