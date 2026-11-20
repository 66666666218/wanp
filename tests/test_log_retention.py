"""日志保留回归。

`core/log.py` 按天写 `logs/YYYY-MM-DD.log` 但此前**从不清理**，一年能攒
几百 MB 却没人会想起来删。这里钉住三条：
  1. 超过保留天数的日期文件会被删；
  2. 边界当天（恰好 keep_days 天前）保留；
  3. 非日期命名的日志（`server.log`）绝不碰 —— 那是别的东西写的。
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core.log as logmod


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(logmod, "_LOG_DIR", tmp_path)
    return tmp_path


def _touch(dir_: Path, days_ago: int, name: str | None = None) -> Path:
    day = date.today() - timedelta(days=days_ago)
    p = dir_ / (name or f"{day:%Y-%m-%d}.log")
    p.write_text("x", encoding="utf-8")
    return p


def test_removes_files_older_than_keep_days(log_dir):
    _touch(log_dir, 0)
    _touch(log_dir, 10)
    old1 = _touch(log_dir, 31)
    old2 = _touch(log_dir, 365)

    assert logmod._prune_old_logs(30) == 2
    assert not old1.exists()
    assert not old2.exists()


def test_keeps_boundary_day(log_dir):
    """恰好 keep_days 天前的文件要保留，否则实际保留期会少一天。"""
    boundary = _touch(log_dir, 30)
    assert logmod._prune_old_logs(30) == 0
    assert boundary.exists()


def test_never_touches_non_date_named_logs(log_dir):
    other = _touch(log_dir, 999, name="server.log")
    dated = _touch(log_dir, 999)
    logmod._prune_old_logs(30)
    assert other.exists(), "server.log 不是按日切分的日志，不该被清理"
    assert not dated.exists()


def test_keep_days_zero_disables_pruning(log_dir):
    """0 = 不清理。用户想让日志一直留着时必须完全不动手。"""
    old = _touch(log_dir, 999)
    assert logmod._prune_old_logs(0) == 0
    assert old.exists()


def test_negative_keep_days_also_disables(log_dir):
    old = _touch(log_dir, 999)
    assert logmod._prune_old_logs(-1) == 0
    assert old.exists()


def test_empty_dir_is_fine(log_dir):
    assert logmod._prune_old_logs(30) == 0


def test_setup_prunes_and_returns_today_path(log_dir, monkeypatch):
    """setup() 是启动入口，清理要挂在这里才不会漏。"""
    old = _touch(log_dir, 90)

    class _S:
        log_keep_days = 30

    monkeypatch.setattr("config.settings.settings", _S, raising=False)
    path = logmod.setup()
    assert "logs" not in str(path)  # _LOG_DIR 已被替换成 tmp_path
    assert path.name == f"{date.today():%Y-%m-%d}.log"
    assert not old.exists()
