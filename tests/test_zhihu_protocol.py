"""知乎纯协议发布的纯函数纪律。

★ 这里只测**不联网**的部分。联网行为靠 `tools/zhihu_draft.py` 手工跑，
  理由：签名的 2015 / 账号 locked 都是环境态，塞进单测只会变成"今天绿明天红"。

几条断言都对应踩过的坑，不是凑覆盖率：
  1. `plain_to_html` 必须转义 `& < >` —— 正文里半个尖括号，浏览器会把后面
     整段当标签吃掉，发出去少一截还不报错。
  2. 零宽字符不能被当空白 strip 掉 —— 那是哈希对抗用的，掉了等于没做。
  3. `traceId` 必须是 `<ms>,<uuid4>` 且**每次不同** —— 写死会撞车。
  4. `classify` 必须把 locked / risk 分开：一个要人过验证，一个换出口重试。
  5. `hybrid.textLength` 是纯文本字数，不是 HTML 长度。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.zhihu_draft import (  # noqa: E402
    ANSWER_COMMENT_PERM,
    _ALREADY_MARKS,
    _text_length,
    build_publish_body,
    classify,
    cookie_val,
    new_trace_id,
    parse_qid,
    plain_to_html,
    typing_seconds_for_body,
    typing_seconds_for_title,
)

ZW = "\u200b"


# ── plain_to_html ────────────────────────────────────────────
def test_paragraphs_split_on_blank_lines():
    html = plain_to_html("第一段\n\n第二段")
    assert html == "<p>第一段</p>\n<p>第二段</p>"


def test_single_newline_merges_into_one_paragraph():
    """知乎正文按空行分段；单个换行是人手动折行，不该变成两个段落。"""
    assert plain_to_html("上句\n下句") == "<p>上句 下句</p>"


def test_leading_trailing_blank_lines_dropped():
    assert plain_to_html("\n\n正文\n\n\n") == "<p>正文</p>"


def test_xml_specials_escaped():
    html = plain_to_html("a < b & c > d")
    assert "&lt;" in html and "&amp;" in html and "&gt;" in html
    assert "<p>a &lt; b &amp; c &gt; d</p>" == html


def test_half_tag_does_not_swallow_rest():
    """`<div` 这种半个标签：转义后不会把后面内容吃进标签里。"""
    html = plain_to_html("<div 后面还有字")
    assert "&lt;div" in html
    assert "后面还有字" in html


def test_zero_width_preserved():
    html = plain_to_html(f"考{ZW}研{ZW}资{ZW}料")
    assert html.count(ZW) == 3


def test_empty_text_gives_empty_html():
    assert plain_to_html("") == ""
    assert plain_to_html("   \n\n  ") == ""


# ── textLength ──────────────────────────────────────────────
def test_text_length_counts_plain_text_only():
    """抓包实证：`<p>26 个字</p>` 的 textLength 正好是 26。"""
    s = "这条内容用于抓取发布接口，请求已被拦截不会真的发出。"
    assert len(s) == 26
    assert _text_length(f"<p>{s}</p>") == 26


def test_text_length_unescapes_entities():
    assert _text_length("<p>a &amp; b</p>") == 5


def test_text_length_ignores_nested_tags():
    assert _text_length("<p><strong>ab</strong></p>") == 2


# ── traceId ─────────────────────────────────────────────────
def test_trace_id_shape():
    """抓包格式：`1794461332790,4b0e3d8f-981e-4949-ad1b-8df3c9836637`。"""
    m = re.fullmatch(r"(\d{13}),([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}"
                     r"-[0-9a-f]{4}-[0-9a-f]{12})", new_trace_id())
    assert m, new_trace_id()


def test_trace_id_never_repeats():
    """写死会撞车：同一个毫秒里连发两条也必须不同。"""
    ids = {new_trace_id() for _ in range(50)}
    assert len(ids) == 50


# ── publish body ────────────────────────────────────────────
def test_publish_body_matches_captured_schema():
    html = "<p>正文</p>"
    body = build_publish_body("2104200000000000001", "标题", html)
    assert body["action"] == "article"
    d = body["data"]
    for key in ("publish", "extra_info", "draft", "commentsPermission",
                "creationStatement", "contentsTables", "commercialReportInfo",
                "appreciate", "hybridInfo", "hybrid", "title"):
        assert key in d, key
    assert d["draft"]["id"] == "2104200000000000001"
    assert d["hybrid"] == {"html": html, "textLength": 2}
    assert d["appreciate"]["tagline"] == ""
    assert d["commercialReportInfo"]["isReport"] == 0


def test_pc_business_params_is_json_string_with_same_title_content():
    """内层是**字符串**，且 title/content 要与外层一致，否则前端会拒。"""
    html = "<p>正文</p>"
    d = build_publish_body("1", "标题", html)["data"]
    inner = json.loads(d["extra_info"]["pc_business_params"])
    assert inner["title"] == "标题"
    assert inner["content"] == html
    assert inner["canReward"] is False
    assert isinstance(d["extra_info"]["pc_business_params"], str)


# ── 归因 ────────────────────────────────────────────────────
def test_classify_locked():
    txt = ('{"error": {"message": "您的账号由于存在异常行为暂时被限制使用。"}}')
    assert classify(403, txt) == ("locked", True)


def test_classify_locked_survives_ascii_escaped_json():
    """★ 知乎真实响应是 ASCII 转义 JSON（`\\u60a8\\u7684...`）。

    这条是实测抓来的原样字符串：不解码就匹配中文关键词，一个字都命中不了，
    归因静默退化成 unknown —— 号被带着"临时限制"的身份一遍遍重试。
    """
    raw = ('{"error": {"message": "\\u60a8\\u7684\\u8d26\\u53f7\\u7531\\u4e8e'
           '\\u5b58\\u5728\\u5f02\\u5e38\\u884c\\u4e3a\\u6682\\u65f6\\u88ab'
           '\\u9650\\u5236\\u4f7f\\u7528\\u3002", "code": 403}}')
    assert classify(403, raw) == ("locked", True)


def test_classify_risk_2015():
    txt = '{"message":"你的网络环境或行为异常，请进行安全验证","code":2015}'
    assert classify(200, txt) == ("risk", True)


def test_classify_route_gone():
    assert classify(405, "405: Method Not Allowed") == ("route-gone", True)


def test_classify_unknown_is_retryable():
    """认不出来的不许当 locked —— 把可重试的失败判成"账号坏了"同样贵。"""
    assert classify(500, "internal error") == ("unknown", False)


# ── 埋点数值 ────────────────────────────────────────────────
def test_typing_seconds_never_zero():
    """`delta_time: 0` 是明牌机器人（UI 自己发 0 是它懒）。"""
    assert typing_seconds_for_title("短") >= 3
    assert typing_seconds_for_body("短") >= 3
    assert typing_seconds_for_body("") >= 3


def test_typing_seconds_grow_with_length():
    short = [typing_seconds_for_title("短标题") for _ in range(20)]
    long = [typing_seconds_for_title("很长" * 20) for _ in range(20)]
    assert max(short) < min(long)


def test_typing_seconds_are_not_constant():
    """恒等于某个值本身就是机器特征。"""
    vals = {typing_seconds_for_body("x" * 300) for _ in range(30)}
    assert len(vals) > 1


# ── cookie ──────────────────────────────────────────────────
def test_cookie_val_picks_exact_name():
    c = "z_c0=AAA; d_c0=BBB; _xsrf=CCC"
    assert cookie_val(c, "d_c0") == "BBB"
    assert cookie_val(c, "_xsrf") == "CCC"


def test_cookie_val_does_not_prefix_match():
    """`d_c0` 不能匹配到 `x_d_c0`。"""
    assert cookie_val("x_d_c0=BAD", "d_c0") == ""


def test_cookie_val_missing_returns_empty():
    assert cookie_val("a=1", "d_c0") == ""


# ── 回答通道(2026-11-12 打通) ───────────────────────────────
def test_answer_comment_perm_is_all_not_anyone():
    """★ 回答接口只认 `all`。传 `anyone` 会 400「不支持的评论设置」。

    这条断言存在的唯一目的：防止以后有人"统一一下"把它改成 `anyone`
    —— 那是文章那条链路的取值，两个域两套，抄过来必挂。
    """
    assert ANSWER_COMMENT_PERM == "all"


def test_parse_qid_accepts_question_url():
    assert parse_qid("https://www.zhihu.com/question/57627301") == "57627301"


def test_parse_qid_accepts_answer_url():
    """回答 URL 里含 qid，同一套正则覆盖。"""
    url = "https://www.zhihu.com/question/57627301/answer/2104213403090867464"
    assert parse_qid(url) == "57627301"


def test_parse_qid_accepts_bare_id():
    assert parse_qid("57627301") == "57627301"


def test_parse_qid_rejects_bare_answer_shortlink():
    """裸 `/answer/{aid}` 抠不出 qid —— 必须返回空，交浏览器跟随 302。

    ★ 这里返回个"猜测值"比返回空危险得多：会拿着错 qid 去发回答。
    """
    assert parse_qid("https://www.zhihu.com/answer/2104213403090867464") == ""


def test_parse_qid_empty_is_empty():
    assert parse_qid("") == ""
    assert parse_qid("   ") == ""


def test_parse_qid_needs_digit_run():
    """`/question/abc` 不是合法 qid，别把字母当 id 传下去。"""
    assert parse_qid("https://www.zhihu.com/question/abc") == ""
    assert parse_qid("https://www.zhihu.com/question/123") == ""   # 太短


def test_already_marks_matches_real_response():
    """"已回答过该问题" 的归因必须命中真实文案（抓包原文）。"""
    text = ('{"error": {"code": 103003, "name": "RepeatedActionException", '
            '"message": "已回答过该问题，创建答案失败"}}')
    assert any(m in text for m in _ALREADY_MARKS)


# ---------------------------------------------------------------------------
# 写路径的"形态"守卫（2026-11-18）
# ---------------------------------------------------------------------------
def test_write_path_goes_through_tls_session() -> None:
    """所有知乎写请求都必须走 `request_via`（curl_cffi 会话），不许裸 requests。

    ★ 为什么这条值得用测试锁死：`requests` 走 OpenSSL 默认套件，JA3/JA4 是
      Python 客户端的指纹 —— 头可以伪装成 Chrome，**握手不能**。这是写路径上
      最硬的自曝，而且**不会报错**，只表现为"号莫名其妙被限流"。
      以前 `_send` 就是裸 `requests`，`RequestContext.request_kwargs()` 根本
      不返回 impersonate（requests 不认这个参数），"算得对、传不出"。
    """
    import inspect

    from tools import zhihu_draft

    src = inspect.getsource(zhihu_draft._send)
    assert "request_via" in src, "写路径必须走 app.infra.http.request_via"
    assert "requests.request" not in src, "不许退回裸 requests（丢 TLS 指纹）"
    # Cookie 必须由会话 CookieJar 带，不许手拼成头：
    # 手拼的头永远不更新，平台一轮换我们就一直拿旧串。
    assert '"Cookie"' not in src, "不许手拼 Cookie 头，交给会话 jar"


def test_session_key_separates_cookies() -> None:
    """会话 key 必须含 cookie 指纹 —— 否则两个号会共用同一个 CookieJar。

    ★ 原 key 是 `(ua, impersonate, proxy, mobile, xhr)`，**不含账号**。
      两个号只要 UA 相同、都没绑代理，就会互相覆盖 cookie：表现为
      "莫名其妙掉登录、还互相污染"，而日志里一点异常都没有。
    """
    from app.infra import http

    http.reset_sessions()
    ctx = http.RequestContext(ua="UA-test")
    a = http.session_for(ctx, "z_c0=AAA; d_c0=1")
    b = http.session_for(ctx, "z_c0=BBB; d_c0=2")
    assert a is not b, "不同 cookie 必须拿到不同会话"
    assert http.session_for(ctx, "z_c0=AAA; d_c0=1") is a, "同一 cookie 要复用"
    http.reset_sessions()


def test_zhihu_like_signs_voters_post() -> None:
    """点赞（赞同）= **签名 POST**，判据看 `success` 不看状态码。

    ★ 2026-11-18 打通。历史 0/8 的真因不是端点坏了，是**没签名**：
      `POST /api/v4/answers/{aid}/voters` 是写接口，要 `x-zse-96`，
      裸 cookie 打过去是 HTTP 500 空响应体。补签名后实测
      200 `{"success":true,"reaction_count":36,"is_upped":true}`。
    ★ 这套接口出错也回 200，只判状态码会把"没赞上"记成"赞了"。
    """
    import inspect

    from app.adapters.zhihu import ZhihuAdapter

    src = inspect.getsource(ZhihuAdapter._like)
    assert "/api/v4/answers/" in src and "/voters" in src
    assert '"type":"up"' in src.replace(" ", ""), "body 必须是 {\"type\":\"up\"}"
    assert "x-zse-96" in src, "投票端点是签名的，不签名必 500"
    assert "sign(" in src
    assert 'data.get("success")' in src, "判据必须是 success 字段"
    assert "status_code in (200, 201)" not in src, "不许只看状态码"


def test_zhihu_follow_hits_members_followers() -> None:
    """关注/取关 = `POST|DELETE /api/v4/members/{uid}/followers`，同样要签名。

    ## 2026-11-19 更正：`follower_count` 不是状态位

    实测（#5，`mark-7-75-63`）：
        POST   → 200 `{"follower_count": 26}`
        DELETE → 200 `{"follower_count": 25}`
    26→25 是**对方粉丝总数**被我们关注/取关造成的 ±1。

    11-18 记成"0/1 状态位"是因为当时用的 `9999999999999` 恰好是一个真实存在、
    只有 1 个粉丝的号 —— 一条误读的数据让"知乎关注进不了池"多卡了一整天。
    旧判据 `want = 1 if POST else 0` 会把**每一次成功**记成失败。

    现在的判据：非 200 / 带 `error` 键 / `follower_count` 不是 int ⇒ 失败；
    能拿到动作前粉丝数就再比一次 ±1（账号出口的匿名读常被 40353 挡，
    拿不到就退化成前者）。
    """
    import inspect

    from app.adapters.zhihu import ZhihuAdapter

    src = inspect.getsource(ZhihuAdapter._member_action)
    assert "/api/v4/members/" in src and "/followers" in src
    assert "x-zse-96" in src
    assert 'data.get("error")' in src, "错误体必须单独判（这个接口出错也回 200）"
    assert 'isinstance(data.get("follower_count"), int)' in src, \
        "判据必须落在「粉丝数是个整数」上，不是 1/0"
    assert 'want = 1 if method' not in src, "旧的 1/0 状态位判据必须消失"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  ✗ {fn.__name__}: {exc}")
        except Exception as exc:                     # noqa: BLE001
            failed += 1
            print(f"  ✗ {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} 通过")
    raise SystemExit(1 if failed else 0)


# ── 限流分类与草稿恢复（2026-11-30）──────────────────────────
def test_classify_rate_limited_from_msg():
    """浏览器路早抓「频率过高」，协议路原先落 unknown 被无谓重试。"""
    txt = json.dumps({"msg": "近期发布频率过高，请24小时后重试"})
    assert classify(403, txt) == ("rate_limited", True)


def test_classify_rate_limited_4031():
    assert classify(4031, "code=4031") == ("rate_limited", True)


def test_classify_rate_limited_ascii_escaped():
    """知乎错误体是 ASCII 转义 JSON，先解码再匹配，否则退化成 unknown。"""
    raw = json.dumps(json.dumps({"msg": "操作频繁"}, ensure_ascii=False))
    assert classify(200, raw) == ("rate_limited", True)


def test_rate_limited_not_swallowed_by_locked():
    """两个文案同时出现时 locked 优先 —— 账号被封比限流严重。"""
    txt = json.dumps({"msg": "账号暂时被限制使用，发布频率过高"})
    assert classify(403, txt)[0] == "locked"


def test_resume_draft_rejects_bad_id():
    """草稿 id 必须数字 —— 拼错 id 发出去只会 404，不该打到平台。"""
    from tools.zhihu_draft import resume_draft

    r = resume_draft(999, "not-a-number")
    assert r["ok"] is False and r["reason"] == "draft-id"
