# -*- coding: utf-8 -*-
"""core/envfile —— .env upsert 语义测试。

背景: MP_ENC_KEY 曾因"无脑追加"在 .env 里堆出 3 条同名 key, 顺序一变
所有加密登录态解不开。这里锁死"键唯一"行为: 已有键原地替换、只追加新键、
注释与空行保留。
"""
from __future__ import annotations

from pathlib import Path

from core.envfile import load_env, upsert_env


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_upsert_replaces_existing_key_in_place(tmp_path: Path):
    p = _write(tmp_path / ".env", "# 注释\nMP_ENC_KEY=old\nWX_APPID=wx123\n")
    changed = upsert_env(p, {"MP_ENC_KEY": "new"})
    assert changed == ["MP_ENC_KEY"]
    text = p.read_text(encoding="utf-8")
    assert "MP_ENC_KEY=new" in text
    assert "old" not in text
    assert "WX_APPID=wx123" in text
    assert text.startswith("# 注释\n")  # 注释与顺序保留


def test_upsert_appends_missing_keys_once(tmp_path: Path):
    p = _write(tmp_path / ".env", "A=1\n")
    upsert_env(p, {"B": "2"}, note="测试追加")
    upsert_env(p, {"B": "3"})  # 第二次: 原地更新, 不再追加
    text = p.read_text(encoding="utf-8")
    assert text.count("B=") == 1
    assert "B=3" in text
    assert "# 测试追加" in text


def test_upsert_no_change_writes_nothing(tmp_path: Path):
    p = _write(tmp_path / ".env", "A=1\n")
    before = p.stat().st_mtime_ns
    changed = upsert_env(p, {"A": "1"})
    assert changed == []
    assert p.stat().st_mtime_ns == before  # 未变更不落盘


def test_upsert_creates_missing_file(tmp_path: Path):
    p = tmp_path / "sub" / ".env"
    changed = upsert_env(p, {"K": "V"})
    assert changed == ["K"]
    assert load_env(p) == {"K": "V"}


def test_load_env_takes_last_and_strips_quotes(tmp_path: Path):
    p = _write(tmp_path / ".env", 'A="x"\nA=y\n# c\nB=2\n')
    assert load_env(p) == {"A": "y", "B": "2"}
