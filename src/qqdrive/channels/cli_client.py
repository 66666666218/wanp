"""CLI 子进程通道（降级路径）。

当纯协议在某个命令上受阻时回退到此实现；两者共用同一份上层业务逻辑。

Windows 注意（官方文档明确）：
    * 优先用平台二进制或 `.cmd`，**不要**用 `.ps1`（执行策略会拦截，导致无交互环境永久卡死）；
    * 参数用 stdin JSON 传递，避免 shell 转义与命令行长度问题；
    * 子进程必须设超时并强制结束。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from qqdrive.channels.actions import get_action
from qqdrive.channels.base import BaseChannelClient
from qqdrive.channels.ratelimit import TokenBucket, sleep_backoff
from qqdrive.core.config import ChannelConfig
from qqdrive.core.errors import (
    AuthError,
    RateLimitError,
    TransportError,
    classify_ret_code,
)


class CLIClient(BaseChannelClient):
    """通过 tencent-channel-cli 子进程调用。"""

    name = "cli"

    def __init__(self, cfg: ChannelConfig, *, bucket: TokenBucket | None = None) -> None:
        self._cfg = cfg
        self._bin = cfg.resolve_cli_bin()
        self._bucket = bucket or TokenBucket(cfg.qps)

    async def call(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        act = get_action(action)
        payload = json.dumps(act.resolve(arguments), ensure_ascii=False)

        try:
            return await self._run(act.domain, act.name, payload)
        except RateLimitError as exc:
            if not self._cfg.retry_on_153:
                raise
            await sleep_backoff(exc.retry_after_s)
            return await self._run(act.domain, act.name, payload)

    async def _run(self, domain: str, action: str, stdin_json: str) -> dict[str, Any]:
        await self._bucket.acquire()

        argv = [self._bin, domain, action, "--json"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, FileNotFoundError) as exc:
            raise TransportError(f"无法启动 CLI ({self._bin}): {exc}") from exc

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin_json.encode("utf-8")),
                timeout=self._cfg.http_timeout_s,
            )
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise TransportError(f"CLI 调用超时: {action}") from exc

        text = (stdout or b"").decode("utf-8", "replace").strip()
        err_text = (stderr or b"").decode("utf-8", "replace").strip()

        start = text.find("{")
        if start < 0:
            raise TransportError(
                f"CLI 未返回 JSON (action={action}, rc={proc.returncode}): "
                f"{(text or err_text)[:200]}"
            )

        try:
            body = json.loads(text[start:])
        except ValueError as exc:
            raise TransportError(f"CLI 输出解析失败: {text[:200]}") from exc

        return _unwrap_envelope(body, action)

    async def aclose(self) -> None:
        return None


def _unwrap_envelope(body: dict[str, Any], action: str) -> dict[str, Any]:
    """剥离 CLI 的 {success, data} / {success, error} 包装。"""
    if body.get("success"):
        return body.get("data") or {}

    err = body.get("error") or {}
    err_type = str(err.get("type") or "")
    message = str(err.get("message") or err.get("hint") or "").strip()

    if err_type == "auth" or "未登录" in message:
        raise AuthError(message or "未登录，请执行 tencent-channel-cli login")

    # CLI 把 retCode 揉进 message 时尽量识别
    for code in ("153", "8011", "20047", "20006", "130000"):
        if f"retCode={code}" in message or f"retCode {code}" in message:
            exc = classify_ret_code(code, message)
            if isinstance(exc, RateLimitError):
                exc.retry_after_s = _cfg_retry_hint()
            raise exc

    raise TransportError(f"CLI 调用失败 (action={action}): {message or err}")


def _cfg_retry_hint() -> int:
    from qqdrive.core.config import ChannelConfig

    return ChannelConfig().retry_153_sleep_s
