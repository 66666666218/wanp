"""进程内定时发表调度器 —— 到点把草稿「发表」或「群发」出去。

★★ 这是全项目唯一会**真正把内容发出去**的线程 ★★
    默认不启动：`WX_ALLOW_FREEPUBLISH=0` 时 `enabled()` 为假，lifespan 里
    `start()` 直接返回、线程根本不存在，功能等同不存在。

## 幂等（比"准时"重要得多）

  * 每条任务在浏览器点提交**之前**写 `clicked_at`；`clicked_at>0` 的任务
    **永不自动重试**，无论结果是 failed 还是 unknown。
  * `recover_stale()` 把崩溃遗留的 running 一律落 `unknown`（可能已发出去），
    绝不重排 —— 宁可少发一篇转人工，也不能同一篇发两遍。
  * 只有未点击且可重试的失败才退避；逐篇审查拦截不自动重试。

## 每条结果的去向

  `alerts` 表（站内告警中心）+ `audit_log`（谁在什么时候发了什么）+
  可选 webhook（飞书/ServerChan，复用 burst 的通道）。
"""
from __future__ import annotations

import threading
import time
from sqlite3 import Error as DatabaseError
from sqlite3 import Row
from typing import TYPE_CHECKING, Any, Literal

from config.settings import settings
from core import db
from core.log import log as _log

if TYPE_CHECKING:
    from publishers.mp_publish import PublishResult


def _enabled() -> bool:
    """总开关。能力不存在时线程不启动（测试里的 TestClient 会真启 lifespan）。"""
    return bool(getattr(settings, "wx_allow_freepublish", False))


def _scan_sec() -> int:
    try:
        return max(15, int(getattr(settings, "publish_scan_sec", 60) or 60))
    except (TypeError, ValueError):
        return 60


def _max_attempts() -> int:
    try:
        return max(1, int(getattr(settings, "publish_max_attempts", 3) or 3))
    except (TypeError, ValueError):
        return 3


def _notify(title: str, detail: str, *, level: str = "warn",
            key: str = "") -> None:
    """站内告警 + webhook。任何一步失败都只记日志，绝不影响调度。"""
    try:
        from core import alerts

        alerts.sync([{
            "dedupe_key": key or f"publish:{int(time.time())}",
            "level": level, "kind": "publish", "title": title,
            "detail": detail, "account_id": 0, "proxy_id": 0,
        }])
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 发表告警写入失败: {type(e).__name__}: {e}")
    try:
        from pipeline import burst

        burst._post_webhook(f"【定时发表】{title}\n{detail}")
    except Exception:  # noqa: BLE001 - 没配 webhook/通道异常都忽略
        pass


def _audit(schedule_id: int, action: str, detail: str) -> None:
    try:
        from core import team

        team.audit("scheduler", action, f"publish_schedule:{schedule_id}", detail)
    except Exception:  # noqa: BLE001
        pass


class ScheduleUnavailable(RuntimeError):
    def __init__(self, reason: Literal["missing", "conflict", "storage"], message: str) -> None:
        super().__init__(message)
        self.reason = reason


def run_now(schedule_id: int) -> dict[str, Any]:
    """网页和 CLI 的立即执行共用抢占；只有领取方才能进入浏览器流程。"""
    if not _enabled():
        raise ScheduleUnavailable("conflict", "自动发表未开启（WX_ALLOW_FREEPUBLISH=0）")
    try:
        row = db.claim_schedule_now(schedule_id)
        if row is None:
            current = db.get_schedule(schedule_id)
            if current is None:
                raise ScheduleUnavailable("missing", "任务不存在")
            if current["clicked_at"]:
                raise ScheduleUnavailable("conflict", "任务已标记提交，不能重复执行")
            if current["status"] not in ("pending", "failed"):
                raise ScheduleUnavailable("conflict", f"任务当前是 {current['status']}，不能重复执行")
            raise ScheduleUnavailable("conflict", "任务领取冲突，请刷新状态；同号同稿不能同时执行")
    except (DatabaseError, OSError):
        raise ScheduleUnavailable("storage", "无法领取定时发表任务") from None
    return _run_one(row)


def _publish_claim(row: Row) -> tuple[PublishResult, str]:
    from publishers import mp_publish, mp_store

    acct_id = int(row["account_id"])
    acct = mp_store.get(acct_id) if acct_id else mp_store.default()
    if acct is None:
        return (mp_publish.PublishResult(verdict="failed", step="账号", error="没有可用的 mp 账号"),
                f"id={acct_id}")

    def _on_before_click(sources: tuple[db.DraftSource | None, ...]) -> None:
        if not db.record_schedule_click(
                row, sources=tuple(src for src in sources if src is not None)):
            raise RuntimeError("租约已失效、本篇来源已变化或任务已有提交标记")

    res = mp_publish.publish(
        acct, row["appmsgid"], row["mode"] or mp_publish.MODE_PUBLISH,
        expected_title=row["title"] or "", task_id=int(row["task_id"] or 0), schedule_id=row["id"],
        confirm_mass=bool(row["confirm_mass"]), notify=bool(row["notify"]),
        on_before_click=_on_before_click,
    )
    return res, acct.label


