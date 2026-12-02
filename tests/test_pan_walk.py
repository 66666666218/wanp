# -*- coding: utf-8 -*-
"""盘库目录树遍历的容错回归(2026-11-20)。

## 修的是什么
`bridge:sync_baidu` 连续 45 次报 `列目录失败(errno=1 /自动转存/J-夹金拆-4K)`。
根因不是"盘坏了",而是**一个子目录列不动就把整盘索引作废**:
`_walk_baidu` 里 `client.list_dir(path)` 没有 try,抛出去被 `sync_pan` 接住
⇒ 返回 `ok=False` ⇒ 3000 项索引一个都不更新 ⇒ 判重第 2 层(我盘里有没有)
对整个盘全瞎,于是重复转存、白占空间。

判据只有两条:
- **坏枝跳过**:一个目录回 errno=1,其余分支照走;
- **根目录仍抛**:根都列不动说明这个号根本没通,那不是"部分失败"。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, PanFile  # noqa: E402
from app.services import pan_library  # noqa: E402


class _FakeBaidu:
    """按 path 返回预置条目;`fail` 里的 path 抛 errno=1。"""
    def __init__(self, tree: dict, fail: set[str]):
        self.tree = tree
        self.fail = fail

    def list_dir(self, path: str):
        if path in self.fail:
            raise RuntimeError("列目录失败(errno=1)")
        return self.tree.get(path, [])


def _item(name: str, isdir: bool, path: str, size: int = 0) -> dict:
    return {"server_filename": name, "isdir": 1 if isdir else 0,
            "path": path, "size": size, "md5": "", "fs_id": name}


def test_broken_subdir_does_not_kill_walk() -> None:
    """★ 核心:`/自动转存/J-夹金拆-4K` 列不动,别的目录照样索引到。"""
    tree = {
        "/": [_item("自动转存", True, "/自动转存"),
              _item("笔记.pdf", False, "/笔记.pdf", 1024)],
        "/自动转存": [_item("J-夹金拆-4K", True, "/自动转存/J-夹金拆-4K"),
                      _item("政治.zip", False, "/自动转存/政治.zip", 2048)],
    }
    cl = _FakeBaidu(tree, {"/自动转存/J-夹金拆-4K"})
    rows = pan_library._walk_baidu(cl, max_items=100, depth=3)
    names = {r["name"] for r in rows}
    assert names == {"自动转存", "笔记.pdf", "J-夹金拆-4K", "政治.zip"}, names
    assert getattr(cl, "_walk_failed"), "坏枝没被记录,人看不到盘里有坏目录"


def test_root_failure_still_raises() -> None:
    """根目录列不动 = 这个号没通,必须抛出来当失败。"""
    cl = _FakeBaidu({}, {"/"})
    with pytest.raises(RuntimeError):
        pan_library._walk_baidu(cl, max_items=100, depth=3)


def test_sync_pan_marks_partial_and_still_indexes() -> None:
    """`sync_pan` 要如实标 `partial`,不能因为一个坏枝就交白卷。"""
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    db = Session(eng)
    tree = {
        "/": [_item("自动转存", True, "/自动转存"),
              _item("a.pdf", False, "/a.pdf", 10)],
        "/自动转存": [_item("坏目录", True, "/自动转存/坏目录")],
    }
    cl = _FakeBaidu(tree, {"/自动转存/坏目录"})
    # 直接用 _walk_baidu 走一遍(让 client 带上 _walk_failed),再交给 sync_pan
    pan_library._walk_baidu(cl, max_items=100, depth=3)
    res = pan_library.sync_pan(db, "baidu", client=cl, rebuild=True, tag="t")
    assert res["ok"] is True, res
    assert res.get("partial") is True, res
    assert res.get("failed_dirs") == 1, res
    assert db.query(PanFile).count() == 3
