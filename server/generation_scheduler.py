"""进程内「每日出稿」调度器 —— 到点把当天候选洗成稿并（可选）投进草稿箱。

★ 为什么需要它（用户 2026-12-01 口径「客户端要能完成闭环，不借助 AI」）：
  出稿原先只有 CLI 路径（`python main.py cron --once --all-accounts --push`，
  靠 Windows 计划任务 `gzhzdfw-sampling` 06:00 拉起）。安装版把 `server.main`
  打成 exe 后没有 CLI，也没有任何进程内出稿线程 —— 客户端每天必须人工点一次
  「按方案出稿」，否则下游的每日合并/定时发表/养号单发全都无稿可发。
  这里补一个进程内线程，让「出稿 → 投草稿 → 合并 → 发表」在客户端内闭环。

## 闸门

  * `GENERATION_AUTO=1`（默认）且能拿到出稿能力（卡密有效或开发模式）才启动；
    安装版由 Electron 显式设置 `GENERATION_AUTO=1`，仓库开发库默认关
    （`desktop/main.js` 的 dev 分支显式设 0），避免动仓库数据。
  * 到达 `GENERATION_AT`（默认 06:00）后每天只跑一轮
    （`generation_done_today()` 按本地日查重，进程重启不会重复出稿）；
  * 每轮走 `pipeline.scheduler.run_round`，参数取 `AUTO_LIMIT` /
    `AUTO_VARIANTS` / `AUTO_PUSH`，账号取 `--all-accounts` 语义（全部启用号
    按轮转顺序），与 CLI `cron --once --all-accounts --push` 同一实现；
  * `pipeline.scheduler.acquire_lock()` 保证 CLI 常驻 cron 与本线程不会同时跑。

## 与其它调度器的关系

  只负责"出稿/投草稿"，不发表、不合并、不建 publish_schedules 之外的任何东西。
  每日合并（`server/merge_scheduler.py`）与养号单发（`server/nurture_publish_scheduler.py`）
  各自独立到点，出稿在 06:00、合并 07:30、群发 08:00、养号 09:00，时间上不撞。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from config.settings import settings
from core.log import log as _log


def _enabled() -> bool:
    """总开关。默认开；仓库开发环境由 Electron 显式设 0。"""
    return bool(getattr(settings, "generation_auto", True))


def _scan_sec() -> int:
    try:
        return max(60, int(getattr(settings, "generation_scan_sec", 300) or 300))
    except (TypeError, ValueError):
        return 300


def _parse_hhmm(text: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        hh, mm = (int(x) for x in str(text or "").strip().split(":", 1))
    except (TypeError, ValueError):
        return default
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return default
    return hh, mm


def generation_at() -> tuple[int, int]:
    return _parse_hhmm(getattr(settings, "generation_at", "06:00"), (6, 0))


def _today_at(hhmm: tuple[int, int]) -> float:
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday,
                        hhmm[0], hhmm[1], 0, 0, 0, -1))


def _last_run_day() -> str:
    """上次跑完的本地日（`YYYY-MM-DD`）。空 = 从未跑过。"""
    try:
        from core import db

        return db.generation_last_day()
    except Exception:  # noqa: BLE001 - 老库未迁移时按「没跑过」处理
        return ""


def _notify(title: str, detail: str, *, level: str = "info", key: str = "") -> None:
    try:
        from core import alerts

        alerts.sync([{
            "dedupe_key": key or f"generation:{int(time.time())}",
            "level": level, "kind": "rewrite", "title": title,
            "detail": detail, "account_id": 0, "proxy_id": 0,
        }])
    except Exception as e:  # noqa: BLE001 - 告警失败不影响出稿
        _log(f"  ! 出稿告警写入失败: {type(e).__name__}: {e}")
    try:
        from pipeline import burst

        burst._post_webhook(f"【每日出稿】{title}\n{detail}")
    except Exception:  # noqa: BLE001 - 没配 webhook/通道异常都忽略
        pass


class GenerationScheduler:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._started_at = 0.0
        self._last_run = 0.0
        self._last_finished = 0.0
        self._last_result: dict[str, Any] = {}
        self._last_error = ""

    # ---------------------------------------------------------------- 状态
    def enabled(self) -> bool:
        return _enabled()

    def status(self) -> dict[str, Any]:
        hh, mm = generation_at()
        return {
            "enabled": self.enabled(),
            "generation_at": f"{hh:02d}:{mm:02d}",
            "push": bool(getattr(settings, "auto_push", False)),
            "limit": int(getattr(settings, "auto_limit", 3) or 3),
            "variants": int(getattr(settings, "auto_variants", 3) or 3),
            "all_accounts": True,
            "last_day": _last_run_day(),
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "running": self._running,
            "started_at": self._started_at,
            "last_run": self._last_run,
            "last_finished": self._last_finished,
            "last_error": self._last_error,
            "last_result": dict(self._last_result),
            "note": (
                f"每日出稿已开启：到 {hh:02d}:{mm:02d} 后按决策洗稿"
                f"（每天一轮、每号最多 {int(getattr(settings, 'auto_limit', 3) or 3)} 篇），"
                f"自动投草稿={'开' if getattr(settings, 'auto_push', False) else '关'}。"
                if self.enabled() else
                "每日出稿未开启（GENERATION_AUTO=0）：线程不运行，需在网页手动出稿。"
            ),
        }

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> bool:
        if not self.enabled() or (self._thread and self._thread.is_alive()):
            return False
        self._stop.clear()
        self._started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="gzh-generation",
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
    def run_once(self, *, force: bool = False) -> dict[str, Any]:
        """同步跑一轮：到点了吗 → 今天跑过吗 → 拿调度锁 → 每号一轮出稿。"""
        if not self.enabled():
            return {"ok": True, "skipped": "disabled", "results": []}
        started = time.time()
        if not force and started < _today_at(generation_at()):
            return {"ok": True, "skipped": "not_yet", "results": [],
                    "generation_at": getattr(settings, "generation_at", "06:00")}
        day = time.strftime("%Y-%m-%d", time.localtime(started))
        if not force and _last_run_day() == day:
            return {"ok": True, "skipped": "done_today", "day": day, "results": []}
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "skipped": "already_running", "results": []}

        from pipeline import scheduler as pipe_scheduler

        self._running = True
        self._last_run = started
        try:
            if not pipe_scheduler.acquire_lock():
                # CLI 常驻 cron 正在跑 —— 出稿让路，不记当日完成，等它跑完再说。
                return {"ok": False, "skipped": "cli_lock", "day": day, "results": []}
            try:
                # 每日一次的前置步骤（记忆重建 / 号续同步 / 阅读与互动导入），
                # 与 CLI cmd_cron 同一顺序；任何一步失败都只记日志。
                _prep_once()

                from pipeline.scheduler import rotation_targets

                targets = rotation_targets(True, 0)
                limit = int(getattr(settings, "auto_limit", 3) or 3)
                variants = int(getattr(settings, "auto_variants", 3) or 3)
                push = bool(getattr(settings, "auto_push", False))
                results: list[dict[str, Any]] = []
                tasks = 0
                for aid in targets:
                    try:
                        n = pipe_scheduler.run_round(
                            days=2, limit=limit, variants=variants,
                            push=push, agent=True, account_id=aid)
                        tasks += int(n or 0)
                        results.append({"account_id": aid, "tasks": int(n or 0),
                                        "ok": True})
                    except Exception as e:  # noqa: BLE001 - 单号炸了不能拖垮其它号
                        results.append({"account_id": aid, "tasks": 0,
                                        "ok": False, "error": f"{type(e).__name__}: {e}"})
                        _log(f"  ! 出稿 号 {aid} 本轮异常: {type(e).__name__}: {e}")
                from core import db

                db.set_generation_last_day(day)
                self._last_result = {"day": day, "targets": len(targets),
                                     "tasks": tasks, "push": push,
                                     "results": results}
                self._last_error = ""
                if targets:
                    _notify(
                        f"每日出稿完成：{tasks} 篇"
                        + ("（已投草稿）" if push else "（未投草稿）"),
                        f"{len(targets)} 个号 · 每号上限 {limit} 篇 × {variants} 版",
                        level="info" if tasks else "warn",
                        key=f"generation:{day}",
                    )
                else:
                    _notify("每日出稿跳过", "没有可用的账号（先扫码接入）",
                            level="warn", key=f"generation:{day}")
                return {"ok": True, "day": day, **self._last_result}
            finally:
                pipe_scheduler.release_lock()
        finally:
            self._last_finished = time.time()
            self._running = False
            self._lock.release()


def _sync_haoxu_accounts() -> int:
    """出稿前把号续托管号的 cookie 同步成最新（同一语义封装到 `main.py`）。

    ★ 委托 `main._sync_haoxu_accounts`，避免两套实现漂移；模块导入没有
      顶层副作用（测试里广泛 `import main as cli`）。
    """
    try:
        import main as cli_main

        return int(cli_main._sync_haoxu_accounts() or 0)
    except Exception as e:  # noqa: BLE001 - 同步失败不能拖垮出稿
        _log(f"  ! 出稿前号续凭证同步跳过: {type(e).__name__}: {e}")
        return 0


def _prep_once() -> None:
    """每日一次的前置步骤（与 CLI `cmd_cron` 顺序一致）。全部容错。"""
    try:
        from pipeline import memory

        memory.maybe_rebuild()
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 出稿记忆重建跳过: {type(e).__name__}: {e}")
    try:
        n = _sync_haoxu_accounts()
        if n:
            _log(f"  · 出稿前号续凭证已同步: {n} 个号")
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 出稿前号续凭证同步跳过: {type(e).__name__}: {e}")
    imported_rows: dict[int, list[dict]] = {}
    try:
        from publishers import mp_stats

        if getattr(settings, "mp_stats_import", True):
            res = mp_stats.maybe_import(days=getattr(settings, "mp_stats_days", 30))
            if res:
                imported_rows = res.get("rows") or {}
                _log(f"  · 阅读数据已导入: {res['articles']} 篇 "
                     f"(匹配 {res['matched']} / 历史 {res['history']})")
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 阅读数据导入跳过: {type(e).__name__}: {e}")
    try:
        from publishers import mp_stats

        if getattr(settings, "mp_stats_interactions", True):
            res = mp_stats.maybe_interactions(
                days=getattr(settings, "mp_interactions_days", 3),
                limit=getattr(settings, "mp_interactions_limit", 0),
                rows_by_acct=imported_rows)
            if res:
                _log(f"  · 互动数据已补采: {res['saved']} 篇（{res['accounts']} 个号）")
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 互动数据补采跳过: {type(e).__name__}: {e}")


scheduler = GenerationScheduler()
