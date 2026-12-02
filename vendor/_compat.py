# -*- coding: utf-8 -*-
"""vendor 包的**去耦垫片** —— 替换掉 redian 那边的 `app.utils` 依赖。

从 `D:\\code\\redian` 搬过来的模块原本 `from app.utils import get_logger`
(以及 `from app.utils.asyncrun import run_async`)。本项目没有 `app.utils` 那套,
用本模块顶上,**其余代码逐字不改**。

★ 为什么单独成一个文件而不是在各自模块里就地定义:
  改一个 import 比改 N 份代码安全,而且将来跟上游 diff 时,
  差异只有 import 行 —— 一眼能看出"上游有没有动过逻辑"。
"""
from __future__ import annotations

import asyncio
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

_LOGGER_PREFIX = "vendor."


#: ★ 采集正文保留长度(2026-10-19)。原来三家都截到 255 字 —— 而
#:   **提取码几乎都落在 255 字之后**,于是只采到链接、采不到码,
#:   转存时一律报"分享页解析失败: uk=True files=0"(看着像链接失效)。
#:   实测一篇知乎文章 300-1200 字才够把 5-8 条链各自的码都带上。
#:   1200 是折中:够覆盖多链帖,又不会把库里塞满整篇文章。
SNIPPET_MAX = 1200


def get_logger(name: str = "") -> logging.Logger:
    """与 redian `app.utils.get_logger` 同签名的替身。

    ⚠️ `vendor.` 前缀**只给 vendor 自己的模块加**。本项目的 `app.*` / `tools.*`
    也复用这个工厂(为了不引入第二套日志配置),不加区分会打出
    `vendor.app.services.xxx` 这种双重前缀,看日志的人会以为那是 vendor 的代码。
    """
    if not name:
        return logging.getLogger("vendor")
    if name.startswith("vendor."):
        return logging.getLogger(name)          # 已经是 vendor.*,别叠成 vendor.vendor.*
    if name.split(".")[0] in ("app", "tools", "tests", "config"):
        return logging.getLogger(name)
    return logging.getLogger(f"{_LOGGER_PREFIX}{name}")


def _default_logging() -> None:
    """没配置过 logging 时给一个能看的默认输出(避免脚本模式下日志全丢)。"""
    root = logging.getLogger()
    if root.handlers:
        return
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s",
                                     "%H:%M:%S"))
    root.addHandler(h)
    root.setLevel(logging.INFO)


#: 节流日志的时间账本:key → 上次放行的 monotonic 时间
_THROTTLE_TS: dict[str, float] = {}


def throttled_log(logger: logging.Logger, level: int, key: str,
                  msg: str, *args, every_s: float = 1800.0) -> None:
    """同一 key 的日志每 `every_s` 秒最多放行一条(2026-11-04 告警降噪)。

    动机(日志频次实测):迅雷配额失败一天 312 条 ERROR、夸克「缓存里没有」
    一轮刷 10 条 WARNING、百度配额门一轮重复打印 —— 都是**同一原因每条
    资源报一遍**,把真告警淹死。改用本函数:原因没变就 30 分钟说一次。
    ★ 只压重复原因,不同 key 各自独立计数,不吞新问题。
    返回 True = 本条放行(False = 被节流掉了)—— 需要附带堆栈等重载荷时,
    调用方可以 `if throttled_log(...): logger.exception(...)`。
    """
    import time as _t

    now = _t.monotonic()
    if now - _THROTTLE_TS.get(key, 0.0) < every_s:
        return False
    _THROTTLE_TS[key] = now
    logger.log(level, msg, *args)
    return True


def aiotieba_proxy(proxy_url: str = ""):
    """★ 本项目新增(上游没有):`aiotieba.Client(proxy=…)` 的参数构造。

    上游匿名采集走本机出口;本项目要"一号一 IP",出口必须能指定(见
    `app/services/egress.py`)。不传 → `False`(aiotieba 默认 = 不走代理),
    **上游调用行为不变**。
    """
    if not proxy_url:
        return False
    import aiotieba

    return aiotieba.ProxyConfig(proxy_url)


#: 真机 App UA(2026-11-18)。aiotieba 的 `app` / `app_proto` / `web` **三套 header
#: 默认全发 `aiotieba/4.8.2`** —— 等于每个请求头里都盖一个"我是第三方脚本库"的章。
#: `tools/tieba_publish.py` 早就把**写路径**换成真机 UA 了,但那只覆盖 `app_proto`
#: 一处;读侧(养号/探活/搜索/点赞/关注)一直裸着,是全链路里最明显的机器人指纹。
APP_UA = "bdtb for Android 22.12.1.0"

