"""Token 提供者。

只负责「读到 Token」，不负责登录。登录交给官方 CLI：
    tencent-channel-cli login --json
    tencent-channel-cli login poll-token --json

来源优先级（可配置）：
    1. 环境变量（推荐用于 CI/容器）
    2. 本地文件（~/.qqcli/.env 的 KEY=VALUE 格式）
    3. none —— 不提供 Token，此时必须使用 CLI 传输（由 CLI 自己管理鉴权）

注意：Token 等同账号权限。严禁写入日志、返回给前端或提交进仓库。
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod

from qqdrive.core.config import ChannelConfig
from qqdrive.core.errors import AuthError


class TokenProvider(ABC):
    """Token 提供者契约。"""

    @abstractmethod
    async def get(self) -> str:
        """返回当前 Token；读不到时抛 AuthError。"""

    async def invalidate(self) -> None:
        """标记当前 Token 失效，下次 get() 应重新读取。"""
        return None


class EnvTokenProvider(TokenProvider):
    """从环境变量读取。"""

    def __init__(self, var: str = "QQDRIVE_TOKEN") -> None:
        self._var = var

    async def get(self) -> str:
        token = (os.environ.get(self._var) or "").strip()
        if not token:
            raise AuthError(f"环境变量 {self._var} 未设置")
        return token


class FileTokenProvider(TokenProvider):
    """从 .env 风格的文件读取 KEY=VALUE。"""

    def __init__(self, path: str, keys: tuple[str, ...] = ("TOKEN", "ACCESS_TOKEN", "QQDRIVE_TOKEN")) -> None:
        self._path = path
        self._keys = keys

    async def get(self) -> str:
        if not os.path.exists(self._path):
            raise AuthError(
                f"Token 文件不存在: {self._path}；"
                "请先执行 `tencent-channel-cli login` 或改用 CHANNEL_TRANSPORT=cli"
            )
        with open(self._path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                if key.strip().upper() in self._keys:
                    return value.strip().strip('"').strip("'")
        raise AuthError(f"在 {self._path} 中未找到 Token 字段（尝试过: {', '.join(self._keys)}）")


class NullTokenProvider(TokenProvider):
    """不提供 Token —— 仅适用于 CLI 传输。"""

    async def get(self) -> str:
        raise AuthError("未配置 Token；请使用 CHANNEL_TRANSPORT=cli，或设置 TOKEN_SOURCE")


def build_token_provider(cfg: ChannelConfig) -> TokenProvider:
    """按配置构造 Token 提供者。"""
    source = (cfg.token_source or "file").lower()
    if source == "env":
        return EnvTokenProvider(cfg.token_env_var)
    if source == "file":
        return FileTokenProvider(str(cfg.token_file))
    return NullTokenProvider()
