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
    client = build_client(cfg.channel)

    signer = None
    if need_sign_service and cfg.sign.enabled:
        signer = QuarkSignClient(host=cfg.sign.host, port=cfg.sign.port,
                                 token=cfg.sign.token, timeout=cfg.sign.timeout_s)

    # 放行集合 = 环境白名单 ∪ 台账里发成功过的频道。
    # ⚠️ 护栏本身**仍然 fail-closed**（空集合拒绝一切），这里只是把第二个来源并进来 ——
    #    「每天发新的频道」靠的就是这一句：新频道发成功一次就自动进了下一轮的白名单，
    #    不需要人去改 .env。（台账见 store.publish_target）
    guard = PublishGuard(allowed_guilds=cfg.publish.allowed_set | store.allowed_guild_ids(),
                         daily_limit_per_target=cfg.publish.daily_limit)
    return Application(
        config=cfg,
        store=store,
        client=client,
        collector=Collector(store, client),
        resolver=Resolver(store, signer),
        publisher=Publisher(store, client, guard,
                            max_attempts_per_target=cfg.publish.max_attempts_per_target),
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