#: 浏览器 UA —— 只给走 `pack_web_get_request` 的少量 web 域接口用。
#: 给 `tieba.baidu.com` 配 App UA 是另一种不自洽(同域两套身份),所以分开。
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def aiotieba_ua(client) -> None:
    """把 client 的三套 header 容器 UA 换成真机 / 浏览器 UA。

    ★ **必须在 `__aenter__` 之后调**:`HttpCore` 是 `Client.__aenter__` 里才构造的,
    在 `__init__` 之后动 `_http_core` 只会摸到 `None`(属性还不存在)。
    """
    core = getattr(client, "_http_core", None)
    if core is None:
        return
    for name, ua in (("app", APP_UA), ("app_proto", APP_UA), ("web", WEB_UA)):
        headers = getattr(getattr(core, name, None), "headers", None)
        if isinstance(headers, dict):
            headers["User-Agent"] = ua


#: Chrome 的 TLS1.2 cipher 顺序(去掉 TLS1.3 专属套件 —— `set_ciphers` 只管 <=1.2)。
#: ★ 顺序本身是 JA3 的一部分:同一组套件换个顺序就是另一个指纹。
CHROME_CIPHERS = ":".join((
    "ECDHE-ECDSA-AES128-GCM-SHA256",
    "ECDHE-RSA-AES128-GCM-SHA256",
    "ECDHE-ECDSA-AES256-GCM-SHA384",
    "ECDHE-RSA-AES256-GCM-SHA384",
    "ECDHE-ECDSA-CHACHA20-POLY1305",
    "ECDHE-RSA-CHACHA20-POLY1305",
    "ECDHE-RSA-AES128-SHA",
    "ECDHE-RSA-AES256-SHA",
    "ECDHE-ECDSA-AES128-SHA",
    "ECDHE-ECDSA-AES256-SHA",
    "AES128-GCM-SHA256",
    "AES256-GCM-SHA384",
    "AES128-SHA",
    "AES256-SHA",
))


def tieba_tls_context():
    """贴吧(aiohttp 通道)的 TLS 上下文:**放开 1.3** + Chrome 顺序 cipher。

    ## 为什么必须自己造一个

    aiotieba 在 `Client.__aenter__` 里把 SSLContext 写死成
    `minimum_version=TLSv1.2, maximum_version=TLSv1.2` —— 也就是说贴吧
    **全通道**(读+写)在 ClientHello 里声明"我只支持 TLS 1.2"。
    实测 JA4 = `t12d148`(14 cipher / **8 个扩展**),而真机 OkHttp 走 1.3、
    Chrome 是 `t13d1516h2`。

    这不是"伪装得不够像",是**声明了一个过时的客户端能力**:2026 年还在
    只支持 TLS1.2 的客户端,在真实流量里几乎不存在。

    ## 追不平的一项(别以为是没做)

    **HTTP/2**。aiohttp 不支持 h2,协商到 h2 会直接坏掉,所以这里
    **不设 ALPN h2**。真机 OkHttp 是 `h2` —— 这一项属于传输层能力,
    不换客户端就补不上。

    ## 顺序不能反

    `PROTOCOL_TLS_CLIENT` 默认 `check_hostname=True` + `CERT_REQUIRED`,
    必须**先** `check_hostname = False` **再** `verify_mode = CERT_NONE`,
    反过来赋值会抛 `ValueError`。把两个当构造参数传也不保险(探针第一版
    就是这么踩的,证书校验失败)。
    """
    import ssl

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.MAXIMUM_SUPPORTED
    try:
        ctx.set_ciphers(CHROME_CIPHERS)
    except ssl.SSLError:  # pragma: no cover - 老 OpenSSL 可能不认某个套件
        pass                    # 不认就保留默认套件,别让建连直接失败
    return ctx


_TLS_WARNED = False


def _warn_tls_once(exc: BaseException) -> None:
    """TLS 上下文注入失败时**只报一次**,绝不静默。

    ★ 教训:第一版写的是 `except Exception: pass`,于是 `request.ssl = ctx`
      撞上只读 property 后被吞掉,伪装静默失效 —— 而请求照常 200 返回,
      看日志一切正常。这种"看起来没问题"的失败最难查,所以失败必须留痕。
    """
    global _TLS_WARNED
    if _TLS_WARNED:
        return
    _TLS_WARNED = True
    logging.getLogger(__name__).warning(
        "贴吧 TLS 上下文注入失败(回落到 aiotieba 默认的 TLS1.2 形态): %s: %s",
        type(exc).__name__, exc)


