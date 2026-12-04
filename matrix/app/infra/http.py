# -*- coding: utf-8 -*-
"""★ 统一的 HTTP 出口 —— TLS 指纹 + 全套头 + 代理，**三件套一次配齐**。

## 为什么必须有这一层
协议模式（不开浏览器）下,"我是谁"全靠请求自己声明:
1. **UA / 头**：`identity.load_headers` 给（已补全 sec-fetch-* 等）
2. **TLS 指纹（JA3/JA4）**：**只有 curl_cffi 能给**。requests 走 OpenSSL 默认套件，
   JA3 是 Python 客户端的指纹 —— 你声明 UA 是 Chrome 131、握手却是 Python,
   这一眼就被穿,而且**没有任何报错**,只表现为"号莫名其妙被限流"
3. **出口 IP**：`RequestContext.proxies`

## 为什么以前没接上
`RequestContext.impersonate` 早就按 UA 算出来了（`impersonate_for`），
但适配器用的是 `requests` —— **requests 根本不认 impersonate 这个参数**。
于是"算得对、传不出":典型的假功能。本模块是它的落点。

## 降级纪律
curl_cffi 装不上 / 在本机炸了（Windows 上 CA 路径含非 ASCII 会挂）→
**降级到 requests**：丢 TLS 指纹,但链路不能断。降级会打一条 warning,
别让它静悄悄过去。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path


def _ensure_ascii_cacert() -> str:
    """★ Windows 中文用户名下 curl_cffi **必挂**,必须先修 CA 路径。

    报错长这样:`curl: (77) error adding trust anchors from locations: CAfile:
    C:\\Users\\周万鹏\\...\\cacert.pem` —— libcurl 不接受非 ASCII 的 CA 路径。
    而 curl_cffi 在 **import 时**就把 `DEFAULT_CACERT` 算死了,所以这个修复
    必须跑在 `import curl_cffi` **之前**(放模块顶部,离破坏点最近)。

    做法:把 certifi 的 cacert.pem 复制到一个纯 ASCII 目录,再用
    `SSL_CERT_FILE` / `CURL_CA_BUNDLE` 指过去(curl_cffi 认这三个环境变量)。
    """
    try:
        import certifi

        src = certifi.where()
    except Exception:  # noqa: BLE001
        return ""
    if str(src).isascii():
        return ""
    dst_dir = None
    for cand in (Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Temp",
                 Path(os.path.splitdrive(os.path.expanduser("~"))[0] + r"\Windows\Temp"),
                 Path(r"C:\Windows\Temp")):
        try:
            if not str(cand).isascii():
                continue
            cand.mkdir(parents=True, exist_ok=True)
            dst_dir = cand
            break
        except Exception:  # noqa: BLE001
            continue
    if dst_dir is None:
        return ""
    dst = dst_dir / "wb_cacert.pem"
    try:
        if not dst.exists() or dst.stat().st_size != Path(src).stat().st_size:
            shutil.copyfile(src, dst)
    except Exception:  # noqa: BLE001
        return ""
    for var in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"):
        os.environ.setdefault(var, str(dst))
    return str(dst)


#: 空串 = 路径本来就是 ASCII,不用管
_CA_FIXED = _ensure_ascii_cacert()

from app.infra.context import RequestContext  # noqa: E402
from vendor._compat import get_logger  # noqa: E402

logger = get_logger(__name__)

if _CA_FIXED:
    logger.info("CA 路径含非 ASCII,已复制到 %s 并设 SSL_CERT_FILE", _CA_FIXED)

try:  # pragma: no cover - 依环境而定
    from curl_cffi import requests as _cffi
except Exception:  # noqa: BLE001
    _cffi = None

#: 供测试 monkeypatch(验证 impersonate 真的传下去了,而不是只写了个字段)
CFFI = _cffi

_WARNED_FALLBACK = False


def request(ctx: RequestContext, method: str, url: str,
            headers: dict[str, str] | None = None,
            timeout: int = 15, **kw):
    """发一次请求。`ctx` 决定 UA/头/代理/TLS 指纹,`headers` 是**追加**项。

    返回的响应对象与 requests 的兼容（`.status_code` / `.text` / `.json()`）。
    """
    h = dict(ctx.headers or {})
    if headers:
        h.update(headers)
    base: dict = {"headers": h, "timeout": timeout}
    if ctx.proxies:
        base["proxies"] = ctx.proxies
    base.update(kw)

    if CFFI is not None:
        base["impersonate"] = ctx.impersonate or "chrome"
        # ★ 分发不能用 `getattr(...) or CFFI.request` 那种写法 —— 后半句会
        #   **无条件**访问 `.request`,目标没这个属性就 AttributeError,
        #   然后被下面的 except 当成"curl_cffi 坏了"降级掉(假降级)。
        fn = getattr(CFFI, method.lower(), None)
        try:
            if callable(fn):
                return fn(url, **base)
            req = getattr(CFFI, "request", None)
            if callable(req):
                return req(method.upper(), url, **base)
        except TypeError:
            # 老版本 curl_cffi 的 request 签名不同 → 退回 requests
            pass
        except (AttributeError, ImportError, NotImplementedError) as exc:
            # ★ 只有"**工具本身不可用**"才降级(2026-11-11 收紧):这些是
            #   环境问题(装歪了/没这属性),换成 requests 至少能把请求发出去。
            _warn_fallback(f"curl_cffi 不可用({type(exc).__name__}),本次降级")
        # ★ 连接类异常**不吞、不降级**(2026-11-11):SSLError /
        #   ConnectionReset / Timeout 是"**对方拒了**",不是"工具坏了"。
        #   以前一律降级 → 拿 requests 的默认 OpenSSL 套件再撞一次:
        #   ①指纹更弱(自己就在日志里喊"风控风险上升"),②多一次请求加深风控,
        #   ③把"指纹被拒"掩盖成"连不上"。11-11 贴吧实测就是这个链条:
        #   curl_cffi SSLError → 降级 → ConnectionReset(10054) → 上层只看到
        #   "探不通"。原样抛出,让调用方按 unknown 处理才是诚实的。
    import requests

    base.pop("impersonate", None)
    return requests.request(method.upper(), url, **base)


def get(ctx: RequestContext, url: str, **kw):
    return request(ctx, "GET", url, **kw)


def post(ctx: RequestContext, url: str, **kw):
    return request(ctx, "POST", url, **kw)


def _warn_fallback(msg: str) -> None:
    global _WARNED_FALLBACK
    if not _WARNED_FALLBACK:
        _WARNED_FALLBACK = True
        logger.warning("%s —— TLS 指纹丢失,风控风险上升", msg)


# ============================ 会话复用 ============================

#: ★ 每个"身份"一个长连接会话。key = (UA, impersonate, 代理, 移动端, xhr)
_SESSIONS: dict[tuple, object] = {}
#: 上限。账号多了不能无限涨(一个 session 就是一条连接池)
_SESSIONS_MAX = 128

#: cookie 串 → [(name, value)]。浏览器/RequestsCookieJar 都是这么装的
def _cookie_fp(cookie: str) -> str:
    """cookie 指纹（12 位）。空串给空串 —— 匿名会话共用一个池是对的。"""
    if not cookie:
        return ""
    import hashlib

    return hashlib.sha1(cookie.encode("utf-8", "replace")).hexdigest()[:12]


def _parse_cookie(raw: str) -> list[tuple[str, str]]:
    from http.cookies import SimpleCookie

    out: list[tuple[str, str]] = []
    try:
        sc = SimpleCookie()
        sc.load(raw or "")
        for k, m in sc.items():
            out.append((k, m.value))
    except Exception:  # noqa: BLE001 - cookie 解析失败不该拖垮请求
        for part in (raw or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out.append((k.strip(), v.strip()))
    return out


def session_for(ctx: RequestContext, cookie: str = ""):
    """★ 取该身份的**长连接会话**(没有就建一个)。

    为什么要会话而不是每次单发:
    1. **keep-alive**:浏览器一条 TCP 上发几十个请求;脚本"一次一握手"是
       很显眼的机器特征(而且每次都重做 TLS 握手,指纹采集点更多)
    2. **CookieJar**:浏览器由 jar 按 domain/path 自动带 cookie,还会**响应
       Set-Cookie** 更新会话;手工拼 `Cookie:` 头则永远不更新 ——
       平台刷新会话后我们就一直拿着旧串,表现为"越跑越容易掉线"
    3. **头只在建会话时设一次**,后续请求由会话保持一致(浏览器就是这样)

    ★ 2026-11-18:key 里补 **cookie 指纹**。原来的 key 是
      `(ua, impersonate, proxy, mobile, xhr)` —— **不含账号**。两个号只要
      UA 相同、都没绑代理,就会共用同一个 CookieJar:先建的号被后来的号
      覆盖 cookie,两个账号在同一段连接上轮流失效(表现为"莫名其妙掉登录、
      还互相污染"),而日志里一点异常都没有。cookie 就是身份,身份必须进 key。
    """
    key = (ctx.ua, ctx.impersonate, ctx.proxy_url, ctx.mobile, ctx.xhr,
           _cookie_fp(cookie))
    s = _SESSIONS.get(key)
    if s is None:
        if CFFI is not None and hasattr(CFFI, "Session"):
            try:
                s = CFFI.Session(impersonate=ctx.impersonate or "chrome")
            except Exception:  # noqa: BLE001
                s = None
        if s is None:
            _warn_fallback("会话用不了 curl_cffi,降级 requests")
            import requests

            s = requests.Session()
        s.headers.update(ctx.headers or {})
        if ctx.proxies:
            s.proxies.update(ctx.proxies)
        if len(_SESSIONS) >= _SESSIONS_MAX:
            _SESSIONS.clear()
        _SESSIONS[key] = s
    if cookie:
        for name, val in _parse_cookie(cookie):
            try:
                s.cookies.set(name, val)
            except Exception:  # noqa: BLE001
                s.cookies[name] = val
    return s


def request_via(ctx: RequestContext, method: str, url: str, cookie: str = "",
                headers: dict[str, str] | None = None,
                timeout: int = 15, **kw):
    """走会话发请求(养号 / 发帖 / 巡检都该走这条,而不是 `request`)。"""
    s = session_for(ctx, cookie)
    fn = getattr(s, method.lower(), None)
    if not callable(fn):
        return request(ctx, method, url, headers=headers, timeout=timeout, **kw)
    try:
        return fn(url, headers=headers, timeout=timeout, **kw)
    except TypeError:
        return request(ctx, method, url, headers=headers, timeout=timeout, **kw)
    except Exception as exc:  # noqa: BLE001
        # ★ 会话路径以前**只接 TypeError**:中文用户名下 curl_cffi 抛 SSLError
        #   (CA 路径非 ASCII),养号/发帖/巡检这条主力路会**直接炸**,而
        #   `request()` 那条路有降级 —— 降级纪律漏了主力路径(2026-10-18 实测)。
        _warn_fallback(f"会话请求失败({type(exc).__name__}),本次降级")
        reset_sessions()
        return request(ctx, method, url, headers=headers, timeout=timeout, **kw)


def reset_sessions() -> None:
    """清掉会话缓存(换代理 / 重新登录 / 测试用)。"""
    for s in _SESSIONS.values():
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass
    _SESSIONS.clear()
