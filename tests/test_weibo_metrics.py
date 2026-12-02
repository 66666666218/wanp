# -*- coding: utf-8 -*-
"""微博效果快照必须真的采到（2026-11-23 修）。

## 现场

`post_metrics` 里微博 10 条帖的 views/replies/likes **全是 None**，
而贴吧 4/4 有真实浏览量。不是"微博没互动"，是**根本没采到**。

根因两层：

1. **接口路径已废弃**。旧代码用
   `m.weibo.cn/api/container/getIndex?type=mid&value=<mid>`，
   实测返回 `{"ok":0,"msg":"链接…getIndex无效","errno":404}`
   （HTTP 仍是 200）。旧代码只看 `status_code != 200` 就 return，
   于是每一条都静默返回 None —— 错了半年都不会有人知道。
2. **解析形态变了**。旧代码只认 `data.mblog` 与 `data.cards[].mblog`；
   而 `statuses/show` 的 `data` **本身就是 mblog**（字段平铺），
   两处都不命中就没数据。

## 口径

- 用 `statuses/show?id=<mid>`：实测匿名 + 单次请求即 `200 / ok:1`，
  不需要预热会话。
- 拿不到就返回 `None`，**不许编 0**（0 互动和没数据是两件事）。
- `ok != 1` 一律当没数据，不许把错误体当成"零互动"。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from app.adapters.weibo import WeiboAdapter  # noqa: E402


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def test_mblog_of_flattened_data() -> None:
    """statuses/show 的 data 本身就是 mblog（字段平铺）。"""
    flat = {"id": "123", "comments_count": 5, "attitudes_count": 2,
            "text": "x"}
    assert WeiboAdapter._mblog_of(flat) is flat


def test_mblog_of_nested_forms() -> None:
    """getIndex 的两种老形态仍要认 —— 换接口不该把旧解析一起删掉。"""
    inner = {"comments_count": 1}
    assert WeiboAdapter._mblog_of({"mblog": inner}) is inner
    assert WeiboAdapter._mblog_of({"cards": [{"mblog": inner}]}) is inner


def test_mblog_of_garbage_returns_none() -> None:
    assert WeiboAdapter._mblog_of({}) is None
    assert WeiboAdapter._mblog_of({"cards": []}) is None


def test_metrics_parsed_from_statuses_show(monkeypatch) -> None:
    """`ok:1` + 平铺 data → replies/likes 取对。"""
    a = WeiboAdapter()
    seen: dict = {}

    def fake(ctx, method, url, cookie="", params=None, headers=None):
        seen.update(url=url, params=params)
        return _Resp({"ok": 1, "data": {"id": "123", "comments_count": 7,
                                        "attitudes_count": 3}})

    monkeypatch.setattr("app.infra.http.request_via", fake)
    got = a._metrics_of(object(), "123", "")
    assert got == {"replies": 7, "likes": 3}
    # ★ 接口路径是这个 bug 的核心：必须走 statuses/show，不许回到 getIndex
    assert "statuses/show" in seen["url"], seen["url"]
    assert seen["params"] == {"id": "123"}


def test_metrics_includes_views_from_reads(monkeypatch) -> None:
    """★ 2026-11-27：`data.reads` = 累计阅读数，必须摘成 views。

    钉住"微博不公开浏览量"这个被证伪的旧判断 —— 它一直在 statuses/show
    里，只是没人摘。真号实测 5 条 mid 随帖龄递增（14/46/52/51/46）。
    """
    a = WeiboAdapter()
    monkeypatch.setattr(
        "app.infra.http.request_via",
        lambda *_, **__: _Resp({"ok": 1, "data": {
            "comments_count": 1, "attitudes_count": 2, "reads": 46}}))
    got = a._metrics_of(object(), "123", "")
    assert got == {"replies": 1, "likes": 2, "views": 46}


def test_metrics_without_reads_omits_views(monkeypatch) -> None:
    """没有 reads 的旧接口形态不许编 0（0 会被当成"平台不给"污染回流）。"""
    a = WeiboAdapter()
    monkeypatch.setattr(
        "app.infra.http.request_via",
        lambda *_, **__: _Resp({"ok": 1, "data": {
            "comments_count": 1, "attitudes_count": 0, "reads": None}}))
    got = a._metrics_of(object(), "123", "")
    assert "views" not in got


def test_metrics_returns_none_when_ok_is_zero(monkeypatch) -> None:
    """废弃接口的老形态 `ok:0 + errno:404` 必须判"没数据"，不能当零互动。"""
    a = WeiboAdapter()
    monkeypatch.setattr("app.infra.http.request_via",
                        lambda *_, **__: _Resp({"ok": 0, "errno": 404,
                                                "msg": "链接无效"}))
    assert a._metrics_of(object(), "123", "") is None


def test_metrics_returns_none_on_http_error(monkeypatch) -> None:
    a = WeiboAdapter()
    monkeypatch.setattr("app.infra.http.request_via",
                        lambda *_, **__: _Resp({}, status=432))
    assert a._metrics_of(object(), "123", "") is None


def test_metrics_returns_none_on_exception(monkeypatch) -> None:
    """指标是巡检副产物：请求抛异常只留痕，不许把存活判定带崩。"""
    a = WeiboAdapter()

    def boom(*_, **__):
        raise RuntimeError("timeout")

    monkeypatch.setattr("app.infra.http.request_via", boom)
    assert a._metrics_of(object(), "123", "") is None
