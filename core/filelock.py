"""极简跨进程文件锁（Windows msvcrt / POSIX flock）。

用途：桌面版进程内自动续期、CLI `mpkeepalive`、Windows 计划任务可能同时跑；
两个进程同时 switch 同一个公众号会互相作废 session。锁文件放在数据目录，
进程退出/崩溃时操作系统自动释放，不需要清理陈旧锁。

非阻塞：拿不到锁就返回 None，调用方应跳过本轮而不是排队等待。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from types import TracebackType

_REG_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock(key: str) -> threading.Lock:
    with _REG_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.Lock())


class FileLock:
    def __init__(self, path: Path, fh, tlock: threading.Lock) -> None:
        self.path = path
        self._fh = fh
        self._tlock = tlock

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            finally:
                self._fh = None
                self._tlock.release()

    def __enter__(self) -> FileLock:
        return self

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.release()


def try_lock(path: str | Path) -> FileLock | None:
    """非阻塞拿锁；拿不到返回 None。"""
    p = Path(path)
    key = str(p.resolve())
    tlock = _thread_lock(key)
    if not tlock.acquire(blocking=False):
        return None
    fh = None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = open(p, "a+b")
        if p.stat().st_size == 0:
            fh.write(b"lock\n")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return FileLock(p, fh, tlock)
    except OSError:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        tlock.release()
        return None
