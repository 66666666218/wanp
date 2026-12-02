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

    #: QQ 发帖账号池（**可选**）。
    #:
    #: 为 None 表示**单号模式** —— 投放层据此跳过一切轮换/冷却逻辑，
    #: 行为与加多账号之前逐字一致。多号时才由 `build_client` 装配。
    #:
    #: ⚠️ 类型是 `Any` 而不是 `QQAccountPool | None`：这里 import 它会让
    #: `channels` 包出现循环依赖，而本字段只是给上层透传用的。
    account_pool: Any = None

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
