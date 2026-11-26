"""进程内定时发表调度器 —— 到点把草稿「发表」或「群发」出去。

★★ 这是全项目唯一会**真正把内容发出去**的线程 ★★
    默认不启动：`WX_ALLOW_FREEPUBLISH=0` 时 `enabled()` 为假，lifespan 里
    `start()` 直接返回、线程根本不存在，功能等同不存在。

## 幂等（比"准时"重要得多）

  * 每条任务在浏览器点提交**之前**写 `clicked_at`；`clicked_at>0` 的任务
    **永不自动重试**，无论结果是 failed 还是 unknown。
  * `recover_stale()` 把崩溃遗留的 running 一律落 `unknown`（可能已发出去），
    绝不重排 —— 宁可少发一篇转人工，也不能同一篇发两遍。
  * 只有"没点过就失败"的任务才按 `PUBLISH_MAX_ATTEMPTS` 退避重试。

## 每条结果的去向

  `alerts` 表（站内告警中心）+ `audit_log`（谁在什么时候发了什么）+
  可选 webhook（飞书/ServerChan，复用 burst 的通道）。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from config.settings import settings
from core import db
from core.log import log as _log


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


def _run_one(row) -> dict[str, Any]:
    """执行一条定时发表。返回结构化结果（也写进库/alerts/audit）。"""
    from publishers import mp_publish, mp_store

    sid = int(row["id"])
    acct_id = int(row["account_id"] or 0)
    mode = str(row["mode"] or mp_publish.MODE_PUBLISH)
    appmsgid = str(row["appmsgid"] or "")
    title = str(row["title"] or "")

    def _on_before_click() -> None:
        # ★ 落库必须在这一刻完成：从这里之后"是否已发出"不再确定
        db.mark_schedule(sid, clicked=True)

    acct = mp_store.get(acct_id) if acct_id else mp_store.default()
    if acct is None:
        db.mark_schedule(sid, status="failed", last_error="没有可用的 mp 账号")
        _notify(f"定时发表失败: {title or appmsgid}",
                f"账号 id={acct_id} 不存在或没有登录态", level="err",
                key=f"publish:{sid}")
        return {"id": sid, "ok": False, "verdict": "failed",
                "error": "没有可用的 mp 账号"}

    html = ""
    if row["html_path"]:
        try:
            html = Path(row["html_path"]).read_text(encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            db.mark_schedule(sid, status="failed",
                             last_error=f"读不到成稿文件: {e}")
            return {"id": sid, "ok": False, "verdict": "failed",
                    "error": f"读不到成稿文件: {e}"}

    my_links: list[str] = []
    if row["task_id"]:
        try:
            t = db.task_by_id(int(row["task_id"]))
            if t is not None:
                my_links = db.my_links_of(t)
                title = title or str(t["new_title"] or t["src_title"] or "")
        except Exception:  # noqa: BLE001 - 任务行读不到不影响发表
            pass

    res = mp_publish.publish(
        acct, appmsgid, mode,
        expected_title=title, html=html,
        my_links=my_links,
        article_id=int(row["article_id"] or 0),
        notify=bool(row["notify"]),
        on_before_click=_on_before_click,
    )

    attempts = int(row["attempts"] or 0) + 1
    clicked_at = float(row["clicked_at"] or 0)
    if res.clicked and not clicked_at:
        # 兜底：on_before_click 回调万一没跑到（进程内异常），这里补一次，
        # 保证"点过提交"这个事实一定落库，后续永不自动重试。
        db.mark_schedule(sid, clicked=True)
        clicked_at = time.time()
    detail = f"{res.verdict}/{res.step}: {res.error or res.raw or 'ok'}"
    if res.verdict == "sent":
        db.mark_schedule(sid, status="sent", attempts=attempts, sent=True,
                         result=(res.raw or "ok")[:2000], last_error="")
    elif res.verdict == "failed" and res.retryable and not clicked_at:
        # 只有"没点过提交"的失败才重试；退避 5 分钟 × 已尝试次数
        if attempts >= _max_attempts():
            db.mark_schedule(sid, status="failed", attempts=attempts,
                             last_error=detail, result=res.raw[:2000])
        else:
            backoff = 300 * attempts
            db.mark_schedule(sid, status="pending", attempts=attempts,
                             next_try_at=time.time() + backoff,
                             last_error=detail, result=res.raw[:2000])
    elif res.verdict == "failed":
        # 点过提交的失败：不再自动重试
        db.mark_schedule(sid, status="failed", attempts=attempts,
                         last_error=detail, result=res.raw[:2000])
    else:
        # unknown / blocked / dry_run：一律按未知处理，转人工
        db.mark_schedule(sid, status="unknown", attempts=attempts,
                         last_error=detail, result=res.raw[:2000])

    level = "info" if res.verdict == "sent" else "err"
    head = {"sent": "已发出", "failed": "未发出", "unknown": "结果未知",
            "blocked": "被拦截"}.get(res.verdict, res.verdict)
    _notify(
        f"定时发表{head}: {title or appmsgid}（{'群发' if mode == mp_publish.MODE_MASS else '发表'}）",
        f"账号 {acct.label} · {detail}" + (f"\n{res.hint}" if res.hint else ""),
        level=level, key=f"publish:{sid}",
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
                try:
                    results.append(_run_one(row))
                except Exception as exc:  # noqa: BLE001 - 单条失败不影响其他条
                    sid = int(row["id"])
                    db.mark_schedule(sid, status="unknown",
                                     last_error=f"{type(exc).__name__}: {exc}")
                    _notify(f"定时发表异常: 任务 {sid}",
                            f"{type(exc).__name__}: {exc}", level="err",
                            key=f"publish:{sid}")
                    results.append({"id": sid, "ok": False, "verdict": "unknown",
                                    "error": f"{type(exc).__name__}: {exc}"})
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
