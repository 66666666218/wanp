"""纯协议 MCP 客户端（主通道）。

协议（2026-10-11 实测确认）：

请求:
    POST https://graph.qq.com/mcp_gateway/open_platform_agent_mcp/mcp
    Authorization: Bearer <token>
    {"jsonrpc":"2.0","id":1,"method":"tools/call",
     "params":{"name":"get_guild_feeds",
               "arguments":{"guildId":"627...","getType":2,"count":20,"sortOption":1}}}

响应:
    {"jsonrpc":"2.0","id":1,"result":{
        "_meta":{"AdditionalFields":{"retCode":0,"errMsg":"","outputFieldSchema":{...}}},
        "content":[{"type":"text","text":"..."}],
        "structuredContent":{...真实业务数据...}}}

要点:
    * MCP 工具名是 snake_case；arguments 的键是 **camelCase**（本类自动转换）。
    * 业务数据在 result.structuredContent —— 但服务端会「不透传」部分字段；
      要拿到被 CLI 丢弃的字段（如链接 href），需在 actions 层请求更完整的工具输出。
"""

from __future__ import annotations

import itertools
from typing import Any

import httpx

from qqdrive.channels.actions import get_action
from qqdrive.channels.base import BaseChannelClient
from qqdrive.channels.mcp_args import build_mcp_args, mcp_tool_name
from qqdrive.channels.ratelimit import TokenBucket, sleep_backoff
from qqdrive.channels.token import TokenProvider
from qqdrive.core.config import ChannelConfig
from qqdrive.core.errors import (
    RET_RATE_LIMITED,
    TransportError,
    classify_ret_code,
)


def to_camel_keys(value: Any) -> Any:
    """递归把 dict 的键从 snake_case 转成 camelCase（MCP arguments 要求）。"""
    if isinstance(value, dict):
        return {_camel(k): to_camel_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_camel_keys(v) for v in value]
    return value


def _camel(name: str) -> str:
    if "_" not in name:
        return name
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


class MCPClient(BaseChannelClient):
    """直连 MCP 网关的纯协议客户端。"""

    name = "mcp"

    def __init__(
        self,
        cfg: ChannelConfig,
        token_provider: TokenProvider,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = cfg
        self._token = token_provider
        self._bucket = TokenBucket(cfg.qps)
        self._ids = itertools.count(1)
        self._client = client or httpx.AsyncClient(
            timeout=cfg.http_timeout_s,
            headers={"Content-Type": "application/json"},
        )
        self._owns_client = client is None

    async def call(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call(action, arguments, token=None)

    async def call_as(self, token: str, action: str,
                      arguments: dict[str, Any]) -> dict[str, Any]:
        """用**指定账号**的 token 发一次请求。

        给"必须看全每个号的视角"的场景用 —— 目前只有
        `Prospector.sync_joined()`（云端「我加入的频道」是**按号**返回的，
        多号时拿单号列表做对账会把别的号的频道判成"已退出"）。

        ⚠️ **不推进轮换**：`RotatingTokenProvider.get()` 本来就不 rotate，
        这里又显式绕过了它，所以游标一点不动 —— 采集/发帖的用号节奏不受影响。
        """
        return await self._call(action, arguments, token=token)

    async def _call(self, action: str, arguments: dict[str, Any], *,
                    token: str | None) -> dict[str, Any]:
        act = get_action(action)
        arguments = act.resolve(arguments)
        payload = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": "tools/call",
            "params": {
                # 工具名与实参形状都由 `mcp_args` 统一决定（实测校准过）
                "name": mcp_tool_name(action),
                "arguments": build_mcp_args(action, arguments),
            },
        }
        try:
            return await self._post(payload, token=token)
        except Exception as exc:  # noqa: BLE001 —— 统一识别限流后重试一次
            from qqdrive.core.errors import RateLimitError

            if isinstance(exc, RateLimitError) and self._cfg.retry_on_153:
                await sleep_backoff(exc.retry_after_s)
                return await self._post(payload, token=token)
            raise

    async def _post(self, payload: dict[str, Any], *,
                    token: str | None = None) -> dict[str, Any]:
        await self._bucket.acquire()
        if not token:
            token = await self._token.get()

        try:
            resp = await self._client.post(
                self._cfg.mcp_endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError as exc:
            raise TransportError(f"MCP 请求失败: {exc}") from exc

        if resp.status_code in (401, 403):
            await self._token.invalidate()
            raise classify_ret_code("8011", f"网关返回 {resp.status_code}，疑似鉴权失效")

        try:
            body = resp.json()
        except ValueError as exc:
            raise TransportError(
                f"MCP 响应不是合法 JSON (http={resp.status_code}): {resp.text[:200]}"
            ) from exc

        return self._unwrap(body)

    @staticmethod
    def _unwrap(body: dict[str, Any]) -> dict[str, Any]:
        """剥离 JSON-RPC 包装，返回 structuredContent。"""
        if "error" in body:
            err = body["error"] or {}
            raise TransportError(f"MCP 协议错误: {err.get('message') or err}")

        result = body.get("result") or {}
        meta = (result.get("_meta") or {}).get("AdditionalFields") or {}
        ret_code = meta.get("retCode", 0)

        if str(ret_code) not in ("0", ""):
            raise classify_ret_code(ret_code, str(meta.get("errMsg") or ""))

        structured = result.get("structuredContent")
        if structured is None:
            # 极少数工具只回文本 content
            structured = {"_text": _text_of(result)}
        return structured

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _text_of(result: dict[str, Any]) -> str:
    parts = [c.get("text", "") for c in (result.get("content") or []) if isinstance(c, dict)]
    return "\n".join(parts)


__all__ = ["MCPClient", "to_camel_keys", "RET_RATE_LIMITED"]
