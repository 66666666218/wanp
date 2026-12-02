# -*- coding: utf-8 -*-
"""微博开放接口通道的回归测试。

这些用例守的是**判据**,不是实现细节 —— 每一条都对应一个真实会踩的坑:
- 出错也回 200 ⇒ 只看状态码会把拒绝记成成功
- token 过期是"人才能解"的错 ⇒ 标成 needs_human,别让调度器干重试
- 限流不许判死 ⇒ 误判死亡会触发补发,补发才是真浪费额度
- 链接只加一次 ⇒ 拼两次是明显的机器特征
- 日志里不许出现 token ⇒ 报错会回显请求参数
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from app.channels import weibo_open
from app.channels.base import get_channel
from app.channels.weibo_open import TokenBundle, WeiboOpenChannel


class FakeResp:
    def __init__(self, payload: dict | None = None, status: int = 200,
                 text: str = ""):
        self._payload = payload or {}
        self.status_code = status
        self.text = text or str(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _bundle(**kw) -> TokenBundle:
    base = dict(access_token="tok-abc", uid="12345",
                expires_at=time.time() + 86400)
    base.update(kw)
    return TokenBundle(**base)


def _publish(account=None, title="标题", body="正文", url="",
             bundle=None, resp=None, calls=None):
    """打一次 publish,返回 (结果, 发出的请求列表)。"""
    sent: list[tuple] = calls if calls is not None else []

    def fake_request(method, path, params, timeout=20, absolute=False):
        sent.append((method, path, dict(params)))
        return resp if resp is not None else FakeResp({"idstr": "500123"})

    with patch.object(weibo_open, "load_token", lambda a: bundle or _bundle()), \
         patch.object(weibo_open, "_request", fake_request):
        out = WeiboOpenChannel().publish(account, title, body, url=url)
    return out, sent


# ---------------------------------------------------------------- 注册

def test_channel_registered_and_identified() -> None:
    ch = get_channel("weibo")
    assert isinstance(ch, WeiboOpenChannel)
    assert ch.platform == "weibo"
    assert ch.transport == "open", "这一层的 transport 必须是 open,便于日志分辨"


# ---------------------------------------------------------------- 前置门

def test_no_token_means_human_not_retry() -> None:
    """没有 token 不许发请求 —— 一定是 `no_token` + 要人。"""
    out, sent = _publish(bundle=TokenBundle())
    assert out.ok is False
    assert out.error == "no_token"
    assert out.needs_human is True
    assert not sent, "没 token 还打请求 = 白送一次失败"


def test_expired_token_short_circuits() -> None:
    """本地就知道过期,就别去撞接口(留着配额)。"""
    out, sent = _publish(bundle=_bundle(expires_at=time.time() - 10))
    assert out.error == "token_expired"
    assert out.needs_human is True
    assert not sent


def test_expires_at_zero_does_not_guess() -> None:
    """旧数据没记过期时间 → 按"没过期"处理,让第一次请求撞真结果。

    猜一个过期时间比不猜更糟:猜错就把能用的 token 判死了。
    """
    out, sent = _publish(bundle=_bundle(expires_at=0))
    assert sent and out.ok is True


# ---------------------------------------------------------------- 发布

def test_plain_post_hits_statuses_update() -> None:
    _out, sent = _publish(url="")
    _m, path, params = sent[0]
    assert path.endswith("/statuses/update.json")
    assert "url" not in params


def test_link_post_hits_statuses_share() -> None:
    """带链必须走 `statuses/share`,不是把链接塞进 update 的正文。"""
    url = "https://pan.quark.cn/s/abc123"
    _out, sent = _publish(url=url)
    _m, path, params = sent[0]
    assert path.endswith("/statuses/share.json")
    assert params["url"] == url
    assert url in params["status"], "社区实践要求 status 含 url,两者都满足"


def test_link_appears_only_once() -> None:
    """调用方把链接拼进 body 时,不许再加一条。"""
    url = "https://pan.quark.cn/s/abc123"
    _out, sent = _publish(body=f"正文见 {url}", url=url)
    status = sent[0][2]["status"]
    assert status.count(url) == 1


def test_success_keyed_on_id_not_status_code() -> None:
    """出错也回 200 —— 成功判据是响应里有 id/idstr。"""
    out, _ = _publish(resp=FakeResp({"text": "看起来成功但没有 id"}))
    assert out.ok is False
    assert out.error == "unknown"


def test_success_returns_mid_and_url() -> None:
    out, _ = _publish(resp=FakeResp({"id": 500123, "idstr": "500123",
                                     "text": "hi"}))
    assert out.ok is True
    assert out.tid == "500123"
    assert "m.weibo.cn/detail/500123" in out.url


def test_token_error_classified_as_human() -> None:
    out, _ = _publish(resp=FakeResp(
        {"error": "access_token invalid", "error_code": 21332}))
    assert out.ok is False
    assert out.error == "token_expired"
    assert out.needs_human is True


def test_unknown_error_code_is_not_disguised() -> None:
    """没确认过的错误码一律 unknown,不许硬塞进猜的分类。

    硬塞的代价:排查时按"限流"去查,而真实原因是权限没批。
    """
    out, _ = _publish(resp=FakeResp({"error": "什么鬼", "error_code": 99999}))
    assert out.ok is False
    assert out.error == "unknown"
    assert out.needs_human is False


def test_rate_limit_is_not_human() -> None:
    out, _ = _publish(resp=FakeResp({"error": "too many", "error_code": 10023}))
    assert out.error == "rate_limited"
    assert out.needs_human is False, "限流能等,不该叫人"


def test_empty_content_refused_locally() -> None:
    out, sent = _publish(title="", body="")
    assert out.ok is False
    assert out.error == "empty_content"
    assert not sent


def test_long_text_truncated_to_limit() -> None:
    out, sent = _publish(body="字" * (weibo_open.STATUS_MAX + 200))
    assert out.ok is True
    assert len(sent[0][2]["status"]) <= weibo_open.STATUS_MAX


# ---------------------------------------------------------------- 巡检

def _alive(payload: dict, bundle=None):
    def fake_request(method, path, params, timeout=20, absolute=False):
        return FakeResp(payload)
    with patch.object(weibo_open, "load_token", lambda a: bundle or _bundle()), \
         patch.object(weibo_open, "_request", fake_request):
        return WeiboOpenChannel().check_alive(None, "500123")


def test_deleted_post_detected() -> None:
    alive, reason = _alive({"error": "微博不存在", "error_code": 20101})
    assert alive is False
    assert reason == "deleted"


def test_rate_limited_probe_never_kills_post() -> None:
    """限流/权限错一律 probe_failed,不许判死 —— 判死会触发补发。"""
    alive, reason = _alive({"error": "too many", "error_code": 10023})
    assert alive is True
    assert reason == "probe_failed"


def test_token_expired_probe_never_kills_post() -> None:
    alive, reason = _alive({"error": "expired", "error_code": 21332})
    assert alive is True
    assert reason == "probe_failed"


def test_probe_network_error_is_not_death() -> None:
    def boom(*a, **kw):
        raise OSError("network down")
    with patch.object(weibo_open, "load_token", lambda a: _bundle()), \
         patch.object(weibo_open, "_request", boom):
        alive, reason = WeiboOpenChannel().check_alive(None, "1")
    assert alive is True and reason == "probe_failed"


# ---------------------------------------------------------------- 脱敏

@pytest.mark.parametrize("key", ["access_token", "client_secret"])
def test_brief_masks_secrets(key: str) -> None:
    """微博报错会把请求参数回显,原样记日志等于把 token 写进磁盘。"""
    text = f'{{"error":"bad","request":"/2/x.json?{key}=REALSECRET&a=1"}}'
    out = weibo_open._brief(FakeResp({}, text=text))
    assert "REALSECRET" not in out
    assert "***" in out


def test_auth_url_escapes_redirect() -> None:
    url = weibo_open.build_auth_url("key1", "https://a.com/cb?x=1&y=2")
    assert "client_id=key1" in url
    assert "response_type=code" in url
    assert "&y=2" not in url, "回调地址必须整体转义,否则参数会被截断"


# ---------------------------------------------------------------- 评论(顶帖)

def _comment(post_id="500123", text="顶一下", bundle=None, resp=None,
             calls=None):
    sent = calls if calls is not None else []

    def fake_request(method, path, params, timeout=20, absolute=False):
        sent.append((method, path, dict(params)))
        return resp if resp is not None else FakeResp(
            {"id": 9001, "text": text, "status": {"idstr": post_id}})

    with patch.object(weibo_open, "load_token", lambda a: bundle or _bundle()), \
         patch.object(weibo_open, "_request", fake_request):
        out = WeiboOpenChannel().comment(None, post_id, text)
    return out, sent


def test_comment_capability_declared() -> None:
    """顶帖要按**能力位**判,不能靠 `hasattr` 猜 —— 基类有 comment 方法,
    但没实现的平台必须在 can_comment 上说实话。"""
    assert WeiboOpenChannel.can_comment is True


def test_comment_posts_to_create_endpoint() -> None:
    out, sent = _comment()
    assert out.ok is True
    assert out.tid == "9001"
    method, path, params = sent[0]
    assert method == "POST" and path == "/comments/create.json"
    assert params["id"] == "500123"
    assert params["comment"] == "顶一下"
    assert params["access_token"] == "tok-abc"


def test_comment_accepts_detail_url_and_extracts_mid() -> None:
    """上游可能把整条 URL 当标识传进来 —— 自动取最后一段,别指望调用方干净。"""
    out, sent = _comment(post_id="https://m.weibo.cn/detail/500123")
    assert out.ok is True
    assert sent[0][2]["id"] == "500123"


def test_comment_rejects_non_numeric_mid_before_request() -> None:
    """`mblogid`(`Qyj0ifs0m`)必失败 —— 发请求前就挡,省一次配额,
    而且必须标 `bad_target:` + needs_human:这是结构性错误,不是号的病。"""
    out, sent = _comment(post_id="Qyj0ifs0m")
    assert out.ok is False
    assert out.needs_human is True
    assert out.error.startswith("bad_target:")
    assert not sent, "明知会失败的请求不许发出去"


def test_comment_no_token_is_human() -> None:
    out, sent = _comment(bundle=TokenBundle())
    assert out.ok is False and out.error == "no_token"
    assert out.needs_human is True
    assert not sent


def test_comment_expired_token_is_human() -> None:
    out, sent = _comment(bundle=_bundle(expires_at=time.time() - 5))
    assert out.error == "token_expired" and out.needs_human is True
    assert not sent


def test_comment_business_id_required_for_success() -> None:
    """HTTP 200 但没有评论 id ⇒ 不能算成功(微博出错也回 200)。"""
    out, _ = _comment(resp=FakeResp({"text": "ok"}, status=200))
    assert out.ok is False
    assert out.error == "unknown"


def test_comment_permission_error_is_human() -> None:
    """评论 Scope 常常要单独申请:权限类错误要人去看,不是重试。"""
    out, _ = _comment(resp=FakeResp({"error_code": 21332,
                                     "error": "invalid access token"}))
    assert out.ok is False and out.needs_human is True
    assert out.error == "token_expired"


def test_comment_truncates_to_limit() -> None:
    long_text = "顶" * (weibo_open.COMMENT_MAX + 50)
    out, sent = _comment(text=long_text)
    assert out.ok is True
    assert len(sent[0][2]["comment"]) == weibo_open.COMMENT_MAX


def test_comment_empty_text_rejected() -> None:
    out, sent = _comment(text="   ")
    assert out.ok is False and out.error == "empty_content"
    assert not sent
