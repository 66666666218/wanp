"""通道层：腾讯频道能力的统一入口。

    transport=mcp  →  MCPClient（纯协议，主）
    transport=cli  →  CLIClient（子进程，降级）
"""

from __future__ import annotations

from qqdrive.channels.base import BaseChannelClient
from qqdrive.channels.cli_client import CLIClient
from qqdrive.channels.mcp_client import MCPClient
from qqdrive.channels.qq_accounts import QQAccountPool, RotatingTokenProvider
from qqdrive.channels.token import build_token_provider
from qqdrive.core.config import ChannelConfig


def build_client(cfg: ChannelConfig) -> BaseChannelClient:
    """按配置构造通道客户端。

    **多 QQ 号**时把 token 来源换成 `RotatingTokenProvider` —— 其余代码
    一行都不用改，因为 `MCPClient` 本来就是每次调用才 `await get()` 取 token。

    ⚠️ 单号（或没配账号文件）时**必须**走原来的 `build_token_provider`：
    那时轮换与冷却全都无意义，介入只会把行为改坏。
    """
    transport = (cfg.transport or "mcp").lower()
    if transport == "cli":
        return CLIClient(cfg)
    if transport == "mcp":
        pool = QQAccountPool.load(cfg.qq_accounts_file, cfg.qq_accounts_state)
        if pool is None:
            return MCPClient(cfg, build_token_provider(cfg))
        client = MCPClient(cfg, RotatingTokenProvider(pool))
        client.account_pool = pool
        return client
    raise ValueError(f"未知的 CHANNEL_TRANSPORT: {cfg.transport!r}（应为 mcp 或 cli）")


__all__ = ["BaseChannelClient", "MCPClient", "CLIClient", "build_client"]
