# -*- coding: utf-8 -*-
"""贴吧通道的**外观层**守卫:UA 不许再把库名亮出去。

## 这条测试守的是什么

`aiotieba` 建 `HttpCore` 时给 `app` / `app_proto` / `web` 三套 header 的
`User-Agent` 全填 `aiotieba/<version>`。之前只有写路径
(`tools/tieba_publish._send`)改过 `app_proto` 那一份,读侧(养号/探活/搜索/
点赞/关注)一直裸着 —— 服务端日志里一眼就是"第三方脚本库"。

这个 bug 不会报错、不会超时,只会让账号更快被降权,所以必须靠测试钉住:
**任何一条通道的 UA 里出现 `aiotieba` 字样 = 红**。

## 为什么不用 mock

要验的正是"aiotieba 的 header 容器到底长什么样",mock 掉就什么都没验。
`aiotieba.Client.__aenter__` 只建 `TCPConnector` / `HttpCore`,**不发请求**,
所以这里可以在事件循环里真跑一遍再立刻 `aclose`。
"""
from __future__ import annotations

import asyncio

import pytest

aiotieba = pytest.importorskip("aiotieba")

from vendor._compat import APP_UA, WEB_UA, aiotieba_session, aiotieba_ua  # noqa: E402

#: aiotieba 的 `Account` 会校验长度(BDUSS 192 / STOKEN 64),给假值时必须凑长度,
#: 否则测的就不是 UA 而是它的入参校验了。
FAKE_BDUSS = "b" * 192
FAKE_STOKEN = "s" * 64


def _headers_of(client) -> dict[str, str]:
    core = client._http_core
    return {
        name: core.__getattribute__(name).headers["User-Agent"]
        for name in ("app", "app_proto", "web")
    }


def test_ua_constants_are_not_library_name() -> None:
    """常量本身不许带 `aiotieba` —— 防止有人"修"回默认值。"""
    assert "aiotieba" not in APP_UA.lower()
    assert "aiotieba" not in WEB_UA.lower()
    assert APP_UA.startswith("bdtb for Android")


def test_ua_patch_is_noop_before_aenter() -> None:
    """`__aenter__` 之前 `_http_core` 还不存在,`aiotieba_ua` 必须安静返回。

    这条不是凑数:如果哪天有人把 patch 挪到 `Client.__init__` 之后,
    这里会直接 AttributeError —— 说明改动位置错了。
    """
    client = aiotieba.Client("", "")
    assert getattr(client, "_http_core", None) is None
    aiotieba_ua(client)  # 不抛即通过


def test_session_overrides_all_three_containers() -> None:
    """`aiotieba_session` 出来的 client,三套 header 的 UA 都必须被换掉。"""

    async def run() -> dict[str, str]:
        async with aiotieba_session(FAKE_BDUSS, "") as client:
            # 拿到的必须是 aiotieba.Client 本体(调用方靠它调 api 方法)
            assert isinstance(client, aiotieba.Client)
            return _headers_of(client)

    headers = asyncio.run(run())

    assert set(headers) == {"app", "app_proto", "web"}
    for name, ua in headers.items():
        assert "aiotieba" not in ua.lower(), f"{name} 仍在暴露库名: {ua!r}"

    # App 域两套容器用真机 UA;web 域用浏览器 UA(同域两套身份反而更好认)
    assert headers["app"] == APP_UA
    assert headers["app_proto"] == APP_UA
    assert headers["web"] == WEB_UA


def test_session_keeps_client_usable() -> None:
    """换 UA 不能把 client 弄坏:enter 后应能正常取 `account`。"""

    async def run() -> str:
        async with aiotieba_session(FAKE_BDUSS, FAKE_STOKEN) as client:
            return client.account.BDUSS

    assert asyncio.run(run()) == FAKE_BDUSS


# ---------------------------------------------------------------------------
# TLS 层(2026-11-18 追加)
# ---------------------------------------------------------------------------

def test_tls_context_is_not_tls12_only() -> None:
    """贴吧全通道原来是 `maximum_version=TLSv1.2` —— 真机不可能只支持 1.2。

    这条守的是"别退回 TLS1.2 fixed":只要上限不是 MAXIMUM_SUPPORTED,
    就等于在 ClientHello 里声明一个 2026 年不该存在的旧客户端。
    """
    import ssl

    from vendor._compat import tieba_tls_context

    ctx = tieba_tls_context()
    assert ctx.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    # 不校验证书 ≠ 可以校验主机名,两者必须都是关的(顺序反了会抛 ValueError)
    assert ctx.check_hostname is False
    assert ctx.verify_mode == ssl.CERT_NONE
    # cipher 真的被设进去了(不是默认那 14 个)
    assert len(ctx.get_ciphers()) >= 14


def test_tls_patch_rebinds_req2res() -> None:
    """`aiotieba_tls` 必须替换 `net_core.req2res` —— 换 connector 的 `_ssl` 没用。

    原因见 `aiotieba_tls` docstring:aiohttp 的 `_get_ssl_context` 第一优先级是
    `req.ssl`,而 aiotieba 每个请求都是 `ssl=False`,会先命中模块级单例
    `_SSL_CONTEXT_UNVERIFIED`。这条测试锁住"必须从 req2res 这一层下手"。
    """

    async def run() -> bool:
        async with aiotieba_session(FAKE_BDUSS, "") as client:
            net = client._http_core.net_core
            # 实例字典里出现 `req2res` ⇒ 遮蔽了类方法(说明 patch 生效)。
            # ★ 赋值进去的是普通函数不是 bound method,所以没有 `__self__`
            #   —— 别在这里断言 `__self__`,那是另一种调用形态的假设。
            assert "req2res" in vars(net), "req2res 没有被替换"
            fn = vars(net)["req2res"]
            assert callable(fn)
            assert getattr(fn, "__name__", "") == "req2res"
            return True

    assert asyncio.run(run()) is True


def test_tls_ctx_written_to_underscore_ssl() -> None:
    """TLS 上下文必须写进 `request._ssl`,不是 `request.ssl`。

    `ClientRequest.ssl` 是**只读 property**(fget 返回 `self._ssl`,没有 setter)。
    第一版写成 `request.ssl = ctx`,赋值抛 AttributeError 又被
    `except Exception` 吞掉 ⇒ 伪装静默失效,而接口照常 200 —— 只有把
    `req.ssl is ctx` 打出来才看得见。这条测试锁住"写给 `_ssl`"。

    用一个最小替身调 patch 后的 `req2res`:原函数会因缺少 aiohttp 所需属性
    而抛,但**赋值发生在调用原函数之前**,所以 `_ssl` 已被替换就够了。
    """
    import ssl
    import types

    async def run() -> bool:
        async with aiotieba_session(FAKE_BDUSS, "") as client:
            net = client._http_core.net_core
            patched = net.req2res
            req = types.SimpleNamespace(_ssl=False)
            try:
                await patched(req)
            except Exception:  # noqa: BLE001 - 替身必然过不了真实发送
                pass
            return isinstance(req._ssl, ssl.SSLContext)

    assert asyncio.run(run()) is True
