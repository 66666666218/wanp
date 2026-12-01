"""进程内「养号稿每日单发」调度器 —— 到点把各号草稿箱里的一篇养号稿发出去。

★ 用户 2026-11-30 口径："发完带链接的，然后再发一篇我们的养号稿"。
  养号稿原先只有"投放草稿箱"路径（`pipeline/nurture.push_backlog`），
  没有任何发表入口，导致 114 篇已投养号稿长期躺在各号草稿箱里。
  这里每天到 `NURTURE_PUBLISH_AT`（默认 09:00，晚于合并群发 08:00）后，
  给每个「全自动发表」号从草稿箱挑**一篇**养号稿排一条单发任务。

## 为什么是"排一条 publish_schedules"而不是自己发表

  真正的提交、点击标记、失败退避、告警都在 `server/publish_scheduler.py`。
  本调度器只负责"选哪一篇、建任务"，执行直接复用该调度器的领取逻辑，
  这样 `clicked_at` 幂等、崩溃回收、逐篇链接校验三件事只有一份实现。

## 闸门

  * `NURTURE_PUBLISH_ENABLED=1`（默认）+ `WX_ALLOW_FREEPUBLISH=1` 才启动；
  * 只碰带 `PUBLISH_AUTO_TAG`（默认「全自动发表」）标签的启用号，与合并同口径
    —— 需扫码组的号进自动流程会被平台扫码墙拦；
  * 每天每号最多一条（`db.nurture_scheduled_today` 按 due_at 的本地日查重）；
  * 养号稿零链接：`my_links_of()` 对负数 article_id 返回 None → 白名单为空
    → 正文里出现任何外链都会被逐篇链接校验拦下。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from config.settings import settings
from core import db
from core.log import log as _log


def _enabled() -> bool:
    """总开关：养号发表开关 + 允许自动发表（真正发出去的能力门）。"""
    return bool(getattr(settings, "nurture_publish_enabled", True)
                and getattr(settings, "wx_allow_freepublish", False))


def _scan_sec() -> int:
    try:
        return max(60, int(getattr(settings, "publish_scan_sec", 60) or 60))
    except (TypeError, ValueError):
        return 60


def _parse_hhmm(text: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        hh, mm = (int(x) for x in str(text or "").strip().split(":", 1))
    except (TypeError, ValueError):
        return default
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return default
    return hh, mm


def publish_at() -> tuple[int, int]:
    return _parse_hhmm(getattr(settings, "nurture_publish_at", "09:00"), (9, 0))


def _today_at(hhmm: tuple[int, int]) -> float:
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday,
                        hhmm[0], hhmm[1], 0, 0, 0, -1))


def targets() -> list[Any]:
    """要发的号：启用 + 带「全自动发表」标签（标签为空时不过滤）。"""
    from publishers import mp_store

    accts = list(mp_store.list_enabled())
    auto_tag = str(getattr(settings, "publish_auto_tag", "") or "").strip()
    if auto_tag:
        accts = [a for a in accts if auto_tag in (a.tags or "")]
    return accts


def _untagged_accounts() -> list[dict[str, Any]]:
    """启用但没打自动标签的号 —— 养号单发会跳过它们，状态里要点出来。

    ★ 与 `merge_scheduler._untagged_accounts()` 同口径；`publish_auto_tag`
      为空（=不过滤）时返回空列表。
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
    except Exception as e:  # noqa: BLE001 - 状态接口不能因读标签失败而 500
        _log(f"  ! 读取账号标签失败: {type(e).__name__}: {e}")
        return []


def _notify(title: str, detail: str, *, level: str = "info",
            key: str = "") -> None:
    try:
        from core import alerts

        alerts.sync([{
            "dedupe_key": key or f"nurture-publish:{int(time.time())}",
            "level": level, "kind": "publish", "title": title,
            "detail": detail, "account_id": 0, "proxy_id": 0,
        }])
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 养号发表告警写入失败: {type(e).__name__}: {e}")
    try:
        from pipeline import burst

        burst._post_webhook(f"【养号稿发表】{title}\n{detail}")
    except Exception:  # noqa: BLE001 - 没配 webhook/通道异常都忽略
        pass


def _audit(account_id: int, action: str, detail: str) -> None:
    try:
        from core import team

        team.audit("scheduler", action, f"nurture_account:{account_id}", detail)
    except Exception:  # noqa: BLE001
        pass


def _run_scheduled(pub_sched, sid: int, item: dict[str, Any]) -> None:
    """用主发表调度器执行刚建的单发任务；结果写回 item（不改调度器语义）。

    ★ 领取冲突/被主循环抢走不算错误：任务已落在定时表里，由它按到期执行。
    """
    try:
        res = pub_sched.run_now(sid)
    except pub_sched.ScheduleUnavailable:
        item.update(ok=None, verdict="queued",
                    message="已排入定时表，由发表调度器按到期执行")
        return
    item.update(
        ok=bool(res.get("ok")), verdict=str(res.get("verdict", "")),
        step=str(res.get("step", "")), error=str(res.get("error", "")),
    )


