# -*- coding: utf-8 -*-
"""看门狗加固回归（假 Popen，不起服务、不碰端口/账号）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tools.watchdog_9006 as w  # noqa: E402


def test_watchdog_cleans_pythonpath_before_spawn(monkeypatch, tmp_path):
    calls = []

    class FakeProc:
        pid = 4242

    monkeypatch.setattr(w, "ROOT", tmp_path)
    monkeypatch.setattr(w, "PYTHON", Path(sys.executable))
    monkeypatch.setattr(w, "port_alive", lambda port: False)
    monkeypatch.setattr(w.time, "sleep", lambda _n: None)
    monkeypatch.setattr(w.subprocess, "Popen",
                        lambda argv, **kw: calls.append((argv, kw)) or FakeProc())
    monkeypatch.setenv("PYTHONPATH", "D:/workbuddy/shim")

    assert w.main() == 0
    assert "PYTHONPATH" not in os.environ
    assert calls and calls[0][0][1:3] == ["-X", "utf8"]
    assert calls[0][0][-2:] == ["--all"] or "--all" in calls[0][0]


def test_watchdog_does_nothing_when_port_alive(monkeypatch):
    monkeypatch.setattr(w, "port_alive", lambda port: True)
    monkeypatch.setattr(w.subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该起服务")))
    assert w.main() == 0


def test_watchdog_yields_to_recent_start(monkeypatch, tmp_path):
    """控制台刚拉过服务时,看门狗常规巡检要让路,别双进程抢端口。"""
    monkeypatch.setattr(w, "ROOT", tmp_path)
    monkeypatch.setattr(w, "port_alive", lambda port: False)
    monkeypatch.setattr(w.subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该起服务")))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "service_starting.flag").write_text(
        str(w.time.time()), encoding="utf-8")
    assert w.main() == 0          # 让路返回 0,没有拉服务


def test_watchdog_force_ignores_start_flag(monkeypatch, tmp_path):
    """受控重启调 --force:即使有标记也要拉(它已先 kill 了旧进程)。"""
    calls = []

    class FakeProc:
        pid = 5151

    monkeypatch.setattr(w, "ROOT", tmp_path)
    monkeypatch.setattr(w, "PYTHON", Path(sys.executable))
    monkeypatch.setattr(w, "port_alive", lambda port: False)
    monkeypatch.setattr(w.time, "sleep", lambda _n: None)
    monkeypatch.setattr(w.subprocess, "Popen",
                        lambda argv, **kw: calls.append(argv) or FakeProc())
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "service_starting.flag").write_text(
        str(w.time.time()), encoding="utf-8")
    assert w.main(force=True) == 0
    assert calls and "--all" in calls[0]
