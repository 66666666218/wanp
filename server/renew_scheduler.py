"""进程内自动续期调度器。

为什么需要它：CLI 的 `mpkeepalive` 只能靠外部 Windows 任务计划调用；
桌面安装版不能要求用户自己配计划任务，否则"自动续期"在软件里是断的。

行为：
- 默认关闭；桌面端 Electron 启动后端时设 `GZH_AUTO_RENEW=1`；
- 每 `GZH_RENEW_INTERVAL_MIN` 分钟跑一轮（默认 60），启动后延迟
  `GZH_RENEW_START_DELAY` 秒（默认 60）；
- 只处理 enabled 且 renew_owner=self 的号；`mp_renew.renew` 自己会做
  每日一次/未到期/退避/无指纹拒绝，所以高频调用不会乱 switch；
- 单进程单线程；与扫码任务的浏览器锁无冲突（续期走 HTTP）。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from publishers import mp_renew, mp_store


def _env_flag(name: str, default: str = "0") -> bool:
    raw = os.getenv(name)
    if raw is None:
        try:
            from config.settings import settings

            if name == "GZH_AUTO_RENEW":
                return bool(settings.auto_renew)
        except Exception:  # noqa: BLE001
            pass
        raw = default
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        try:
            from config.settings import settings

            raw = str(getattr(settings, {
                "GZH_RENEW_INTERVAL_MIN": "renew_interval_min",
                "GZH_RENEW_START_DELAY": "renew_start_delay",
            }.get(name, ""), default))
        except Exception:  # noqa: BLE001
            raw = default
    try:
        value = int(raw or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


class RenewScheduler:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._started_at = 0.0
        self._last_run = 0.0
        self._last_finished = 0.0
        self._last_results: list[dict[str, Any]] = []
        self._last_error = ""
        self._interval_min = _env_int("GZH_RENEW_INTERVAL_MIN", 60, 5, 24 * 60)

    # ---------------------------------------------------------------- 状态
    def enabled(self) -> bool:
        return _env_flag("GZH_AUTO_RENEW")

    def status(self) -> dict[str, Any]:
        next_run = 0.0
        if self._last_finished:
            next_run = self._last_finished + self._interval_min * 60
        elif self._started_at:
            next_run = self._started_at + _env_int("GZH_RENEW_START_DELAY", 60, 0, 3600)
        return {
            "enabled": self.enabled(),
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "running": self._running,
            "interval_min": self._interval_min,
            "started_at": self._started_at,
            "last_run": self._last_run,
            "last_finished": self._last_finished,
            "next_run": next_run,
            "last_error": self._last_error,
            "last_results": list(self._last_results),
            "note": (
                "自动续期已开启：按检查间隔逐号判断，已续/未到期/退避中的号会跳过。"
                if self.enabled() else
                "自动续期未开启（GZH_AUTO_RENEW=0）；桌面版默认开启。"
            ),
        }

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> bool:
        if not self.enabled() or (self._thread and self._thread.is_alive()):
            return False
        delay = _env_int("GZH_RENEW_START_DELAY", 60, 0, 3600)
        self._stop.clear()
        self._started_at = time.time()
        self._thread = threading.Thread(target=self._loop, args=(delay,),
                                        name="gzh-renew", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)
        self._thread = None

    def _loop(self, delay: int) -> None:
        if delay and self._stop.wait(delay):
            return
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001 - 调度线程不能死
                self._last_error = f"{type(exc).__name__}: {exc}"
            if self._stop.wait(self._interval_min * 60):
                return

    # ---------------------------------------------------------------- 执行
    def run_once(self) -> dict[str, Any]:
        """同步跑一轮；已经在跑时直接返回 skipped。"""
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "skipped": "already_running", "results": []}
        self._running = True
        started = time.time()
        self._last_run = started
        results: list[dict[str, Any]] = []
        try:
            accts = [a for a in mp_store.list_enabled()
                     if (a.renew_owner or "self") != "haoxu"]
            for acct in accts:
                try:
                    res = mp_renew.renew(acct)
                    mp_renew.save_if_changed(acct, res)
                    results.append({
                        "account_id": int(acct.id),
                        "label": acct.label,
                        "ok": bool(res.ok),
                        "reason": res.reason,
                        "text": res.text,
                        "switched": bool(res.switched),
                        "days_left": res.login_days_left,
                    })
                except Exception as exc:  # noqa: BLE001 - 单号失败不影响其他号
                    results.append({
                        "account_id": int(acct.id), "label": acct.label,
                        "ok": False, "reason": "exception",
                        "text": f"{type(exc).__name__}: {exc}",
                        "switched": False, "days_left": None,
                    })
            if not accts:
                self._last_results = []
                return {"ok": True, "accounts": 0, "success": 0, "failed": 0,
                        "results": [], "started_at": started,
                        "duration_ms": int((time.time() - started) * 1000)}
            self._last_error = ""
            summary = {
                "ok": not any(not r["ok"] and r["reason"] not in
                              ("backoff", "not_due", "already_renewed_today", "busy")
                              for r in results),
                "accounts": len(results),
                "success": sum(1 for r in results if r["ok"]),
                "failed": sum(1 for r in results if not r["ok"]),
                "results": results,
                "started_at": started,
                "duration_ms": int((time.time() - started) * 1000),
            }
            self._last_results = results
            return summary
        finally:
            self._last_finished = time.time()
            self._running = False
            self._lock.release()


scheduler = RenewScheduler()
