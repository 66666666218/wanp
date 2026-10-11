# -*- coding: utf-8 -*-
"""素材源测试（不发网络请求）。

重点是迅雷源的**过滤与去重** —— 实测盘里 97 个顶层目录中约一半是脚手架
（`A开头游戏`×26、`压缩包使用教程`、`dy代发轻松奶茶💰`），
不挡的话一多半帖子会是这些东西。
"""

from __future__ import annotations

import pytest

from qqdrive.services import source
from qqdrive.services import xunlei as xl


# --- 目录名过滤 ---

@pytest.mark.parametrize("name", [
    "A开头游戏", "V字开头游戏", "按照游戏首字母找对应的游戏🔥🔥",
    "压缩包使用教程", "有问题联系群主【🐧群Q群】~", "如遇到问题请加群询问",
    "dy代发轻松奶茶💰", "壁纸", "峰峻颜值排行入口",
    "朋友对我的印象调查问卷", "切记先保存再下载",
])
def test_looks_like_resource_rejects_scaffolding(name: str) -> None:
    assert source.looks_like_resource(name) is False


@pytest.mark.parametrize("name", [
    "青蛇传", "驭鬼者论坛", "《长发绾君心》【完结+番外】", "梦想之路",
    "我的世界自然之需（pc+手机端）",
])
def test_looks_like_resource_keeps_real_names(name: str) -> None:
    assert source.looks_like_resource(name) is True


def test_looks_like_resource_rejects_too_short() -> None:
    assert source.looks_like_resource("剧") is False
    assert source.looks_like_resource("") is False


def test_looks_like_resource_rejects_bare_generic() -> None:
    assert source.looks_like_resource("资源宝库合集") is False


# --- 迅雷源 ---

def _fake_xunlei(monkeypatch, items: list[dict]) -> list[str]:
    """装一个假的迅雷模块，返回被建链的 id 列表。"""
    monkeypatch.setattr(xl, "available", lambda: (True, "ok"))
    monkeypatch.setattr(xl, "list_candidates",
                        lambda limit=30, deep=True: list(items))
    shared: list[str] = []

    def _share(item: dict, with_intro: bool = True) -> xl.XunleiShareResult:
        shared.append(str(item["id"]))
        return xl.XunleiShareResult(ok=True, share_url=f"u/{item['id']}",
                                    code="c", resource=str(item["name"]))

    monkeypatch.setattr(xl, "share_item", _share)
    return shared


_ITEMS = [
    {"name": "A开头游戏", "kind": "drive#folder", "id": "J1"},
    {"name": "压缩包使用教程", "kind": "drive#folder", "id": "J2"},
    {"name": "青蛇传", "kind": "drive#folder", "id": "D1"},
    {"name": "青蛇传(1)", "kind": "drive#folder", "id": "D2"},   # 去重（同一资源）
    {"name": "驭鬼者论坛", "kind": "drive#folder", "id": "D3"},
    {"name": "某个文件.zip", "kind": "drive#file", "id": "F1"},   # 只发目录
]


def test_xunlei_pool_filters_and_dedupes(monkeypatch) -> None:
    shared = _fake_xunlei(monkeypatch, _ITEMS)
    out = source.XunleiSource().pool(5)

    assert shared == ["D1", "D3"], "脚手架/文件/重复都不该建链"
    assert [r.name for r in out] == ["青蛇传", "驭鬼者论坛"]
    assert out[0].share_url == "u/D1"
    assert out[0].origin == "青蛇传", "origin 留原始目录名，便于排查"


def test_xunlei_pool_stops_at_need(monkeypatch) -> None:
    """要 1 条就只建 1 条链 —— 建链是**写操作**，不能顺手建一堆。"""
    shared = _fake_xunlei(monkeypatch, _ITEMS)
    out = source.XunleiSource().pool(1)

    assert len(out) == 1
    assert shared == ["D1"]


def test_xunlei_pool_skips_failed_share(monkeypatch) -> None:
    _fake_xunlei(monkeypatch, _ITEMS)

    def _boom(item: dict, with_intro: bool = True) -> xl.XunleiShareResult:
        if item["id"] == "D1":
            return xl.XunleiShareResult(ok=False, reason="建链失败")
        return xl.XunleiShareResult(ok=True, share_url="u", code="c")

    monkeypatch.setattr(xl, "share_item", _boom)
    out = source.XunleiSource().pool(5)

    assert [r.name for r in out] == ["驭鬼者论坛"], "失败的跳过，不中断整批"


def test_xunlei_pool_raises_when_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(xl, "available", lambda: (False, "凭据未配置"))
    with pytest.raises(source.SourceError, match="凭据未配置"):
        source.XunleiSource().pool(1)


def test_xunlei_pool_empty_when_all_scaffolding(monkeypatch) -> None:
    _fake_xunlei(monkeypatch, [{"name": "A开头游戏", "kind": "drive#folder", "id": "J1"}])
    assert source.XunleiSource().pool(5) == []


# --- 工厂 ---

def test_make_source_picks_by_pan() -> None:
    assert isinstance(source.make_source("xunlei", None, ""), source.XunleiSource)
    assert isinstance(source.make_source("XUNLEI", None, ""), source.XunleiSource)
    assert isinstance(source.make_source("quark", None, "db.sqlite"), source.QuarkSource)


def test_make_source_rejects_unknown() -> None:
    with pytest.raises(source.SourceError, match="未知素材源"):
        source.make_source("baidu", None, "")


def test_quark_source_requires_cookie() -> None:
    class _Cfg:
        class quark:  # noqa: N801
            enabled = False

    with pytest.raises(source.SourceError, match="QUARK_COOKIE"):
        source.QuarkSource(_Cfg(), "x.sqlite").pool(1)