def aiotieba_tls(client) -> None:
    """把 client 所有请求的 TLS 上下文换成 `tieba_tls_context()`。

    ## 为什么要 patch `req2res` 而不是换 connector 的 `_ssl`

    aiotieba 每个请求都是 `ClientRequest(..., ssl=False)`,而 aiohttp 的
    `TCPConnector._get_ssl_context` **第一优先级是 `req.ssl`**:

        if not req.is_ssl(): return None
        sslcontext = req.ssl
        if isinstance(sslcontext, ssl.SSLContext): return sslcontext
        if sslcontext is not True: return _SSL_CONTEXT_UNVERIFIED   # ← ssl=False 落到这里

    也就是说只换 `connector._ssl` 完全无效(请求自带的 `ssl=False` 会先命中
    模块级单例 `_SSL_CONTEXT_UNVERIFIED`)。而 `req2res` 是**所有请求的唯一
    收口**(`send` 内部也调它;96 处 `net_core.send` + 1 处直接 `req2res`,
    覆盖全),在那里把 `request._ssl` 换成我们的 context 最省事、也最可解释。
    """
    core = getattr(client, "_http_core", None)
    if core is None:
        return
    net = getattr(core, "net_core", None)
    orig = getattr(net, "req2res", None)
    if net is None or orig is None:  # pragma: no cover - 上游结构变了
        return
    ctx = tieba_tls_context()

    async def req2res(request, *args, **kwargs):
        # ★ 必须写 `_ssl`,不能写 `ssl` —— `ClientRequest.ssl` 是**只读 property**
        #   (fget 返回 `self._ssl`,没有 setter)。第一版写成 `request.ssl = ctx`
        #   被 `except Exception` 吞掉,伪装静默失效、接口照常返回,
        #   只有把 `req.ssl is ctx` 打出来才看得见。**静默失败比报错贵。**
        try:
            request._ssl = ctx
        except Exception as exc:  # noqa: BLE001 - 设不上就按原样发,但要留痕
            _warn_tls_once(exc)
        return await orig(request, *args, **kwargs)

    net.req2res = req2res


@asynccontextmanager
async def aiotieba_session(bduss: str = "", stoken: str = "", proxy_url: str = ""):
    """建 aiotieba 客户端的**唯一入口**:出口走该号代理,UA 换成真机,TLS 拉平。

    用法与 `async with aiotieba.Client(...) as client` 完全一致。
    新增它的理由只有一条:**别再有第 N 个地方忘记改外观**。
    """
    import aiotieba

    client = aiotieba.Client(bduss, stoken, proxy=aiotieba_proxy(proxy_url))
    async with client:
        aiotieba_ua(client)
        aiotieba_tls(client)
        yield client


#: 跑 `asyncio.run` 的专用线程。aiotieba 是 asyncio 库,而调用方是同步代码;
#: 直接从**已经在跑事件循环的协程**里调 `asyncio.run` 会抛,所以挪到独立线程。
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vendor-async")


def run_async(coro, timeout: float | None = None):
    """在**独立线程**里 `asyncio.run(coro)`,阻塞拿结果。

    ★ 与 redian `app.utils.asyncrun.run_async` 的关键一致点:**超时要抛,不要静默返回 None**。
    静默 None 会让"接口超时"被上层读成"没有数据",那是假阴性 —— 本仓栽过。
    """
    def _run():
        return asyncio.run(coro)

    fut = _EXECUTOR.submit(_run)
    try:
        return fut.result(timeout=timeout)
    except TimeoutError as exc:  # Python 3.11+ concurrent.futures 抛这个
        fut.cancel()
        raise TimeoutError(f"run_async 超时({timeout}s)") from exc
    except Exception as exc:  # noqa: BLE001 - 其余原样抛出,不吞
        if isinstance(exc, TimeoutError):
            fut.cancel()
        raise


def to_dt(value: object):
    """与 redian `app.utils.timeutil.to_dt` 同语义的替身(2026-10-25 补)。

    上游 `tieba_search._pub_ts` 有一处**函数体内**的 `from app.utils.timeutil
    import to_dt` —— 抽取规则的静态检查一直没报它,是因为它是**运行时导入**
    (和 baidupan_transfer 那个 `__import__` 同一族)。vendor 不许 import app.*,
    所以把 `to_dt` 搬进垫片。**逻辑逐字照抄**,注释保留:

    接受的形态:`datetime` 原样;数字/数字串 = epoch 秒;ISO 串(含 `Z`);
    微博的 RFC-2822 风格 `Sun Oct 18 10:51:12 +0800 2026`。
    ★ 带 Z/偏移的 ISO 串是 UTC 墙钟,必须 `astimezone()` 转本地再抹 tz
    (否则发布时段×阅读、近 N 天过滤整体偏一个时区 —— 上游踩过)。
    ★ Windows 上 `to_dt(0)` → 1970 的 `.timestamp()` 会抛 `OSError`,
    调用方(`_pub_ts`)已提前把 0 当"没有"返回。
    """
    from datetime import datetime

    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value)
        s = str(value).strip()
        if not s:
            return None
        if s.isdigit():
            return datetime.fromtimestamp(int(s))
        try:
            return datetime.fromisoformat(
                s.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
        except ValueError:
            # ★ 微博的 created_at 不是 ISO(上游 2026-10-18 实测):单独认 RFC-2822
            return datetime.strptime(
                s, "%a %b %d %H:%M:%S %z %Y").astimezone().replace(tzinfo=None)
    except (ValueError, OSError, TypeError):
        return None
