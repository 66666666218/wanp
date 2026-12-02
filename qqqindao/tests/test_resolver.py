# -*- coding: utf-8 -*-
"""解析编排测试（不发网络请求）。

重点是 2026-10-12 那次实测暴露的问题：**明文链接不都是网盘**。

实测 422 条"解析成功"的直链里只有 **161 条**真是夸克分享链，
其余是 `m.q.qq.com`、`pd.qq.com`（频道自己的分享短链）、`y.music.163.com`、
`image.guangzi.qq.com` 这类，还有 120 条**根本不是 URL**。
一律标 `ok` 会让台账面上的"可用资源"虚高 2.6 倍。
"""

from __future__ import annotations

import asyncio

import pytest

from qqdrive.models.entities import (
    LINK_KIND_COMMENT,
    LINK_KIND_HYPERLINK,
    LINK_KIND_KOUling,
    LINK_KIND_PLAIN_URL,
    RESOLVE_NOT_PAN,
    RESOLVE_OK,
    RESOLVE_PENDING,
    ResourceLink,
)
from qqdrive.services.resolver import Resolver, classify_pan
from qqdrive.store.repository import Store


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(str(tmp_path / "t.db"))
    yield s
    s.close()


def _run(coro):
    return asyncio.run(coro)


# --- 分类 ---

@pytest.mark.parametrize("url,pan", [
    ("https://pan.quark.cn/s/649b4ef32d66", "quark"),
    ("https://pan.xunlei.com/s/VP3fw-u3jV", "xunlei"),
    ("https://pan.baidu.com/s/1abc_XYZ", "baidu"),
    ("https://drive.uc.cn/s/abc123", "uc"),
    ("https://www.alipan.com/s/abc123", "aliyun"),
    ("https://cloud.189.cn/t/abc123", "tianyi"),
])
def test_classify_pan_recognizes_pans(url: str, pan: str) -> None:
    assert classify_pan(url) == pan


@pytest.mark.parametrize("url", [
    "https://m.q.qq.com/a/s/abc",          # 频道内链接
    "https://pd.qq.com/s/84i4p43s",        # 频道自己的分享短链
    "https://y.music.163.com/m/song?id=1",  # 音乐
    "https://image.guangzi.qq.com/x.png",   # 图片
    "https://b23.tv/abcdef",                # 短链
    "not-a-url-at-all",
    "",
])
def test_classify_pan_rejects_non_pans(url: str) -> None:
    assert classify_pan(url) == ""


# --- 解析 ---

def test_direct_link_that_is_not_a_pan_is_marked_not_pan(store: Store) -> None:
    store.upsert_links([ResourceLink(
        feed_id="F1", guild_id="G1", kind=LINK_KIND_HYPERLINK,
        raw="https://y.music.163.com/m/song?id=99")])
    out = _run(Resolver(store).resolve_pending())

    assert out.ok == 0 and out.not_pan == 1
    assert store.list_links(status=RESOLVE_NOT_PAN), "要落库，不能只在统计里"


def test_direct_pan_link_is_ok_with_pan_type(store: Store) -> None:
    store.upsert_links([ResourceLink(
        feed_id="F1", guild_id="G1", kind=LINK_KIND_PLAIN_URL,
        raw="https://pan.quark.cn/s/649b4ef32d66")])
    out = _run(Resolver(store).resolve_pending())

    assert out.ok == 1 and out.not_pan == 0
    saved = store.list_links(status=RESOLVE_OK)
    assert saved[0].share_url == "https://pan.quark.cn/s/649b4ef32d66"
    assert saved[0].pan_type == "quark"
    assert saved[0].pwd_id == "649b4ef32d66"


# --- 没有签名服务时的行为 ---

def test_kouling_links_are_left_alone_without_signer(store: Store) -> None:
    """口令那条路必然全 env_error —— 别把配额耗在注定失败的尝试上。

    ⚠️ 关键是**留在 pending** 而不是判死：签名服务起来后它们要能被再捡走。
    """
    store.upsert_links([ResourceLink(feed_id="F1", guild_id="G1",
                                     kind=LINK_KIND_KOUling, raw="/~4e553bMP5e~:/")])
    out = _run(Resolver(store, signer=None).resolve_pending())

    assert out.processed == 0
    assert out.skipped_kouling == 1
    assert out.env_error == 0, "跳过 ≠ 失败"
    assert store.list_links(status=RESOLVE_PENDING), "必须留在 pending"


def test_comment_kouling_also_skipped_without_signer(store: Store) -> None:
    store.upsert_links([ResourceLink(feed_id="F1", guild_id="G1",
                                     kind=LINK_KIND_COMMENT, raw="/~117e3bMxGm~:/")])
    out = _run(Resolver(store, signer=None).resolve_pending())
    assert out.skipped_kouling == 1


def test_direct_links_ignore_limit_without_signer(store: Store) -> None:
    """直链解析是**纯本地**操作，花的是 CPU 不是配额。

    拿 300 的配额卡它，3000 条待处理直链要排十轮才轮到完 ——
    而"新鲜血液"正是靠它。实测：3106 条 5 秒跑完。
    """
    store.upsert_links([
        ResourceLink(feed_id=f"F{i}", guild_id="G1", kind=LINK_KIND_HYPERLINK,
                     raw=f"https://pan.quark.cn/s/id{i:04d}")
        for i in range(50)])

    out = _run(Resolver(store, signer=None).resolve_pending(limit=3))

    assert out.processed == 50, "没有签名服务时不该被 limit 卡住"
    assert out.ok == 50


def test_limit_still_applies_when_signer_present(store: Store) -> None:
    """有签名服务时 limit 照旧生效 —— 那条路要走网络。"""
    store.upsert_links([
        ResourceLink(feed_id=f"F{i}", guild_id="G1", kind=LINK_KIND_HYPERLINK,
                     raw=f"https://pan.quark.cn/s/id{i:04d}")
        for i in range(50)])

    out = _run(Resolver(store, signer=object()).resolve_pending(limit=3))

    assert out.processed == 3
