"""在后台线程里跑一轮 daily，并把日志按行喂给看板。

为什么不让 Web 请求直接 await：一轮要跑 10~40 分钟（采集有 30s/条 的间隔），
HTTP 早就超时了；而且用户要能**边跑边看日志**。
所以：单个后台线程 + `asyncio.run` + 一个内存环形缓冲。

⚠️ `DailyRunner` 的日志回调是**同步调用**，它在事件循环线程里执行 ——
所以缓冲必须加锁，`_emit` 里绝不能做任何 await。
"""

from __future__ import annotations

import asyncio
import threading
import time
import traceback
from typing import Any

#: 内存里最多留多少行（一轮大约几百行，2000 行够回看）
_MAX_LINES = 2000


class RoundRunner:
    """同一时刻只允许跑一轮（计划任务那边也是 `IgnoreNew`，口径一致）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._lines: list[str] = []
        self._started_at = 0.0
        self._finished_at = 0.0
        self._report: dict[str, Any] = {}
        self._error = ""
        self._seq = 0            # 每次运行 +1，前端用它判断"这是不是新的一轮"
        self._opts: dict[str, Any] = {}

    # ---------- 状态 ----------

    def status(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            lines = self._lines[since:] if since >= 0 else list(self._lines)
            return {
                "running": self._running,
                "seq": self._seq,
                "lines": lines,
                "next": len(self._lines),
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "elapsed": int((self._finished_at or time.time()) - self._started_at)
                if self._started_at else 0,
                "report": self._report,
                "error": self._error,
                "opts": self._opts,
            }

    def running(self) -> bool:
        """在跑吗（给"补入频道要不要等"这类互斥判断用，别为此拉一遍全量状态）。"""
        with self._lock:
            return self._running

    def _emit(self, line: str) -> None:
        with self._lock:
            self._lines.append(str(line))
            if len(self._lines) > _MAX_LINES:
                del self._lines[:len(self._lines) - _MAX_LINES]
        # 顺手打到控制台，方便排查打包后的问题（--noconsole 时无人接收，无害）
        try:
            print(line, flush=True)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 启动 ----------

    def start(self, *, dry_run: bool = False, targets: int = 0,
              stages: set[str] | None = None) -> tuple[bool, str]:
        """返回 (是否启动成功, 说明)。已经在跑时**拒绝**而不是排队。"""
        with self._lock:
            if self._running:
                return False, "已经有一轮在跑了，等它结束"
            self._running = True
            self._lines = []
            self._started_at = time.time()
            self._finished_at = 0.0
            self._report = {}
            self._error = ""
            self._seq += 1
            self._opts = {"dry_run": dry_run, "targets": targets,
                          "stages": sorted(stages) if stages else []}

        t = threading.Thread(target=self._run, kwargs={
            "dry_run": dry_run, "targets": targets, "stages": stages,
        }, name="daily-round", daemon=True)
        t.start()
        mode = "演练（不发帖）" if dry_run else "真跑"
        self._emit(f"===== 手动触发一轮 · {mode} =====")
        return True, "已启动"

    # ---------- 干活 ----------

    def _run(self, *, dry_run: bool, targets: int, stages: set[str] | None) -> None:
        try:
            asyncio.run(self._go(dry_run=dry_run, targets=targets, stages=stages))
        except Exception as exc:  # noqa: BLE001 —— 任何炸法都要落到看板上
            self._error = f"{type(exc).__name__}: {exc}"
            self._emit(f"⛔ 本轮异常终止：{self._error}")
            try:
                self._emit(traceback.format_exc(limit=6))
            except Exception:  # noqa: BLE001
                pass
        finally:
            with self._lock:
                self._running = False
                self._finished_at = time.time()

    async def _go(self, *, dry_run: bool, targets: int,
                  stages: set[str] | None) -> None:
        from qqdrive.app import build_app
        from qqdrive.services.daily import DailyRunner

        app = build_app(need_sign_service=True)
        try:
            runner = DailyRunner(app, dry_run=dry_run, log=self._emit,
                                 rollout_targets=targets)
            rep = await runner.run(stages=stages)
            with self._lock:
                self._report = rep.as_dict()
            # ⚠️ **不能**直接 `write_report(rep, report_dir)`：它是按天单文件
            #    （`data/daily/YYYY-MM-DD.md`），手动补跑会把计划任务那一轮的
            #    日报**覆盖掉**（实测踩过：一次只跑 `retire` 的演练，
            #    把 09:00 那轮的正式日报冲成了"只退役了 9 个"）。
            #    手动的一律写进 `manual/`，互不干扰。
            try:
                path = self._write_manual_report(rep, app.config.daily.report_dir)
                self._emit(f"[日报] {path}")
            except Exception as exc:  # noqa: BLE001
                self._emit(f"⚠️ 日报写盘失败：{type(exc).__name__}: {exc}")
            if rep.errors:
                self._emit(f"⚠️ 本轮有 {len(rep.errors)} 个阶段报错（明细见上）")
        finally:
            try:
                await app.client.aclose()
            except Exception:  # noqa: BLE001
                pass
            try:
                app.store.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _write_manual_report(report: Any, report_dir: str) -> str:
        """把手动那轮的日报写到 `manual/` 子目录，文件名带时分秒。"""
        from pathlib import Path

        d = Path(report_dir) / "manual"
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(report.started_at))
        p = d / f"{stamp}.md"
        p.write_text(report.render_markdown(), encoding="utf-8")
        return str(p)
