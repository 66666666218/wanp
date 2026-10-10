"""通道层：腾讯频道能力的统一入口。

    transport=mcp  →  MCPClient（纯协议，主）
    transport=cli  →  CLIClient（子进程，降级）
"""

from __future__ import annotations

from qqdrive.channels.base import BaseChannelClient
from qqdrive.channels.cli_client import CLIClient
from qqdrive.channels.mcp_client import MCPClient
from qqdrive.channels.token import build_token_provider
from qqdrive.core.config import ChannelConfig


def build_client(cfg: ChannelConfig) -> BaseChannelClient:
    """按配置构造通道客户端。"""
    transport = (cfg.transport or "mcp").lower()
    if transport == "cli":
        return CLIClient(cfg)
    if transport == "mcp":
        return MCPClient(cfg, build_token_provider(cfg))
    raise ValueError(f"未知的 CHANNEL_TRANSPORT: {cfg.transport!r}（应为 mcp 或 cli）")


__all__ = ["BaseChannelClient", "MCPClient", "CLIClient", "build_client"]
