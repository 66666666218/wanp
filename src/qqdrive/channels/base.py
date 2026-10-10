"""通道层的统一契约。

纯协议（MCP）与 CLI 子进程是同一接口的两个实现，上层业务不感知差异。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class BaseChannelClient(ABC):
    """腾讯频道通道客户端。"""

    #: 通道名，用于日志与健康检查
    name: str = "base"

    @abstractmethod
    async def call(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """调用一个频道能力。

        Args:
            action: kebab-case 命令名，如 "get-guild-feeds"。
            arguments: **snake_case** 参数，如 {"guild_id": "123", "get_type": 2}。

        Returns:
            业务数据（已剥离 success/error 或 JSON-RPC 包装）。

        Raises:
            AuthError: Token 失效（retCode 8011）。
            RateLimitError: 触发限流（retCode 153）。
            ChannelError: 其他业务错误。
            TransportError: 网络/解析失败。
        """
        raise NotImplementedError

    async def aclose(self) -> None:
        """释放资源（HTTP 连接池 / 子进程句柄）。"""
        return None
