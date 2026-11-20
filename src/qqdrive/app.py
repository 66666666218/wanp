"""组装层（composition root）。

把配置、通道、存储、服务、Agent 一次性接好，供 CLI 与将来的 API 复用。
**依赖注入集中在这一个文件**，其他模块只声明需要什么，不自己去 new 全局对象。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from qqdrive.agent.agent import ChannelAgent
from qqdrive.agent.context import AgentContext
from qqdrive.channels import build_client
from qqdrive.channels.base import BaseChannelClient
from qqdrive.analyzer.kouling import QuarkSignClient
from qqdrive.core.config import AppConfig, load_config
from qqdrive.services.collector import Collector
from qqdrive.services.license import LicenseManager, build_from_config
from qqdrive.services.publisher import PublishGuard, Publisher
from qqdrive.services.resolver import Resolver
from qqdrive.store.repository import Store


@dataclass(slots=True)
class Application:
    """已装配好的应用。"""

    config: AppConfig
    store: Store
    client: BaseChannelClient
    collector: Collector
    resolver: Resolver
    publisher: Publisher
    #: 卡密授权；LICENSE_ENFORCE=0 时为 None（全放行）。
    license: LicenseManager | None = None

    def build_agent(self, *, budget: int = 200) -> ChannelAgent:
        ctx = AgentContext(config=self.config, store=self.store, client=self.client,
                           collector=self.collector, resolver=self.resolver,
                           budget=budget)
        return ChannelAgent(ctx)


def build_app(config: AppConfig | None = None, *,
              need_sign_service: bool = True) -> Application:
    """构造应用。

    Args:
        config: 配置；None 时从环境变量装载。
        need_sign_service: 是否装配口令解析的签名客户端。
            为 False 时口令解析会明确报"未配置"，而不会静默失败。
    """
    cfg = config or load_config()
    store = Store(cfg.store.db_path)
    # 给加这一列**之前**的发布记录补 `dedupe_key`（幂等，第二次起是空跑）。
    # 不补的话那批记录的"另一种写法"仍会被判成新资源再发一遍。
    try:
        store.backfill_dedupe_keys()
    except Exception:  # noqa: BLE001 - 回填失败不该让应用起不来
        pass
    client = build_client(cfg.channel)

    signer = None
    if need_sign_service and cfg.sign.enabled:
        signer = QuarkSignClient(host=cfg.sign.host, port=cfg.sign.port,
                                 token=cfg.sign.token, timeout=cfg.sign.timeout_s)

    # 放行集合 = 环境白名单 ∪ 台账里发成功过的频道 ∪ **当前已加入的频道**。
    #
    # 三个来源各自的含义：
    #   · `.env` 白名单  —— 手工钉死的底（防手滑发错地方）
    #   · 台账 state=ok  —— 发成功过、且没被存活率判死的版块
    #   · 已加入的频道    —— "加入即授权"：我们主动加入过（每天限 10 个）的频道，
    #                       就是打算投放的频道（需求方口径 2026-10-12）
    #
    # ⚠️ 第三条是**必须**的：没有它，`pick_targets` 从"已加入"里挑目标，
    #    而护栏只认前两条 —— 于是新加入的频道第一帖必被自家护栏挡回，
    #    "每天发新的频道"对真正的新频道从未生效（实测 18 个频道 / 130 个版块卡住）。
    #
    # ⚠️ 第三条用 `pool_channel_ids()` 而不是 `joined_guild_ids()`：
    #    后者是"任一账号在里面"的**事实**，前者才排掉 `join_source='sync'`
    #    那批 —— 多号之后云端列表里混着各账号的个人订阅（相亲交友群/编程技术群），
    #    那些从来没走过我方加入动作，不该算"加入即授权"
    #    （2026-10-17：今天 2 条 `当前暂无权限` 黑名单全是这么来的）。
    #
    # ⚠️ 护栏本身**仍然 fail-closed**：三个来源都空时拒绝一切。
    allowed = cfg.publish.allowed_set | store.allowed_guild_ids()
    if cfg.publish.trust_joined:
        allowed |= store.pool_channel_ids()
    # ⚠️ `count_used` 必须查库：进程内计数一退就清零，
    #    那样 `PUBLISH_DAILY_LIMIT` 只是"每轮上限"，
    #    一天跑 N 轮就会被静默放大 N 倍。
    guard = PublishGuard(allowed_guilds=allowed,
                         daily_limit_per_target=cfg.publish.daily_limit,
                         count_used=store.published_today)
    publisher = Publisher(store, client, guard,
                          max_attempts_per_target=cfg.publish.max_attempts_per_target)
    license_mgr = build_from_config(cfg)
    publisher.license = license_mgr   # 第二道闸：任何直连 publish 的路径都过授权
    return Application(
        config=cfg,
        store=store,
        client=client,
        collector=Collector(store, client),
        resolver=Resolver(store, signer),
        publisher=publisher,
        license=license_mgr,
    )


@contextmanager
def open_app(config: AppConfig | None = None, *,
             need_sign_service: bool = True) -> Iterator[Application]:
    """上下文管理器：退出时自动关闭存储与通道。"""
    import asyncio

    app = build_app(config, need_sign_service=need_sign_service)
    try:
        yield app
    finally:
        app.store.close()
        try:
            asyncio.get_event_loop().run_until_complete(app.client.aclose())
        except Exception:  # noqa: BLE001 —— 关闭失败不应影响主流程
            pass
