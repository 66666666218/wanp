"""可插拔 LLM。

**默认不依赖任何模型**：`NullLLM` 让 Agent 走确定性 pipeline，
保证没有 API key 也能跑出完整结论（且结论可复现）。
需要语义归纳（如"归纳标题套路"）时再接入真实模型。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class LLMDecision:
    """LLM 的一步决策：要么调工具，要么给最终答案。"""

    tool: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    final: str | None = None
    thought: str = ""


class LLMProvider(ABC):
    """LLM 提供者契约。"""

    @abstractmethod
    async def decide(self, *, goal: str, history: list[dict[str, Any]],
                     tools: list[dict[str, Any]]) -> LLMDecision:
        """给定目标、历史与可用工具，决定下一步。"""


class NullLLM(LLMProvider):
    """不接模型的默认实现 —— 永远结束循环，让 Agent 退回 pipeline。"""

    async def decide(self, *, goal: str, history: list[dict[str, Any]],
                     tools: list[dict[str, Any]]) -> LLMDecision:
        return LLMDecision(final="（未配置 LLM，已按确定性流程执行）")
