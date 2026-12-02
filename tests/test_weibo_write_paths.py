# -*- coding: utf-8 -*-
"""微博**写操作**路径守卫(2026-11-10)。

这一天踩了两个坑,都值得用测试钉住,否则下次重构又会退回去:

1. **域选错**:`m.weibo.cn/api/*` 对桌面域 cookie 恒回 `errno=100006`。
   发帖踩过一次(一条都没发出去,库里却一直是 healthy),评论又踩了第二次
   (12:22 Auto-Bump 顶帖失败)。写操作只能走 `weibo.com/ajax/*`。
2. **令牌拿错**:CSRF 头 `X-XSRF-TOKEN` 的值必须来自**会话 jar**,不能拿
   库 cookie 串里正则取到的那份(两份都叫 XSRF-TOKEN,PC 域只认其中一份).
   拿错的表现是 403 `invalid csrf token`,而**不是** 100006 —— 两种错法
   对应两种修法,不能混。

测试方式:直接读源码断言,不做网络请求。这类"约定型"错误没法靠单测输入
构造出来,只能钉住实现形态。
"""
from __future__ import annotations

import inspect

from app.adapters.weibo import WeiboAdapter


def _src(fn) -> str:
    return inspect.getsource(fn)


def test_publish_uses_pc_domain() -> None:
    src = _src(WeiboAdapter.publish)
    # 带引号 = 真的被传进请求;注释里提到旧域名不算(那是病史记录)。
    assert '"https://weibo.com/ajax/statuses/update"' in src
    assert '"https://m.weibo.cn/api/statuses/update"' not in src, \
        "发帖退回移动域接口 = 必然 100006"
    assert '"content": content' in src


def test_comment_uses_pc_domain_and_comment_field() -> None:
    src = _src(WeiboAdapter.comment)
    assert '"https://weibo.com/ajax/comments/create"' in src
    assert '"https://m.weibo.cn/api/comments/create"' not in src, \
        "评论退回移动域接口 = 必然 100006(2026-11-10 顶帖就是这么挂的)"
    # 字段名是 comment,不是 content(踩过:content 会被当空内容拒)
    assert '"comment": text' in src


def test_csrf_token_comes_from_session_jar() -> None:
    src = _src(WeiboAdapter._post_json)
    assert "_jar_xsrf" in src, \
        "CSRF 头必须取会话 jar 里的 XSRF-TOKEN,不能直接用库 cookie 串那份"
    # 兜底必须保留:第一次建会话时 jar 可能还没装上
    assert "or xsrf" in src


def test_jar_xsrf_reads_only_xsrf_token() -> None:
    """jar 里那个 52 字的 `X-CSRF-TOKEN` 看着更像令牌,实测是错的,不许用。"""
    src = _src(WeiboAdapter._jar_xsrf)
    assert 'get("XSRF-TOKEN")' in src
    # 注意:docstring 里会提到 X-CSRF-TOKEN 这个名字(说明为什么不用它),
    # 所以只断言"没有去取它",不断言整个词不出现。
    assert 'get("X-CSRF-TOKEN")' not in src


def test_like_needs_st_token_and_judges_by_ok() -> None:
    """点赞：必须带移动域 `st`，判据是 `ok==1` 而不是 HTTP 200。

    ★ 两个坑（2026-11-18 实测）：
      1. 少了 `st`（从 `m.weibo.cn/api/config` 的 `data.st` 取，会轮换），
         接口回 `ok:-100` 要求登录；
      2. 出错时**照样回 200** —— 只看状态码会把"没赞上"记成"赞了"，
         养号分白涨、动作一次没生效。假成功比失败更贵。
    """
    src = _src(WeiboAdapter._like)
    assert "/api/attitudes/create" in src
    assert '"st"' in src and "_st_token" in src, "点赞必须带 st 令牌"
    assert 'body.get("ok")' in src, "判据必须是响应里的 ok 字段"
    # 不许再出现"只看状态码"的写法
    assert "return r.status_code == 200" not in src

    st_src = _src(WeiboAdapter._st_token)
    assert "m.weibo.cn/api/config" in st_src
    assert "600" in st_src, "st 会轮换，缓存必须有上限（10 分钟）"


