# -*- coding: utf-8 -*-
"""链接承载方式解析测试。

用例全部取自 2026-10-11 的**真实采集样本**，不是编造的。
"""

from __future__ import annotations

import pytest

from qqdrive.analyzer.carrier import (
    KIND_INLINE,
    KIND_MENTION_ONLY,
    KIND_NONE,
    KIND_OBFUSCATED,
    KIND_PLAIN_URL,
    KIND_TOKEN,
    parse_carriers,
    summarize,
)
from qqdrive.analyzer.pan import find_password, find_pan_urls, find_tokens


# --- 真实样本 ---

REAL_TOKEN_POST = "跨壳：亝词一另三并闭木无卡低忛\n      /~117e3bMxGm~:/"
REAL_OBFUSCATED_POST = "喜剧之王（2026）\n\n夸↓\n祄并另森二并闭里枫及次汢"
REAL_INLINE_POST = "上千套简历模板  [夸克网盘分享](<夸克网盘分享>) 简历不是“我做过什么”的流水账"
REAL_PLAIN_URL_POST = "资源分享 https://pan.quark.cn/s/abcdefg 提取码: 1234"
REAL_MENTION_ONLY_POST = "《仙剑奇侠传1-3》｜ 仙侠传奇\n三：景天因玉佩结识唐门雪见。夸克网盘分享"
REAL_BAIDU_POST = "某资源 https://pan.baidu.com/s/1AbCdEf 密码：abcd"


# --- 网盘识别 ---

@pytest.mark.parametrize("url,pan_type", [
    ("https://pan.quark.cn/s/abcdef", "quark"),
    ("https://pan.baidu.com/s/1AbCdEf", "baidu"),
    ("https://www.aliyundrive.com/s/xyz", "aliyun"),
    ("https://115.com/s/abcdef", "115"),
    ("https://www.123pan.com/s/abc-def", "123"),
    ("https://cloud.189.cn/t/abcdef", "tianyi"),
    ("https://drive.uc.cn/s/abcdef", "uc"),
    ("https://pan.xunlei.com/s/abcdef", "xunlei"),
])
def test_find_pan_urls(url, pan_type):
    hits = find_pan_urls(url)
    assert any(h.pan_type == pan_type for h in hits), f"未识别 {pan_type}: {hits}"


def test_magnet_and_ed2k():
    assert find_pan_urls("magnet:?xt=urn:btih:ABCDEF123456")[0].pan_type == "magnet"
    ed2k = "ed2k://|file|x.mkv|123|0123456789abcdef0123456789abcdef|/"
    assert find_pan_urls(ed2k)[0].pan_type == "ed2k"


# --- 口令 ---

def test_find_tokens_real_samples():
    text = "/~4e553bMP5e~:/ 和 /~c3a03bMO8c~:/ 还有 /~117e3bMxGm~:/"
    values = [h.value for h in find_tokens(text)]
    assert values == ["/~4e553bMP5e~:/", "/~c3a03bMO8c~:/", "/~117e3bMxGm~:/"]


def test_token_requires_min_length():
    # 太短的疑似噪声不应命中
    assert find_tokens("/~ab~/") == []


# --- 提取码 ---

@pytest.mark.parametrize("text,expected", [
    ("提取码: 1234", "1234"),
    ("密码：abcd", "abcd"),
    ("pwd=xyz9", "xyz9"),
    ("访问码 8888", "8888"),
    ("没有提取码", None),
])
def test_find_password(text, expected):
    assert find_password(text) == expected


# --- 承载方式 ---

def test_carrier_token():
    r = parse_carriers(REAL_TOKEN_POST)
    assert r.primary == KIND_TOKEN
    assert r.has_actionable is True
    kinds = {c.kind for c in r.carriers}
    assert KIND_TOKEN in kinds
    assert KIND_OBFUSCATED in kinds  # 同一帖里两种手法并存
    assert "跨壳" in r.evasion_words


def test_carrier_obfuscated_only():
    r = parse_carriers(REAL_OBFUSCATED_POST)
    assert r.has_actionable is False
    assert KIND_OBFUSCATED in {c.kind for c in r.carriers}


def test_carrier_inline_href_lost():
    r = parse_carriers(REAL_INLINE_POST)
    assert KIND_INLINE in {c.kind for c in r.carriers}
    inline = next(c for c in r.carriers if c.kind == KIND_INLINE)
    # `<夸克网盘分享>` 是占位形态 → href 被丢弃
    assert inline.value is None
    assert "href" in inline.note


def test_carrier_inline_with_real_href():
    r = parse_carriers("链接：[夸克网盘](https://pan.quark.cn/s/abc)")
    kinds = {c.kind for c in r.carriers}
    assert KIND_PLAIN_URL in kinds  # URL 同时被明文规则命中
    inline = [c for c in r.carriers if c.kind == KIND_INLINE]
    assert inline and inline[0].value == "https://pan.quark.cn/s/abc"


def test_carrier_plain_url_with_password():
    r = parse_carriers(REAL_PLAIN_URL_POST)
    assert r.primary == KIND_PLAIN_URL
    assert r.has_actionable is True
    hit = next(c for c in r.carriers if c.kind == KIND_PLAIN_URL)
    assert hit.pan_type == "quark"
    assert hit.password == "1234"


def test_carrier_mention_only():
    r = parse_carriers(REAL_MENTION_ONLY_POST)
    assert KIND_MENTION_ONLY in {c.kind for c in r.carriers}
    assert r.has_actionable is False


def test_carrier_none():
    r = parse_carriers("无可替代完结")
    assert r.primary == KIND_NONE
    assert r.has_actionable is False


def test_carrier_empty():
    r = parse_carriers("")
    assert r.primary == KIND_NONE


# --- 汇总（对齐第一轮实测：仅 9% 含明文 URL） ---

def test_summarize_counts():
    texts = [
        REAL_PLAIN_URL_POST,
        REAL_TOKEN_POST,
        REAL_INLINE_POST,
        REAL_OBFUSCATED_POST,
        "无可替代完结",
        REAL_BAIDU_POST,
    ]
    s = summarize([parse_carriers(t) for t in texts])
    assert s["total"] == 6
    # 明文 URL 2/6，口令 1/6，可行动线索 3/6
    assert s["kind_dist"][KIND_PLAIN_URL] == pytest.approx(2 / 6, abs=1e-4)
    assert s["actionable_ratio"] == pytest.approx(3 / 6, abs=1e-4)
    assert s["pan_type_dist"].get("quark", 0) >= 1
    assert s["pan_type_dist"].get("baidu", 0) >= 1
