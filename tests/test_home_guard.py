"""库陈旧时的提示：指向真正跑着自动任务的那套数据。

★ 历史两次反转，这条守卫跟着改：
  1. 2026-11-23：线上数据在安装版目录 `%APPDATA%/gzhzdfw-desktop`，仓库库长期
     不更新，在仓库里跑 mpprobe 看到全 200003 会误导人重新扫码；
  2. 2026-11-30：计划任务去掉了 GZH_HOME，本机续期/出稿统一写仓库库
     `data/gzhzdfw.db`（迁移脚本 tools/migrate_from_desktop.py 已并入历史）。

这里钉住两件事：
  1. 仓库库 + 任务行很旧 → 提示定时任务可能没跑，并给出手工入口；
  2. 新鲜库、缺库都不打扰。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import main
from config.settings import settings


def _make_db(path: Path, created_at: float) -> None:
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE rewrite_tasks (id INTEGER PRIMARY KEY, created_at REAL)")
    c.execute("INSERT INTO rewrite_tasks (created_at) VALUES (?)", (created_at,))
    c.commit()
    c.close()


def test_no_warning_when_home_matches_repo(tmp_path, monkeypatch, capsys):
    """跑在仓库库、任务行很旧 → 提示的是"定时任务没跑"，不再指向安装版目录。"""
    import config.settings as cs
    monkeypatch.setattr(cs, "ROOT", tmp_path)
    monkeypatch.setattr(cs, "HOME", tmp_path)
    db = tmp_path / "stale.db"
    _make_db(db, 1_700_000_000.0)          # 2023 年，肯定超过 3 天
    monkeypatch.setattr(settings, "db_path", str(db))

    main._warn_stale_home()
    out = capsys.readouterr().out
    assert "定时出稿" in out
    assert "gzhzdfw-sampling" in out
    assert "gzhzdfw-desktop" not in out


def test_warns_when_custom_home_db_is_stale(tmp_path, monkeypatch, capsys):
    """用了别的 GZH_HOME 且库很旧 → 提示线上在仓库库，去掉 GZH_HOME 再查。"""
    import config.settings as cs
    monkeypatch.setattr(cs, "ROOT", tmp_path / "repo")
    monkeypatch.setattr(cs, "HOME", tmp_path / "otherhome")
    db = tmp_path / "stale.db"
    _make_db(db, 1_700_000_000.0)
    monkeypatch.setattr(settings, "db_path", str(db))

    main._warn_stale_home()
    out = capsys.readouterr().out
    assert "GZH_HOME" in out
    assert "仓库库" in out


def test_quiet_when_dev_db_is_fresh(tmp_path, monkeypatch, capsys):
    """正常出稿期间不该被打扰。"""
    import time as _t

    import config.settings as cs
    monkeypatch.setattr(cs, "ROOT", tmp_path)
    monkeypatch.setattr(cs, "HOME", tmp_path)
    db = tmp_path / "fresh.db"
    _make_db(db, _t.time())
    monkeypatch.setattr(settings, "db_path", str(db))

    main._warn_stale_home()
    assert capsys.readouterr().out == ""


def test_missing_db_never_blocks_the_command(tmp_path, monkeypatch, capsys):
    """库还没建（首次运行）时不能打警告，更不能抛异常。"""
    import config.settings as cs
    monkeypatch.setattr(cs, "ROOT", tmp_path)
    monkeypatch.setattr(cs, "HOME", tmp_path)
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "nope.db"))

    main._warn_stale_home()
    assert capsys.readouterr().out == ""
