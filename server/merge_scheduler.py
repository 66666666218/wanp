"""进程内「每日多图文合并」调度器 —— 到点把各号当天的稿子合成一条并排定时。

★★ 这个线程会**建草稿并删除原单篇草稿**，所以默认不启动 ★★
    `PUBLISH_AUTO_MERGE=0`（默认）或 `WX_ALLOW_FREEPUBLISH=0` 时 `enabled()` 为假，
    lifespan 里 `start()` 直接返回，功能等同不存在。删原稿不可逆，不能默认开。

## 它只做"合并 + 排定时"，不负责"发"

到点发表仍由 `server/publish_scheduler.py` 完成：合并时建一条 `due_at` 为
`PUBLISH_SEND_AT`（默认 08:00）的 `publish_schedules` 行，到点自然被
`claim_due()` 抢到。两件事分开，各自的幂等逻辑不会互相污染。

## 幂等

  * `merge_batches` 的 `UNIQUE(account_id, merge_date)` —— 同号同日只合一次；
  * `run_once()` 每轮先查今天的批次，已存在就跳过该号；
  * 合并失败也落一条 `status='failed'` 的批次，**当天不再自动重试**
    （避免每 5 分钟刷一次多图文草稿）。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from config.settings import settings
from core import db
from core.log import log as _log


def _merge_mode() -> str:
    mode = str(getattr(settings, "publish_merge_mode", "publish") or "").strip().lower()
    return "mass" if mode == "mass" else "publish"


def _enabled() -> bool:
    """总开关。自动合并 + 允许发表；群发模式还要允许群发。"""
    if not (bool(getattr(settings, "publish_auto_merge", False))
            and bool(getattr(settings, "wx_allow_freepublish", False))):
        return False
    return _merge_mode() != "mass" or bool(getattr(settings, "publish_allow_mass", False))


def _scan_sec() -> int:
    try:
        return max(60, int(getattr(settings, "publish_merge_scan_sec", 300) or 300))
    except (TypeError, ValueError):
        return 300


def _untagged_accounts() -> list[dict[str, Any]]:
    """已启用但没打「全自动发表」标签的号 —— 它们**不会**进自动合并/养号流程。

    ★ 新号扫码接入后标签默认是空的：用户以为"接进来就会自动发"，实际被
      合并/养号的自标签过滤静默跳过。状态里单列出来，前端据此引导一键加标。
      `publish_auto_tag` 为空（=不过滤）时返回空列表。
    """
    tag = str(getattr(settings, "publish_auto_tag", "") or "").strip()
    if not tag:
        return []
    try:
        from publishers import mp_store

        return [
            {"id": a.id, "name": a.name or a.label, "tags": a.tags or ""}
            for a in mp_store.list_enabled()
            if tag not in (a.tags or "")
        ]
    except Exception as e:  # noqa: BLE001 - 老库/未迁移时不让状态接口失败
        _log(f"  ! 读取账号标签失败: {type(e).__name__}: {e}")
        return []


def _window_days() -> int:
    """候选稿回看天数（`PUBLISH_MERGE_WINDOW_DAYS`，默认 14）。

    ★ 2026-11-30 用户口径 3 → 14 天。原先三处 `getattr(..., 3) or 3`
      各自带一个硬编码兜底，改默认值会漏掉某一处、调度器仍按 3 天选稿；
      收敛到一个函数，以后只改这一个地方。
    """
    try:
        return max(1, int(getattr(settings, "publish_merge_window_days", 14) or 14))
    except (TypeError, ValueError):
        return 14


def _parse_hhmm(text: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        hh, mm = (int(x) for x in str(text or "").strip().split(":", 1))
    except (TypeError, ValueError):
        return default
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return default
    return hh, mm


def merge_at() -> tuple[int, int]:
    return _parse_hhmm(getattr(settings, "publish_merge_at", "07:30"), (7, 30))


def send_at() -> tuple[int, int]:
    return _parse_hhmm(getattr(settings, "publish_send_at", "08:00"), (8, 0))


def _today_at(hhmm: tuple[int, int]) -> float:
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday,
                        hhmm[0], hhmm[1], 0, 0, 0, -1))


def _notify(title: str, detail: str, *, level: str = "info",
            key: str = "") -> None:
    """站内告警 + webhook。任何一步失败都只记日志，绝不影响调度。"""
    try:
        from core import alerts

        alerts.sync([{
            "dedupe_key": key or f"merge:{int(time.time())}",
            "level": level, "kind": "merge", "title": title,
            "detail": detail, "account_id": 0, "proxy_id": 0,
        }])
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 合并告警写入失败: {type(e).__name__}: {e}")
    try:
        from pipeline import burst

        burst._post_webhook(f"【每日合并】{title}\n{detail}")
    except Exception:  # noqa: BLE001 - 没配 webhook/通道异常都忽略
        pass


def _audit(batch_account: int, action: str, detail: str) -> None:
    try:
        from core import team

        team.audit("scheduler", action, f"merge_account:{batch_account}", detail)
    except Exception:  # noqa: BLE001
        pass


class MergeScheduler:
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

    # ---------------------------------------------------------------- 状态
    def enabled(self) -> bool:
        return _enabled()

    def status(self) -> dict[str, Any]:
        try:
            stats = db.merge_stats()
        except Exception as e:  # noqa: BLE001 - 老库未迁移时给空概况
            stats = {"error": f"{type(e).__name__}: {e}"}
        mh, mm = merge_at()
        sh, sm = send_at()
        return {
            "enabled": self.enabled(),
            "untagged_accounts": _untagged_accounts(),
            "auto_merge": bool(getattr(settings, "publish_auto_merge", False)),
            "allow_freepublish": bool(getattr(settings, "wx_allow_freepublish", False)),
            "allow_mass": bool(getattr(settings, "publish_allow_mass", False)),
            "mode": _merge_mode(),
            "merge_at": f"{mh:02d}:{mm:02d}",
            "send_at": f"{sh:02d}:{sm:02d}",
            "merge_max": int(getattr(settings, "publish_merge_max", 8) or 8),
            "merge_window_days": _window_days(),
            "notify_first": bool(getattr(settings, "publish_notify_first", True)),
            "scan_sec": _scan_sec(),
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "running": self._running,
            "started_at": self._started_at,
            "last_run": self._last_run,
            "last_finished": self._last_finished,
            "last_error": self._last_error,
            "last_results": list(self._last_results),
            "stats": stats,
            "note": (
                "每日自动合并已开启：到点把各号未合并的成稿合成一条多图文，"
                f"按「{'群发' if _merge_mode() == 'mass' else '发表'}」排定时。"
                if self.enabled() else
                "每日自动合并未开启（需 PUBLISH_AUTO_MERGE=1、"
                "WX_ALLOW_FREEPUBLISH=1；群发模式还需 PUBLISH_ALLOW_MASS=1）：线程不运行。"
            ),
        }

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> bool:
        if not self.enabled() or (self._thread and self._thread.is_alive()):
            return False
        self._stop.clear()
        self._started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="gzh-merge",
                                        daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001 - 调度线程不能死
                self._last_error = f"{type(exc).__name__}: {exc}"
            if self._stop.wait(_scan_sec()):
                return

    # ---------------------------------------------------------------- 执行
    def run_once(self, limit: int | None = None) -> dict[str, Any]:
        """同步跑一轮：到点了吗 → 每个号合一条 → 记录。"""
        if not self.enabled():
            return {"ok": True, "skipped": "disabled", "results": []}
        started = time.time()
        if started < _today_at(merge_at()):
            return {"ok": True, "skipped": "not_yet", "results": [],
                    "merge_at": getattr(settings, "publish_merge_at", "07:30")}
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "skipped": "already_running", "results": []}

        from publishers import mp_merge

        self._running = True
        self._last_run = started
        results: list[dict[str, Any]] = []
        try:
            day = mp_merge.local_today()
            per_account = int(limit if limit is not None
                              else (getattr(settings, "publish_merge_max", 8) or 8))
            due = mp_merge.send_due_of_today()
            for r in mp_merge.merge_all(
                    limit=per_account, due_at=due,
                    notify=bool(getattr(settings, "publish_notify_first", True)),
                    window_days=_window_days()):
                d = r.as_dict()
                d["date"] = day
                results.append(d)
                if r.status == "skipped":
                    continue
                level = "info" if r.ok else "err"
                _notify(
                    f"每日合并{'完成' if r.ok else '失败'}: {r.account_name or r.account_id}",
                    r.message + (f"\n{'；'.join(r.errors)}" if r.errors else ""),
                    level=level, key=f"merge:{r.account_id}:{day}")
                _audit(r.account_id, f"merge_{r.status}", r.message)
            self._last_results = results
            self._last_error = ""
            return {
                "ok": True, "results": results, "date": day,
                "started_at": started,
                "duration_ms": int((time.time() - started) * 1000),
            }
        finally:
            self._last_finished = time.time()
            self._running = False
            self._lock.release()


scheduler = MergeScheduler()