def _pick_nurture(account_id: int) -> tuple[int, str, str, str] | None:
    """该号今天该发哪篇养号稿 → (task_id, appmsgid, title, html_path)。

    当天已排过（不论结果）就返回 None —— 每天每号只发一条，失败留到明天。
    """
    if db.nurture_scheduled_today(account_id):
        return None
    rows = db.nurture_drafted(account_id, limit=1)
    if not rows:
        return None
    row = rows[0]
    appmsgid = db.parse_pushed(str(row["pushed_accounts"] or "")).get(account_id, "")
    title = str(row["new_title"] or row["src_title"] or "").strip()
    if not appmsgid or not title:
        return None
    return (int(row["id"]), appmsgid, title, str(row["html_path"] or ""))


class NurturePublishScheduler:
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
        hh, mm = publish_at()
        return {
            "enabled": self.enabled(),
            "nurture_publish_enabled": bool(
                getattr(settings, "nurture_publish_enabled", True)),
            "allow_freepublish": bool(
                getattr(settings, "wx_allow_freepublish", False)),
            "auto_tag": str(getattr(settings, "publish_auto_tag", "") or ""),
            "publish_at": f"{hh:02d}:{mm:02d}",
            "scan_sec": _scan_sec(),
            "untagged_accounts": _untagged_accounts(),
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "running": self._running,
            "started_at": self._started_at,
            "last_run": self._last_run,
            "last_finished": self._last_finished,
            "last_error": self._last_error,
            "last_results": list(self._last_results),
            "note": (
                f"养号稿每日单发已开启：{hh:02d}:{mm:02d} 后每个「"
                f"{str(getattr(settings, 'publish_auto_tag', '') or '启用')}」号"
                "从草稿箱挑一篇养号稿单发，每天每号最多一条。"
                if self.enabled() else
                "养号稿每日单发未开启（需 NURTURE_PUBLISH_ENABLED=1 且 "
                "WX_ALLOW_FREEPUBLISH=1）：线程不运行。"
            ),
        }

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> bool:
        if not self.enabled() or (self._thread and self._thread.is_alive()):
            return False
        self._stop.clear()
        self._started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="gzh-nurture-publish",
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
    def run_once(self, *, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
        """同步跑一轮：到点了吗 → 每个号挑一篇 → 建单发任务 → 立即驱动执行。"""
        if not self.enabled():
            return {"ok": True, "skipped": "disabled", "results": []}
        started = time.time()
        if not force and started < _today_at(publish_at()):
            return {"ok": True, "skipped": "not_yet", "results": [],
                    "publish_at": getattr(settings, "nurture_publish_at", "09:00")}
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "skipped": "already_running", "results": []}

        from server import publish_scheduler as pub_sched

        self._running = True
        self._last_run = started
        results: list[dict[str, Any]] = []
        try:
            for acct in targets():
                acct_id = int(acct.id or 0)
                picked = _pick_nurture(acct_id)
                if picked is None:
                    continue
                task_id, appmsgid, title, html_path = picked
                # ★ due_at 用「今天的时间点」而不是 now：主发表循环按 _DUE_SCHEDULE 抢
                #   到期任务；这里立即用 run_now 同步执行（忽略 due_at），把 due_at 留
                #   在当天是为了让 `nurture_scheduled_today` 的跨进程幂等按日生效。
                sid = db.create_schedule(
                    account_id=acct_id, appmsgid=appmsgid,
                    due_at=_today_at(publish_at()),
                    task_id=task_id, html_path=html_path, title=title,
                    mode="publish", notify=False, created_by="nurture_scheduler",
                )
                if not sid:
                    continue                # 同号同稿已有在途任务，交给它跑
                item: dict[str, Any] = {
                    "account_id": acct_id, "account_name": acct.name or "",
                    "schedule_id": sid, "task_id": task_id,
                    "appmsgid": appmsgid, "title": title,
                    "dry_run": bool(dry_run),
                }
                if dry_run:
                    # 演练也建了真实定时行，到点主循环会真的发出去 → 必须取消。
                    db.cancel_schedule(sid)
                    item.update(verdict="dry_run",
                                message="仅演练：已确认可排，未发表（定时行已取消）")
                    results.append(item)
                    continue
                # ★ 进程内用 run_now（claim_schedule_now 允许 pending/failed，忽略 due_at）：
                #   与主循环的 claim_due 抢同一行，谁先抢到谁执行，不会重复点击。
                #   进程崩溃则由 recover_stale 落 unknown —— 不重试，转人工。
                _run_scheduled(pub_sched, sid, item)
                results.append(item)
                level = "info" if item.get("ok") else "warn"
                _notify(
                    f"养号稿{('已发出' if item.get('ok') else '未发出')}: {title}",
                    f"账号 {acct.label or acct_id} · 草稿 {appmsgid} · "
                    f"{item.get('verdict')}/{item.get('step')}: "
                    f"{item.get('error') or item.get('message') or 'ok'}",
                    level=level,
                    key=f"nurture-publish:{acct_id}:{int(_today_at(publish_at()))}",
                )
                _audit(acct_id, f"nurture_publish_{item.get('verdict')}",
                       f"schedule={sid} appmsgid={appmsgid} title={title}")
            self._last_results = results
            self._last_error = ""
            return {
                "ok": True, "results": results,
                "started_at": started,
                "duration_ms": int((time.time() - started) * 1000),
            }
        finally:
            self._last_finished = time.time()
            self._running = False
            self._lock.release()


scheduler = NurturePublishScheduler()
