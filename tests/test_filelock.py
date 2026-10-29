"""跨进程续期锁。"""
from __future__ import annotations

import pytest

from config.settings import settings
from core import filelock
from publishers import mp_renew
from publishers.mp_session import MPAccount


def test_lock_is_non_blocking_and_releases(tmp_path):
    p = tmp_path / "x.lock"
    first = filelock.try_lock(p)
    assert first is not None
    assert filelock.try_lock(p) is None
    first.release()
    second = filelock.try_lock(p)
    assert second is not None
    second.release()


def test_context_manager(tmp_path):
    p = tmp_path / "x.lock"
    with filelock.try_lock(p) as lock:
        assert lock is not None
    assert filelock.try_lock(p) is not None


def test_renew_returns_busy_when_locked(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "g.db"))
    acct = MPAccount(id=1, name="A", bizuin="1", fingerprint="fp")
    lock = filelock.try_lock(mp_renew._renew_lock_path())
    assert lock is not None
    try:
        res = mp_renew.renew(acct)
    finally:
        lock.release()
    assert res.ok is False
    assert res.reason == "busy"
    assert "跳过" in res.text