def _run_one(row: Row) -> dict[str, Any]:
    """执行已领取的任务；收尾也必须持有同一有效租约。"""
    from publishers.mp_publish import MODE_MASS, MODE_PUBLISH, PublishResult

    sid, acct_id, appmsgid = row["id"], row["account_id"], row["appmsgid"]
    mode, title = row["mode"] or MODE_PUBLISH, row["title"] or ""
    try:
        res, label = _publish_claim(row)
    except Exception:  # noqa: BLE001 - 异常含义不明时不重试，不暴露请求详情
        label = f"id={acct_id}"
        res = PublishResult(verdict="unknown", step="执行", error="发表流程异常，请到公众号后台核对")

    attempts = int(row["attempts"])
    retry_at = (time.time() + 300 * attempts
                if res.verdict == "failed" and res.retryable and attempts < _max_attempts() else 0)
    detail = f"{res.verdict}/{res.step}: {res.error or res.raw or 'ok'}"
    try:
        saved = db.finish_schedule(
            row, verdict=res.verdict, clicked=res.clicked, retry_at=retry_at,
            last_error="" if res.verdict == "sent" else detail,
            result=res.raw or ("ok" if res.verdict == "sent" else ""))
    except (DatabaseError, OSError):
        saved = False
    if not saved:
        res = PublishResult(verdict="unknown", step="任务状态",
                            error="任务租约已失效或结果无法落库，请到公众号后台核对，不要直接重发")
        detail = f"{res.verdict}/{res.step}: {res.error}"

    head = {"sent": "已发出", "failed": "未发出", "unknown": "结果未知",
            "blocked": "被拦截"}.get(res.verdict, res.verdict)
    _notify(
        f"定时发表{head}: {title or appmsgid}（{'群发' if mode == MODE_MASS else '发表'}）",
        f"账号 {label} · {detail}" + (f"\n{res.hint}" if res.hint else ""),
        level="info" if res.verdict == "sent" else "err", key=f"publish:{sid}",
    )
    _audit(sid, f"publish_{res.verdict}",
           f"account={acct_id} appmsgid={appmsgid} mode={mode} " + detail)
    return {"id": sid, "ok": res.ok, "verdict": res.verdict,
            "step": res.step, "error": res.error, "mode": mode,
            "account_id": acct_id, "title": title}


class PublishScheduler:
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
            stats = db.publish_stats()
        except Exception as e:  # noqa: BLE001 - 老库未迁移时给空概况
            stats = {"error": f"{type(e).__name__}: {e}"}
        return {
            "enabled": self.enabled(),
            "allow_freepublish": bool(getattr(settings, "wx_allow_freepublish", False)),
            "allow_mass": bool(getattr(settings, "publish_allow_mass", False)),
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "running": self._running,
            "scan_sec": _scan_sec(),
            "max_attempts": _max_attempts(),
            "started_at": self._started_at,
            "last_run": self._last_run,
            "last_finished": self._last_finished,
            "last_error": self._last_error,
            "last_results": list(self._last_results),
            "stats": stats,
            "note": (
                "定时发表已开启：只执行在网页/CLI 里显式建过的任务。"
                if self.enabled() else
                "定时发表未开启（WX_ALLOW_FREEPUBLISH=0）：调度线程不运行。"
            ),
        }

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> bool:
        if not self.enabled() or (self._thread and self._thread.is_alive()):
            return False
        self._stop.clear()
        self._started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="gzh-publish",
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
    def run_once(self, limit: int = 5) -> dict[str, Any]:
        """同步跑一轮：回收陈旧 → 抢到点 → 逐条执行。"""
        if not self.enabled():
            return {"ok": True, "skipped": "disabled", "results": []}
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "skipped": "already_running", "results": []}
        self._running = True
        started = time.time()
        self._last_run = started
        results: list[dict[str, Any]] = []
        try:
            stale = db.recover_stale()
            if stale:
                _log(f"  ! 定时发表: 回收 {stale} 条中断任务(已落 unknown, 需人工核对)")
                _notify("定时发表中断恢复",
                        f"{stale} 条任务在发表过程中被中断，已标为「结果未知」。"
                        f"请到公众号后台核对是否已发出，不要直接重发。",
                        level="err", key=f"publish:stale:{int(started)}")
            for row in db.claim_due(limit=limit):
                results.append(_run_one(row))
            self._last_results = results
            self._last_error = ""
            return {
                "ok": True, "results": results,
                "stale": stale, "started_at": started,
                "duration_ms": int((time.time() - started) * 1000),
            }
        finally:
            self._last_finished = time.time()
            self._running = False
            self._lock.release()


scheduler = PublishScheduler()