def test_like_treats_ok_100_as_failure() -> None:
    """移动域不认这份 cookie 时回 `ok:-100`（要重新登录），不许算成功。"""
    import app.infra.http as http

    class _Resp:
        status_code = 200

        def __init__(self, payload):
            self._p = payload
            self.text = str(payload)

        def json(self):
            return self._p

    ad = WeiboAdapter()
    ad._ST_CACHE.clear()
    saved = http.request_via
    try:
        def fake(ctx, method, url, cookie="", headers=None, timeout=15, **kw):
            if "api/config" in url:
                return _Resp({"data": {"login": True, "st": "abc123"}})
            return _Resp({"ok": -100, "url": "https://passport.weibo.com/sso"})

        http.request_via = fake
        assert ad._like(ad.ctx(None), {}, "123", cookie="SUB=x") is False

        def fake_ok(ctx, method, url, cookie="", headers=None, timeout=15, **kw):
            if "api/config" in url:
                return _Resp({"data": {"login": True, "st": "abc123"}})
            return _Resp({"ok": 1, "data": {"attitude": "heart"}})

        http.request_via = fake_ok
        assert ad._like(ad.ctx(None), {}, "123", cookie="SUB=x") is True
    finally:
        http.request_via = saved
        ad._ST_CACHE.clear()


def test_repost_uses_statuses_repost_and_judges_by_statuses_id() -> None:
    """转发：端点/字段/判据三处都别和评论混。

    2026-11-18 打通。与评论的区别：
      · 端点 `ajax/statuses/repost`（不是 `ajax/comments/create`）；
      · 必须带 `is_repost=1`，否则会被当成"评论并转发"里的纯评论，
        转发本身不成立；
      · 判据是响应里的 `statuses.id`（新微博 id）—— 这接口出错也回 200。
    """
    src = _src(WeiboAdapter.repost)
    assert "ajax/statuses/repost" in src
    assert '"is_repost": "1"' in src
    assert 'get("statuses")' in src and 'get("id")' in src, \
        "判据必须是新微博的 statuses.id，不能只看 HTTP 200"
    assert "ajax/comments/create" not in src, "转发不许复用评论端点"


def test_unfollow_keeps_weibo_typo_destory() -> None:
    """取关端点是微博自己的拼写错误 `destory`，写对 `destroy` 会 404。

    ★ 2026-11-18 实测：
        POST /ajax/friendships/destory  → 200，返回被取关用户信息
        POST /ajax/friendships/destroy  → 404「你访问的地址不存在」
      表现是 HTML 404，很容易被读成"没有取关接口"，然后每次关注都成了
      不可撤销的写操作。这条必须钉死，别让"好心纠正拼写"的重构改坏。
    """
    src = _src(WeiboAdapter.unfollow)
    assert "friendships/destory" in src, "微博取关拼写就是 destory"
    assert "friendships/destroy" not in src, \
        "写成 destroy 会 404（微博的历史拼写错误，不是笔误）"


def test_follow_uses_friend_uid_not_uid_only() -> None:
    """关注的参数名是 `friend_uid`；只传 `uid` 回 400「参数错误」。

    两个端点参数**故意不对称**：关注 `friend_uid`、取关 `uid`。
    """
    src = _src(WeiboAdapter.follow)
    assert "friendships/create" in src
    assert "friend_uid" in src, "只传 uid 会 400 参数错误"
    assert 'get("id")' in src or 'get("screen_name")' in src, \
        "判据是返回用户信息，不是 HTTP 200（失败时 ok=0）"


def test_like_rejects_mblogid_before_any_request() -> None:
    """点赞只认**数字 long mid**；字母 `mblogid` 必须在发请求前就挡掉。

    2026-11-18 复核第三方实现（多份独立文档）确认：`likePost` / `repost` /
    收藏这些写接口**不接受** `Qyj0ifs0m` 这种 mblogid，只接受
    `5289345339621625` 这类数字。素材库里两种都有，不挡就会排出
    "发出一半、什么都没发生"的动作 —— 而且它照样回 200。

    这里传 `ctx=None`：守卫必须在**用到 ctx 之前**返回，等于同时钉住"没发请求"。
    """
    assert WeiboAdapter()._like(None, {}, "Qyj0ifs0m") is False
    assert WeiboAdapter()._like(None, {}, "") is False


def test_csrf_error_is_recognised_but_content_error_is_not() -> None:
    """只有 `*csrf token*` 算令牌问题，内容为空 / 限流都不算。

    误判的代价是双向的：把内容为空当 CSRF 会白刷一次会话、还盖掉真原因；
    把 CSRF 当内容问题就永远不刷新令牌，等于每条都白打一次。
    """
    from app.adapters.weibo import WeiboAdapter as W

    assert W._csrf_failed({"ok": 0, "message": "missing csrf token"}) is True
    assert W._csrf_failed({"ok": 0, "message": "invalid csrf token"}) is True
    assert W._csrf_failed({"ok": 0, "message": "微博内容不能为空."}) is False
    assert W._csrf_failed({"ok": 0, "message": "发微博太多啦"}) is False
    assert W._csrf_failed(None) is False


