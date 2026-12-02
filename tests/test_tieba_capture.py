# -*- coding: utf-8 -*-
"""抓包工具：从网络包正文里提取 BiocFacade 过关 token `stk`（docs §20）。

钉的坑：
1. field 13 的答案已定案 = stk，三种常见封法（JSON / 表单 / proto 文本）
   都要能摘出来，否则 hook 没截到时兜底失效，又回到"没实证"。
2. 不能误抓：`vcode_md5`、`stk_type` 之类相似键不能当 stk 交回去 ——
   填错编码只会换一个 errno=5，白费一次写请求。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.tieba_capture_vcode import extract_stk_from_text as ext  # noqa: E402


def test_json_stk():
    assert ext('{"pass":true,"stk":"abc123XYZ_0099","v":"1.0"}') == "abc123XYZ_0099"


def test_json_stk_with_spaces():
    assert ext('{ "stk" : "S0me-Long_Token==" }') == "S0me-Long_Token=="


def test_form_stk():
    assert ext("ak=tb_client&stk=formtoken12345&v=1") == "formtoken12345"


def test_proto_text_stk():
    assert ext("stk: PROTO_TOKEN_abcdefghijklmnop") == "PROTO_TOKEN_abcdefghijklmnop"


def test_empty_inputs():
    assert ext("") == ""
    assert ext(None) == ""  # noqa: LG001 - 纯函数对 None 也要稳


def test_no_false_positive_from_vcode_md5():
    """vcode_md5 / stk_type 不是答案，不能误摘。"""
    assert ext('{"vcode_md5":"a203cTAfAD9aeW","vcode_type":"6"}') == ""
    assert ext("stk_type=6&vcode_md5=xxx") == ""


def test_first_match_wins():
    """多枚 token 只取第一枚，不做语义猜测。"""
    assert ext('{"stk":"FIRST_TOKEN_1111","other":{"stk":"SECOND_TOKEN_2222"}}') == "FIRST_TOKEN_1111"
