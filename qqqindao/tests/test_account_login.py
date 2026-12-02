# -*- coding: utf-8 -*-
"""扫码登录新号的三块零件：号池登记 / 凭据导出 / CLI 输出解析。

重点钉住**踩过或容易踩**的几件事：
    * 号池文件坏了要**大声失败**，不能从零重建（重建＝静默丢号）；
    * 同名 label 是**更新**而不是跳过（换号/重导出是常态）；
    * 自动分配 token 文件名要避开「文件已存在」**和**「号池已引用」两种情况 ——
      只判文件的话，会覆盖掉一个"配了但没导出"的幽灵号的路径；
    * 登录状态接口**绝不能带 token**（页面拿到的只能是二维码和链接）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qqdrive.services import account_registry as R
from qqdrive.webui import login as L


# ---------- 号池登记 ----------

def test_register_adds_then_updates(tmp_path: Path) -> None:
    f = tmp_path / "qq_accounts.json"
    info = R.register_account(f, "四号", tmp_path / "token4")
    assert info["added"] is True and info["total"] == 1

    # 同名再登记 = 更新路径（不是新增）
    info = R.register_account(f, "四号", tmp_path / "token9")
    assert info["added"] is False and info["updated"] is True and info["total"] == 1
    saved = json.loads(f.read_text(encoding="utf-8"))
    assert saved["accounts"][0]["token_file"].endswith("token9")


def test_register_keeps_backslash_out_of_file(tmp_path: Path) -> None:
    f = tmp_path / "qq_accounts.json"
    R.register_account(f, "一号", "C:\\Users\\x\\.qqdrive\\token")
    saved = json.loads(f.read_text(encoding="utf-8"))
    # 配置文件是给人看的，统一正斜杠
    assert "\\" not in saved["accounts"][0]["token_file"]


def test_register_refuses_broken_file(tmp_path: Path) -> None:
    f = tmp_path / "qq_accounts.json"
    f.write_text("{ 这不是 json", encoding="utf-8")
    with pytest.raises(R.AccountsFileError):
        R.register_account(f, "一号", tmp_path / "t")
    # 原文件必须原封不动（别把人家已有的号洗掉）
    assert f.read_text(encoding="utf-8") == "{ 这不是 json"


def test_register_keeps_existing_accounts(tmp_path: Path) -> None:
    f = tmp_path / "qq_accounts.json"
    f.write_text(json.dumps({"accounts": [{"label": "主号", "token_file": "a"}]},
                            ensure_ascii=False), encoding="utf-8")
    info = R.register_account(f, "二号", "b")
    assert info["total"] == 2
    labels = [a["label"] for a in json.loads(f.read_text(encoding="utf-8"))["accounts"]]
    assert labels == ["主号", "二号"]


def test_free_token_name_avoids_files_and_registered(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    f = tmp_path / "qq_accounts.json"
    f.write_text(json.dumps({"accounts": [
        {"label": "主号", "token_file": str(home / "token")},
        {"label": "二号", "token_file": str(home / "token2")},
    ]}, ensure_ascii=False), encoding="utf-8")
    (home / "token3").write_text("x", encoding="utf-8")

    # token2 被号池引用、token3 文件已存在 → 只能给 token4
    assert R.free_token_name(f, home) == "token4"


def test_suggested_label_skips_used(tmp_path: Path) -> None:
    f = tmp_path / "qq_accounts.json"
    f.write_text(json.dumps({"accounts": [
        {"label": "一号"}, {"label": "二号"}, {"label": "三号"}]}, ensure_ascii=False),
        encoding="utf-8")
    assert R.suggested_label(f) == "四号"


# ---------- CLI 输出解析 ----------

def test_json_of_takes_last_parsable_line() -> None:
    """CLI 的 stdout 会夹日志行 —— 不能只 `json.loads` 整个 stdout。"""
    out = 'starting...\n{"success": true, "data": {"qr_code": "AAA"}}\n'
    assert L._json_of(out)["data"]["qr_code"] == "AAA"


def test_json_of_rejects_garbage() -> None:
    assert L._json_of("") is None
    assert L._json_of("boom") is None


def test_clean_b64_strips_data_url() -> None:
    assert L._clean_b64("iVBORw0KGgo=") == "iVBORw0KGgo="
    assert L._clean_b64("data:image/png;base64,iVBORw0KGgo=") == "iVBORw0KGgo="


def test_err_of_reads_nested_error() -> None:
    assert L._err_of({"error": {"message": "当前已登录"}}) == "当前已登录"
    assert L._err_of({"error": "x"}) == "x"
    assert L._err_of({}) == ""


# ---------- 状态机 ----------

def test_idle_status_has_no_token_field() -> None:
    st = L.AccountLogin().status()
    assert st["phase"] == "idle" and st["running"] is False
    # 页面能拿到的只能是二维码/链接/文案，绝不能有 token
    assert not any("token" == k for k in st), st
    assert st["token_file"] == ""


def test_start_requires_label() -> None:
    ok, msg = L.AccountLogin().start("   ")
    assert ok is False and "别名" in msg


def test_cancel_on_idle_is_noop() -> None:
    assert L.AccountLogin().cancel() is False