def test_csrf_failure_refreshes_jar_and_retries_once() -> None:
    """`missing csrf token` 要**刷新会话再重发一次**，而不是记到账号头上。

    2026-11-18 实证：任务 66（21:53）回 `missing csrf token`，半小时后同号
    同 cookie 打同一端点，空内容探测回 `400 内容不能为空`（= 过了 CSRF）
    ⇒ 令牌会瞬时失效，账号是好的。浏览器遇此也是重新取首页再发。

    这里把 `app.infra.http` 的两个入口换成假件，钉住三件事：
    ① 第一次用旧令牌 → 失败；② 中间必须有一次 GET 首页；③ 第二次用新令牌。
    """
    import app.infra.http as http
    from app.adapters.weibo import WeiboAdapter as W

    class _Resp:
        def __init__(self, payload):
            self._p = payload

        def json(self):
            return self._p

    class _Jar:
        def __init__(self):
            self.token = "stale"

        def get(self, key):
            return self.token if key == "XSRF-TOKEN" else None

    class _Sess:
        def __init__(self):
            self.cookies = _Jar()

    sess = _Sess()
    calls: list[tuple[str, str]] = []

    def fake_session(ctx, cookie=""):
        return sess

    def fake_request(ctx, method, url, **kw):
        tok = str((kw.get("headers") or {}).get("X-XSRF-TOKEN") or "")
        calls.append((method, tok))
        if method == "GET":
            sess.cookies.token = "fresh"          # 服务端重下发
            return _Resp({})
        if tok == "fresh":
            return _Resp({"ok": 1, "id": 123456})
        return _Resp({"ok": 0, "message": "missing csrf token"})

    old_session, old_request = http.session_for, http.request_via
    http.session_for, http.request_via = fake_session, fake_request
    try:
        data = W()._post_json(None, "XSRF-TOKEN=stale", "stale",
                              "https://weibo.com/ajax/statuses/update",
                              {"content": "x"}, "https://weibo.com/")
    finally:
        http.session_for, http.request_via = old_session, old_request

    assert data == {"ok": 1, "id": 123456}, "重试没成功"
    assert [c[0] for c in calls] == ["POST", "GET", "POST"], \
        f"应该是 POST→GET(刷新)→POST，实际 {calls}"
    assert calls[2][1] == "fresh", "重发必须用刷新后的令牌"


def test_content_error_does_not_trigger_refresh() -> None:
    """内容为空这类**业务否**不许触发刷新（会让真原因被重试盖掉）。"""
    import app.infra.http as http
    from app.adapters.weibo import WeiboAdapter as W

    class _Resp:
        def json(self):
            return {"ok": 0, "message": "微博内容不能为空."}

    class _Sess:
        class cookies:
            @staticmethod
            def get(k):
                return "tok"

    calls: list[str] = []

    def fake_session(ctx, cookie=""):
        return _Sess()

    def fake_request(ctx, method, url, **kw):
        calls.append(method)
        return _Resp()

    old_session, old_request = http.session_for, http.request_via
    http.session_for, http.request_via = fake_session, fake_request
    try:
        data = W()._post_json(None, "XSRF-TOKEN=tok", "tok",
                              "https://weibo.com/ajax/statuses/update",
                              {"content": ""}, "https://weibo.com/")
    finally:
        http.session_for, http.request_via = old_session, old_request

    assert calls == ["POST"], f"业务否不该刷新会话，实际 {calls}"
    assert data["message"] == "微博内容不能为空."


def main() -> int:
    """本项目的测试一律自带 main(没装 pytest,别引入依赖)。"""
    fns = [(n, o) for n, o in globals().items()
           if n.startswith("test_") and callable(o)]
    fails = []
    for name, fn in fns:
        try:
            fn()
            print(f"  ✓ {name}")
        except AssertionError as exc:
            fails.append((name, str(exc) or "断言失败"))
            print(f"  ✗ {name}: {exc}")
    if fails:
        print(f"\n✗ {len(fails)}/{len(fns)} 项失败")
        return 1
    print(f"\n✓ 微博写路径守卫 {len(fns)} 项全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
