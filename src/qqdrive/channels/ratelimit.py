"""限流与退避。

平台限流不透明（实测 retCode 153），因此：
    * 本地加一层令牌桶，主动限速；
    * 命中 153 时按官方建议退避后重试一次。
"""

from __future__ import annotations

import asyncio
import time


class TokenBucket:
    """异步令牌桶。

    用法：
        bucket = TokenBucket(qps=1.0)
        await bucket.acquire()
    """

    def __init__(self, qps: float, *, burst: int = 1) -> None:
        if qps <= 0:
            raise ValueError("qps 必须为正数")
        self._rate = qps
        self._capacity = max(1, burst)
        self._tokens = float(self._capacity)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._updated
        if elapsed <= 0:
            return
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._updated = now

    async def acquire(self) -> None:
        """获取一个令牌，不足时等待。"""
        while True:
            async with self._lock:
                self._refill()
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                deficit = 1.0 - self._tokens
                wait = deficit / self._rate
            await asyncio.sleep(wait)


async def sleep_backoff(seconds: float) -> None:
    """限流退避。抽成函数便于测试时打桩。"""
    await asyncio.sleep(max(0.0, seconds))
