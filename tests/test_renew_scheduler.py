"""进程内自动续期调度器。"""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from config.settings import settings
from publishers import mp_renew, mp_session, mp_store
from publishers.mp_renew import RenewResult
from publishers.mp_session import MPAccount
from server.renew_scheduler import RenewScheduler


@pytest.fixture()
def sched_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setattr(mp_session, "_KEY", Fernet.generate_key())
    return tmp_path


def _add(name: str, bizuin: str, *, enabled=True, owner="self") -> int:
    return mp_store.save(MPAccount(name=name, bizuin=bizuin, nickname=name,
                                   enabled=enabled, renew_owner=owner,
                                   fingerprint="fp", proxy="socks5://u:p@1.1.1.1:1"))


def test_run_once_skips_haoxu_and_disabled(sched_db, monkeypatch):
    a = _add("A", "1")
    _add("B", "2", owner="haoxu")
    _add("C", "3", enabled=False)

    calls: list[int] = []

    def fake_renew(acct):
        calls.append(acct.id)
        return RenewResult(ok=True, reason="ok", text="ok", login_days_left=2.5)

    monkeypatch.setattr(mp_renew, "renew", fake_renew)
    monkeypatch.setattr(mp_renew, "save_if_changed", lambda acct, res: None)

    sch = RenewScheduler()
    out = sch.run_once()
    assert calls == [a]
    assert out["accounts"] == 1 and out["success"] == 1 and out["failed"] == 0
    assert out["results"][0]["days_left"] == 2.5
    assert sch.status()["last_finished"] > 0


def test_run_once_reports_exception_per_account(sched_db, monkeypatch):
    _add("A", "1")

    def boom(acct):
        raise RuntimeError("boom")

    monkeypatch.setattr(mp_renew, "renew", boom)
    out = RenewScheduler().run_once()
    assert out["failed"] == 1
    assert out["results"][0]["reason"] == "exception"
    assert "boom" in out["results"][0]["text"]


def test_run_once_empty(sched_db, monkeypatch):
    monkeypatch.setattr(mp_renew, "renew", lambda a: (_ for _ in ()).throw(AssertionError))
    out = RenewScheduler().run_once()
    assert out["accounts"] == 0 and out["ok"] is True


def test_start_respects_env(sched_db, monkeypatch):
    sch = RenewScheduler()
    monkeypatch.setenv("GZH_AUTO_RENEW", "0")
    assert sch.start() is False
    assert sch.status()["enabled"] is False

    monkeypatch.setenv("GZH_AUTO_RENEW", "1")
    monkeypatch.setenv("GZH_RENEW_START_DELAY", "3600")
    assert sch.start() is True
    st = sch.status()
    assert st["enabled"] is True and st["thread_alive"] is True
    sch.stop()
    assert sch.status()["thread_alive"] is False
