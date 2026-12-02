# -*- coding: utf-8 -*-
"""tools/add_qq_account.py 的测试（纯本地文件操作，不发请求）。

钉住三条：
   1. 新号能加、结构正确；
   2. 同名 label 是**更新**（改 token 路径是常态：换号/重导出），不是跳过也不是重复追加；
   3. 裸 token 名补默认目录 `~/.qqdrive/`，显式路径原样用；
   4. 已有 `_说明` 等字段不能被抹掉。
"""

from __future__ import annotations

import json

from qqdrive.services.account_registry import AccountsFileError
from qqdrive.services.account_registry import AccountsFileError
from tools.add_qq_account import TOKEN_HOME, add_account


def _read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_add_new_account(tmp_path):
    p = tmp_path / "qq_accounts.json"
    info = add_account(p, "三号", TOKEN_HOME / "token3")
    assert info["added"] is True and info["total"] == 1
    raw = _read(p)
    assert raw["accounts"] == [
        {"label": "三号", "token_file": str(TOKEN_HOME / "token3").replace(chr(92), "/").replace(chr(92), "/"),
         "enabled": True}]


def test_same_label_updates_instead_of_duplicating(tmp_path):
    """改 token 路径（换号 / 重导出到新文件）必须是更新 ——
    跳过会让人以为改好了其实池子里还是旧路径；重复追加会一号两票。"""
    p = tmp_path / "qq_accounts.json"
    add_account(p, "三号", TOKEN_HOME / "token3")
    info = add_account(p, "三号", TOKEN_HOME / "token3-new")
    assert info["updated"] is True and info["total"] == 1
    assert _read(p)["accounts"][0]["token_file"] == str(TOKEN_HOME / "token3-new").replace(chr(92), "/").replace(chr(92), "/")


def test_no_change_is_not_reported_as_added(tmp_path):
    p = tmp_path / "qq_accounts.json"
    add_account(p, "三号", TOKEN_HOME / "token3")
    info = add_account(p, "三号", TOKEN_HOME / "token3")
    assert info["added"] is False and info["updated"] is False
    assert _read(p)["accounts"][0]["token_file"] == str(TOKEN_HOME / "token3").replace(chr(92), "/").replace(chr(92), "/")


def test_other_fields_preserved(tmp_path):
    """`_说明` 等注释字段不能被抹掉（账号文件是人要读的）。"""
    p = tmp_path / "qq_accounts.json"
    p.write_text(json.dumps({"_说明": ["别删我"], "accounts": [
        {"label": "主号", "token_file": str(TOKEN_HOME / "token").replace(chr(92), "/").replace(chr(92), "/"),
         "enabled": True}]}, ensure_ascii=False), encoding="utf-8")
    add_account(p, "三号", TOKEN_HOME / "token3")
    raw = _read(p)
    assert raw["_说明"] == ["别删我"]
    assert [a["label"] for a in raw["accounts"]] == ["主号", "三号"]


def test_broken_file_fails_loudly(tmp_path):
    """文件坏了必须**大声失败**，不从零重建 —— 重建会静默丢掉里面
    已有的其他号（本仓母题：别让"没做到"和"做到了"长得一样）。

    异常类型从 `SystemExit` 改成 `AccountsFileError`：实现搬进 src 之后要能被
    运营台捕获（抛 SystemExit 会把服务端线程一起带走）。
    """
    import pytest

    p = tmp_path / "qq_accounts.json"
    p.write_text("{不是合法 json", encoding="utf-8")
    with pytest.raises(AccountsFileError, match="拒绝改写"):
        add_account(p, "三号", TOKEN_HOME / "token3")
    # 原文件内容不许被改动
    assert p.read_text(encoding="utf-8") == "{不是合法 json"
