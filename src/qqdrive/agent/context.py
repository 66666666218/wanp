"""Agent 运行时上下文：把依赖显式注入工具，工具不认识全局状态。"""

from __future__ import annotations

from dataclasses import dataclass

from qqdrive.channels.base import BaseChannelClient
from qqdrive.core.config import AppConfig
from qqdrive.services.collector import Collector
from qqdrive.services.resolver import Resolver
from qqdrive.store.repository import Store


@dataclass(slots=True)
class AgentContext:
    """一次 Agent 运行所需的全部依赖。"""

    config: AppConfig
    store: Store
    client: BaseChannelClient
    collector: Collector
    resolver: Resolver
    #: 本次运行的调用预算（工具调用次数），由 Agent 扣减
    budget: int = 200
    #: 运行轨迹（供审计与调试）
    trace: list[dict] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.trace is None:
            self.trace = []

    def record(self, step: dict) -> None:
        self.trace.append(step)

    def spend(self, cost: int = 1) -> None:
        self.budget -= cost
