"""轻量日志: 控制台照常输出, 同时落一份文件便于事后排查

目录: logs/YYYY-MM-DD.log

★ 另外提供 sink 订阅: Web 层的后台任务会挂一个 sink, 把日志实时推给前端。
  没有 sink 时行为完全不变(仍然 print + 落盘)。
"""
from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_LOG_DIR = _ROOT / "logs"
_lock = threading.Lock()
_enabled = False
_sinks: list[Callable[[str], None]] = []
_sink_lock = threading.Lock()


def _safe_console(msg: str) -> str:
    """把控制台编码装不下的字符替换掉 —— 绝不让日志把主流程炸掉。

    ★ 实测: Windows 控制台默认 GBK, 日志里的 `ℹ`(U+2139) 直接让
      `print()` 抛 UnicodeEncodeError, 调度器每轮都在这里中断。
      文件日志本身是 UTF-8, 不需要替换。
    """
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        msg.encode(enc)
        return msg
    except (UnicodeEncodeError, LookupError):
        return msg.encode(enc, errors="replace").decode(enc, errors="replace")


def _prune_old_logs(keep_days: int) -> int:
    """删掉 keep_days 天前的 `YYYY-MM-DD.log`。返回删除数量。

    ★ 只认日期命名的文件，`server.log` 这类非日期文件一律不动 ——
      那是别的东西写的，不该被日志清理逻辑误删。
    """
    if keep_days <= 0:
        return 0
    cutoff = datetime.now().date() - timedelta(days=keep_days)
    removed = 0
    for p in _LOG_DIR.glob("*.log"):
        try:
            day = datetime.strptime(p.stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        if day >= cutoff:
            continue
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def setup(verbose: bool = True) -> Path:
    """启用文件日志(重复调用安全)"""
    global _enabled
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    _enabled = True
    try:
        from config.settings import settings

        removed = _prune_old_logs(int(settings.log_keep_days))
        if removed:
            print(f"[日志] 已清理 {removed} 个超过 {settings.log_keep_days} 天的旧日志")
    except Exception:  # noqa: BLE001 - 清理失败绝不能挡住启动
        pass
    return _LOG_DIR / f"{datetime.now():%Y-%m-%d}.log"


def add_sink(fn: Callable[[str], None]) -> None:
    with _sink_lock:
        if fn not in _sinks:
            _sinks.append(fn)


def remove_sink(fn: Callable[[str], None]) -> None:
    with _sink_lock:
        if fn in _sinks:
            _sinks.remove(fn)


def _fanout(msg: str) -> None:
    with _sink_lock:
        sinks = list(_sinks)
    for fn in sinks:
        try:
            fn(msg)
        except Exception:  # noqa: BLE001
            # 订阅者出错绝不能影响主流程(洗稿途中因为一个前端回调炸掉是不可接受的)
            pass


def log(msg: str, level: str = "INFO") -> None:
    """打印 + 落盘 + 通知订阅者。未 setup 时只打印(不丢行为)。"""
    print(_safe_console(msg))
    _fanout(msg)
    if not _enabled:
        return
    line = f"[{datetime.now():%H:%M:%S}] {level:5} {msg}"
    try:
        with _lock, open(_LOG_DIR / f"{datetime.now():%Y-%m-%d}.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def cost_estimate(total_tokens: int) -> str:
    """粗估成本。deepseek 系约 ¥2/百万 tokens 量级, 仅作量级参考。"""
    return f"≈¥{total_tokens / 1_000_000 * 2:.3f}"
