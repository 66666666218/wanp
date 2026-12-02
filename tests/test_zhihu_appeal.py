# -*- coding: utf-8 -*-
"""知乎 unhuman 申诉通道的纯函数守卫（2026-11-18）。

只钉**踩过的坑**，不打网络：

1. `img_base64` 带换行 + `data:image/png;base64,` 前缀 —— 直接解码必炸
2. `redirect_url` 整段 encodeURIComponent 过，还原后含中文/换行 ——
   直接当 header 非法（curl 抛 "Invalid header value"）
3. `type` 必须能取出来：只有验证码类能自助过，`imfrozen` 必须人工
"""
from __future__ import annotations

import base64

import pytest

from tools.zhihu_unhuman import (UNHUMAN, b64_to_bytes, block_type_of,
                                 referer_of)

RAW = b"\x89PNG\r\n\x1a\nfake-png-body"


def test_b64_tolerates_newlines_and_data_uri_prefix() -> None:
    """真实的 `img_base64` 长这样（中间有换行、带 data-uri 前缀）。"""
    b64 = base64.b64encode(RAW).decode()
    wrapped = "data:image/png;base64," + "\n".join(
        b64[i:i + 16] for i in range(0, len(b64), 16))
    assert b64_to_bytes(wrapped) == RAW


def test_b64_rejects_empty() -> None:
    """没有图就明确抛错 —— 别静默返回空字节写一个 0 字节 png 出去。"""
    with pytest.raises(ValueError):
        b64_to_bytes("")


def test_referer_from_encoded_redirect_is_header_safe() -> None:
    """`redirect_url` 是 encodeURIComponent 过的，referer 必须重新编码成 ASCII。"""
    redirect = ("/account/unhuman%3Ftype%3Dimfrozen%26message%3D"
                "%E6%82%A8%E5%A5%BD%EF%BC%8C%E6%82%A8%E7%9A%84%E5%B8%90%E5%8F%B7"
                "%0A%20%20%20%20%E5%A6%82%E6%9C%89%E7%96%91%E9%97%AE")
    ref = referer_of(redirect)

    assert ref.startswith("https://www.zhihu.com/account/unhuman?")
    assert "type=imfrozen" in ref
    # 关键：header 值必须全是 ASCII —— 中文和换行留在里面会让请求直接发不出去
    assert ref.isascii(), "referer 里还有非 ASCII（中文没编码）"
    assert "\n" not in ref
    # `%3F` 是编码过的"问号"，还原后不该再出现（否则 query 拼不起来）
    assert "%3F" not in ref


def test_referer_falls_back_when_redirect_is_not_unhuman() -> None:
    """拿不到 unhuman 页就退回通用页 —— 不能拼出半个 URL 当 referer。"""
    assert referer_of("") == UNHUMAN
    assert referer_of("/signin?next=%2F") == UNHUMAN


def test_block_type_picks_real_type() -> None:
    """`type` 是"该不该继续试"的判据，不能被后面的 message 干扰。"""
    encoded = ("/account/unhuman%3Ftype%3Dimfrozen%26message%3D"
               "%E5%BC%82%E5%B8%B8%E6%B5%81%E9%87%8F")
    assert block_type_of(encoded) == "imfrozen"
    assert block_type_of("/account/unhuman?type=Q8J2L3") == "Q8J2L3"
    assert block_type_of("") == "?"
