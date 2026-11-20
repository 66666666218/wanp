"""进程内云端卡密心跳调度器。

- 只在 `LICENSE_ENFORCE=1` 或 `LLM_VIA_LICENSE_SERVER=1` 时启动；
- 每 `LICENSE_HEARTBEAT_MIN` 分钟调一次 license_server /heartbeat；
- 失败只记日志，不阻塞业务；真正的拦截在敏感接口与 LLM 代理。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from config.settings import settings
from core import cloud_license
from core.log import log as _log


class CloudLicenseScheduler:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_reason = ""
        self._last_ok = 0.0
        self._last_try = 0.0

    def enabled(self) -> bool:
        return bool(settings.license_enforce or settings.llm_via_license_server)

    def start(self) -> None:
        if not self.enabled() or self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gzh-cloud-license",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def run_once(self) -> dict[str, Any]:
        self._last_try = time.time()
        try:
            st = cloud_license.heartbeat()
        except cloud_license.CloudLicenseError as exc:
            reason = str(exc)
            if reason != self._last_reason:
                _log(f"  ! 云端卡密心跳失败: {reason}")
                self._last_reason = reason
            return {"ok": False, "reason": reason}
        if not st.valid:
            # ★ 不能在无效分支更新 _last_ok —— 它表示"最后一次**成功**心跳",
            #   服务端明确说卡密过期/吊销时联网是通的, 但授权已经不是成功状态。
            if st.reason != self._last_reason:
                _log(f"  ! 云端卡密不可用: {st.reason}")
                self._last_reason = st.reason
            return {"ok": False, "reason": st.reason}
        self._last_ok = time.time()
        if self._last_reason:
            _log("  ✓ 云端卡密已恢复")
            self._last_reason = ""
        return {"ok": True, "expires_at": st.expires_at, "days_left": st.days_left}

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled(),
            "running": bool(self._thread and self._thread.is_alive()),
            "last_try": self._last_try,
            "last_ok": self._last_ok,
            "last_error": self._last_reason,
            "interval_min": settings.license_heartbeat_min,
        }

    def _loop(self) -> None:
        # 启动后先等 15 秒，避免和 UI 首次激活抢网络
        if self._stop.wait(15):
            return
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(max(60, settings.license_heartbeat_min * 60))


scheduler = CloudLicenseScheduler()
