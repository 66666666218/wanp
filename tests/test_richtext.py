# -*- coding: utf-8 -*-
"""富文本解析测试。

结构取自 2026-10-11 纯协议实测的真实响应（feed B_57f9c96abe10...）。
"""

from __future__ import annotations

import pytest

from qqdrive.analyzer.richtext import extract_from_feed, parse_richtext

# 真实响应片段：正文含一条夸克网盘超链接
REAL_FEED = {
    "id": "B_57f9c96abe1009001441152186970814150X60",
    "feedType": 1,
    "createTime": "1791621463",
    "contents": {
        "contents": [
            {"type": 1, "textContent": {"text": "现在就出发4 更新10.10期【4K高码】 第一期\n"}},
            {"type": 1, "textContent": {"text": "链接："}},
            {
                "type": 3,
                "patternId": "2",
                "urlContent": {
                    "displayText": "夸克网盘分享",
                    "type": 10,
                    "url": "https://pan.quark.cn/s/58de868a4965",
                },
            },
            {"type": 1, "textContent": {"text": " "}},
        ]
    },
    # 标题里的链接已被服务端降级为纯文本
    "title": {"contents": [
        {"type": 1, "textContent": {"text": "现在就出发4 更新10.10期【4K高码】 第一期\n链接：[链接] "}}
    ]},
}


def test_parse_real_feed_segments():
    rt = extract_from_feed(REAL_FEED)
    assert len(rt.segments) == 4
    kinds = [s.kind for s in rt.segments]
    assert kinds == ["text", "text", "url", "text"]


def test_real_feed_url_extracted():
    rt = extract_from_feed(REAL_FEED)
    assert len(rt.urls) == 1
    u = rt.urls[0]
    assert u.url == "https://pan.quark.cn/s/58de868a4965"
    assert u.text == "夸克网盘分享"
    assert u.url_type == 10
    assert u.pan_type == "quark"      # type=10 → 夸克


def test_real_feed_text_restored():
    rt = extract_from_feed(REAL_FEED)
    assert rt.text == "现在就出发4 更新10.10期【4K高码】 第一期\n链接：夸克网盘分享 "


def test_title_link_is_server_side_degraded():
    """标题里的链接服务端就降级成 [链接] 文本，任何通道都拿不到。"""
    rt = parse_richtext(REAL_FEED["title"])
    assert rt.urls == []
    assert "[链接]" in rt.text


def test_unknown_url_type_falls_back_to_domain_guess():
    node = [{"type": 3, "urlContent": {"displayText": "x", "type": 99,
                                       "url": "https://pan.baidu.com/s/1AbC"}}]
    rt = parse_richtext(node)
    assert rt.urls[0].pan_type == "baidu"


def test_at_and_topic():
    node = [
        {"type": 2, "atContent": {"user": {"id": "1441152xxxx", "nick": "小明"}}},
        {"type": 8, "topicContent": {"topicName": "影视", "topicId": "1"}},
        {"type": 4, "emojiContent": {"name": "笑脸", "type": 1}},
    ]
    rt = parse_richtext(node)
    assert rt.at_users == ["1441152xxxx"]
    assert rt.topics == ["影视"]
    assert [s.kind for s in rt.segments] == ["at", "topic", "emoji"]


def test_parse_accepts_list_or_wrapper():
    items = [{"type": 1, "textContent": {"text": "hi"}}]
    assert parse_richtext(items).text == "hi"
    assert parse_richtext({"contents": items}).text == "hi"


def test_parse_handles_empty_and_none():
    assert parse_richtext(None).text == ""
    assert parse_richtext({}).text == ""
    assert parse_richtext([]).urls == []


@pytest.mark.parametrize("url,pan", [
    ("https://pan.quark.cn/s/abc", "quark"),
    ("https://pan.baidu.com/s/abc", "baidu"),
    ("https://www.aliyundrive.com/s/abc", "aliyun"),
    ("https://cloud.189.cn/t/abc", "tianyi"),
    ("https://example.com/x", "unknown"),
])
def test_guess_pan_by_domain(url, pan):
    rt = parse_richtext([{"type": 3, "urlContent": {"displayText": "x", "url": url}}])
    assert rt.urls[0].pan_type == pan
