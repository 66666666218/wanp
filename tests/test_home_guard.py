"""防止"在开发目录查线上账号"再次发生。

★ 2026-11-23 踩坑复盘：
  安装版的数据在 `%APPDATA%/gzhzdfw-desktop`（见 doc/运行环境统一-2026-11-10.md），
  仓库 `D:\\code\\gzhzdfw\\data` 从 11-10 起就不再参与自动运行。有人在仓库里敲
  `python main.py mpprobe`，看到 16 个号全 `200003`，误判成线上全部掉线、
  差点让号主重新扫码；其实线上 13 个号一直写可用、每天还在正常出稿。

这里钉住两件事：
  1. `settings.HOME` 是安装版目录时，**不能**打这条警告（否则天天误报）；
  2. 开发目录 + 任务行很旧时，警告必须出现，并把线上路径说清楚。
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


def test_no_warning_when_running_on_installed_home(tmp_path, monkeypatch, capsys):
    """线上目录跑命令必须保持安静 —— 否则每次执行都多四行噪音。"""
    import config.settings as cs
    monkeypatch.setattr(cs, "is_installed_home", lambda home: True)
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "live.db"))
    _make_db(tmp_path / "live.db", 0.0)

    main._warn_stale_home()
    assert capsys.readouterr().out == ""


def test_warns_when_dev_db_is_stale(tmp_path, monkeypatch, capsys):
    """开发目录 + 任务停在 5 天前 → 必须提示，并指向安装版目录。"""
    import config.settings as cs
    monkeypatch.setattr(cs, "is_installed_home", lambda home: False)
    db = tmp_path / "stale.db"
    _make_db(db, 1_700_000_000.0)          # 2023 年，肯定超过 3 天
    monkeypatch.setattr(settings, "db_path", str(db))

    main._warn_stale_home()
    out = capsys.readouterr().out
    assert "开发目录" in out
    assert "GZH_HOME" in out
    assert "gzhzdfw-desktop" in out


def test_quiet_when_dev_db_is_fresh(tmp_path, monkeypatch, capsys):
    """在开发目录正常出稿期间不该被打扰。"""
    import time as _t

    import config.settings as cs
    monkeypatch.setattr(cs, "is_installed_home", lambda home: False)
    db = tmp_path / "fresh.db"
    _make_db(db, _t.time())
    monkeypatch.setattr(settings, "db_path", str(db))

    main._warn_stale_home()
    assert capsys.readouterr().out == ""


def test_missing_db_never_blocks_the_command(tmp_path, monkeypatch, capsys):
    """库还没建（首次运行）时不能打警告，更不能抛异常。"""
    import config.settings as cs
    monkeypatch.setattr(cs, "is_installed_home", lambda home: False)
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "nope.db"))

    main._warn_stale_home()
    assert capsys.readouterr().out == ""
