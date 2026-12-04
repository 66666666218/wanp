# -*- coding: utf-8 -*-
"""本地代理转发桥 —— 把"带认证的上游代理"变成"本机免认证代理"。

## 为什么需要这个文件(2026-10-19 真号 + 真代理实测)

现象:#1 绑了代理后养号 **6 个 browse 全失败**,而 #2 走本机全成功。
排查三步:
1. `curl -x http://user:pass@host:port https://www.zhihu.com` → **302,通**
2. `chromium(proxy={"server":..., "username":..., "password":...})` 打
   `https://www.zhihu.com` → **25s 超时**
3. 同一浏览器打 `http://ip-api.com/json` → **200,而且出口确实是代理 IP**

⇒ 代理本身没坏、认证也没错,**只有 HTTPS(CONNECT 隧道)走不通**。
Playwright 对 SOCKS5 更是直接拒绝带认证
(`Browser does not support socks5 proxy authentication`)。

根因:chromium 的 CONNECT 请求带 `Proxy-Authorization` 在这个代理上不被接受
(收到 407 后不重试),而 curl/libcurl 会重试。**这是浏览器端的行为差异,
不是代理配置错**。

## 解法

本机起一个**极简 HTTP 代理**(标准库,零依赖):
- 监听 `127.0.0.1:<随机端口>`,**不收认证**;
- 收到 `CONNECT host:port` → 自己连上游、带 `Proxy-Authorization` 发 CONNECT,
  成功后双向 pipe;
- 收到普通 HTTP 请求 → 原样转发到上游(补上认证头)。

chromium 只跟本机说话(免认证),认证由我们这一侧补 —— 对浏览器完全透明。

★ 只用标准库,不引新依赖;上游只支持 `http(s)://`(socks5 上游需要另写,
  而且 Playwright 本来就不支持 socks5 认证,没必要)。
"""
from __future__ import annotations

import base64
import select
import socket
import socketserver
import threading
import time
from urllib.parse import unquote, urlsplit

from vendor._compat import get_logger

logger = get_logger(__name__)

_MAX_HEAD = 64 * 1024

#: ★ 2026-10-20 实测(tx01.tianxingip.com 这条线):TCP 连上游只要 0.1s,
#:   但 **CONNECT 拨号** 成功要 6~14s、失败要 17s+ 才吐错,成功率约 40%
#:   (5 次采样:5.9s✓ 10.9s✓ 17.2s✗ 22.1s✗ 35s超时✗)。
#:   而**隧道一旦通了数据是快的**(首字节只比握手晚 1.4~3.3s,复用连接 0.5s)。
#:   ⇒ 病灶只在"每次新连接都要赌一把",不在带宽。
#:   所以这里两件事:①单次拨号给足预算(别把"慢但能成"掐死)②失败**立刻重试**
#:   (浏览器一条连接只赌一次,它不会替我们重试,所以我们替它重试)。
_DIAL_TIMEOUT = 9.0         # 单次拨号(CONNECT+响应头)预算,秒
#: ★ 只试 1 次,重试交给 chromium:实测它**自己 25s 就判 ERR_TIMED_OUT**
#:   (给 goto 90s 也没用 —— 那是页面的超时,不是连接的超时)。
#:   所以桥里多试几次等于把预算烧光,浏览器反而更早放弃。
#:   现在:拨号 9s + 看门狗 4.5s ≈ 13.5s 一轮 ⇒ 25s 内能轮 2 次。
_DIAL_TRIES = 1
#: ★ 2026-10-20 实测第二个坑:这条线路的代理**先回 200 再慢慢建连**,甚至
#:   干脆建不成 —— 6 次采样里 3 次是"CONNECT 200 但隧道死的"(客户端发
#:   ClientHello 之后 45s 一个字节都不回)。所以"200"**不能当可用判据**。
#:   对策:隧道建立后 if 这么久两边都没有任何数据 ⇒ 判定假隧道,**主动踹掉**,
#:   让浏览器立刻换一条(它会重开连接,我们重拨)。真实隧道的 TLS 握手往返
#:   在 2~3s 内,4.5s 足够区分,又不会把 25s 预算烧光。
_FIRST_BYTE_TIMEOUT = 4.5
#: 预拨好的隧道最多躺这么久(再久上游可能已掐掉,拿回来也是死连接)
_TUNNEL_TTL = 12.0
#: 预拨池上限(防止某个 host 被反复 prewarm 攒一堆闲置连接)
_TUNNEL_MAX_PER_HOST = 4


def _read_head(sock: socket.socket, limit: int = _MAX_HEAD) -> bytes:
    """读到 `\\r\\n\\r\\n` 为止(请求头/响应头)。"""
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < limit:
        try:
            chunk = sock.recv(4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
    return buf


def _alive(sock: socket.socket) -> bool:
    """隧道还活着吗 —— 只看"有没有被对端关掉",不消费数据。

    ★ 用 `MSG_PEEK`:池里的连接是**还没开始对话**的裸隧道,读走一个字节
      就等于把 TLS 握手的第一个字节吃掉,那条隧道就废了。

    ★ `ValueError` 必须一起接(2026-10-20 冒烟第 33 组抓到的真 bug):
      socket 已 close 时 `fileno()` 是 -1,`select.select` 对负 fd 抛的是
      **ValueError 而不是 OSError** —— 只接 OSError 的话,池里一条尸体
      连接就能把异常一路抛到浏览器的连接上。池化之前没有这个风险
      (每条都是现拨的新连接),这是"开池"带进来的新生命周期问题。
    """
    try:
        if sock.fileno() < 0:
            return False
        r, _, x = select.select([sock], [], [sock], 0)
        if x:
            return False
        if not r:
            return True
        return bool(sock.recv(1, socket.MSG_PEEK))
    except (OSError, ValueError):
        return False


class _TunnelPool:
    """★ 预拨好的 CONNECT 隧道池(2026-10-20,为高延迟线路)。

    为什么要"预拨"而不只是"重试":一页要开好几条连接,每条都要赌 6~14s。
    预拨把这段等待挪到**页面还没开始加载的时候**(浏览器启动、注入 cookie、
    导航之前),等它真要连的时候隧道已经在手上了。

    池是**按 target 分桶**的:`www.zhihu.com:443` 和 `zhuanlan.zhihu.com:443`
    是不同的 CONNECT,不能混用。
    """

    def __init__(self, upstream: tuple[str, int], auth: str) -> None:
        self.upstream = upstream
        self.auth = auth
        self._lock = threading.Lock()
        self._pool: dict[str, list[tuple[socket.socket, float]]] = {}
        self._closed = False
        self._dial_ok = 0
        self._dial_fail = 0

    # ---------------- 拨号 ----------------
    def _dial(self, target: str) -> socket.socket | None:
        """拨一条 CONNECT 隧道,失败自动重试。全都失败返回 None(不抛)。"""
        req = (f"CONNECT {target} HTTP/1.1\r\n"
               f"Host: {target}\r\n"
               f"Proxy-Authorization: {self.auth}\r\n\r\n").encode("latin-1")
        for attempt in range(_DIAL_TRIES):
            if self._closed:
                return None
            up: socket.socket | None = None
            try:
                up = socket.create_connection(self.upstream, timeout=_DIAL_TIMEOUT)
                up.settimeout(_DIAL_TIMEOUT)
                up.sendall(req)
                resp = _read_head(up)
                status = resp.split(b"\r\n", 1)[0] if resp else b""
                if b" 200 " not in status:
                    logger.debug("代理桥上游拒绝 CONNECT(%s/%s):%s",
                                 attempt + 1, _DIAL_TRIES, status[:60])
                    raise OSError(f"CONNECT 非 200:{status[:40]!r}")
                up.settimeout(None)
                self._dial_ok += 1
                return up
            except OSError as exc:
                if up is not None:
                    try:
                        up.close()
                    except OSError:
                        pass
                logger.debug("代理桥拨号失败(%s/%s, %s:%s):%s", attempt + 1,
                             _DIAL_TRIES, target, exc.__class__.__name__, exc)
                continue
        self._dial_fail += 1
        return None

    # ---------------- 池操作 ----------------
    def _take(self, target: str) -> socket.socket | None:
        with self._lock:
            items = self._pool.get(target) or []
            while items:
                sock, ts = items.pop()
                if time.time() - ts <= _TUNNEL_TTL and _alive(sock):
                    return sock
                try:
                    sock.close()
                except OSError:
                    pass
        return None

    def _fill_one(self, target: str) -> bool:
        sock = self._dial(target)
        if sock is None:
            return False
        with self._lock:
            if self._closed:
                try:
                    sock.close()
                except OSError:
                    pass
                return False
            items = self._pool.setdefault(target, [])
            if len(items) >= _TUNNEL_MAX_PER_HOST:
                try:
                    sock.close()
                except OSError:
                    pass
                return False
            items.append((sock, time.time()))
        return True

    def prewarm(self, targets: list[str], n: int = 2) -> None:
        """后台预拨若干条隧道(不阻塞调用方)。"""
        for target in targets:
            target = (target or "").strip()
            if not target:
                continue
            with self._lock:
                have = len(self._pool.get(target) or [])
            for _ in range(max(0, int(n) - have)):
                threading.Thread(target=self._fill_one, args=(target,),
                                 daemon=True, name="proxy-prewarm").start()

    def get(self, target: str) -> socket.socket | None:
        """给浏览器一条可用隧道:优先拿预拨好的,没有就当场拨(带重试)。"""
        return self._take(target) or self._dial(target)

    def close(self) -> None:
        self._closed = True
        with self._lock:
            for items in self._pool.values():
                for sock, _ in items:
                    try:
                        sock.close()
                    except OSError:
                        pass
            self._pool.clear()

    def stats(self) -> dict:
        with self._lock:
            pooled = {k: len(v) for k, v in self._pool.items() if v}
        return {"dial_ok": self._dial_ok, "dial_fail": self._dial_fail,
                "pooled": pooled}


def _pipe(a: socket.socket, b: socket.socket,
          first_byte_timeout: float = _FIRST_BYTE_TIMEOUT) -> None:
    """双向转发直到任意一端关闭。

    ★ 首字节看门狗(2026-10-20):隧道握手完成后,若 `first_byte_timeout` 秒内
      **两个方向都没有一个字节**流过,判定这是"假隧道"(代理回了 200 但上游
      根本不通)并立即关闭两端 —— 浏览器会因此换一条新连接,而重拨由
      `_TunnelPool` 负责。没有这一道,假隧道会让页面一直挂到 goto 超时
      (实测:3/6 的隧道是假的,一次浏览就卡 45~90s)。
    """
    socks = [a, b]
    started = time.time()
    seen = False
    try:
        while True:
            if seen:
                wait = 60.0            # 正常空闲:60s 没动静才收摊
            else:
                wait = max(1.0, first_byte_timeout - (time.time() - started))
            try:
                r, _, x = select.select(socks, [], socks, wait)
            except (OSError, ValueError):
                # 任何一端被外部 close(池的 stop / 上游抖动)时,select 对
                # 负 fd 抛 ValueError —— pipe 的职责是收摊,不是把异常抛给
                # 处理浏览器连接的 handler(那会让一条连接莫名其妙断掉)。
                return
            if x or not r:
                if not seen:
                    logger.debug("隧道首字节超时(判为假隧道,主动断开)")
                break
            for s in r:
                other = b if s is a else a
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                seen = True
                try:
                    other.sendall(data)
                except OSError:
                    return
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


class _Handler(socketserver.BaseRequestHandler):
    upstream: tuple[str, int] = ("", 0)
    auth_header: str = ""
    pool: _TunnelPool | None = None

    def handle(self) -> None:  # noqa: C901 - 两条分支各自线性,不需要拆
        sock: socket.socket = self.request
        head = _read_head(sock)
        if not head:
            return
        line_end = head.find(b"\r\n")
        try:
            first = head[:line_end].decode("latin-1")
            method, target, _ver = first.split(None, 2)
        except ValueError:
            return

        if method.upper() == "CONNECT":
            self._tunnel(sock, target)
        else:
            self._forward(sock, head)

    # ---------------- CONNECT(HTTPS) ----------------
    def _tunnel(self, sock: socket.socket, target: str) -> None:
        """拿到一条**已经建好**的上游隧道,然后双向 pipe。

        ★ 2026-10-20:拨号不再在这里做 —— 交给 `_TunnelPool`(预拨 + 重试)。
          以前这里是"一次 `create_connection` + 一次 CONNECT",失败了直接回
          502 给浏览器;而浏览器**不会替我们重试 CONNECT**(它只当这条连接坏
          了,整页跟着废)。这条线路成功率 40% ⇒ 一页开 3 条连接几乎必挂。
        """
        pool = self.pool
        up = pool.get(target) if pool is not None else None
        if up is None:
            logger.debug("代理桥没有可用隧道:%s", target)
            self._fail(sock)
            return
        try:
            sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        except OSError:
            try:
                up.close()
            except OSError:
                pass
            return
        _pipe(sock, up)

    # ---------------- 普通 HTTP ----------------
    def _forward(self, sock: socket.socket, head: bytes) -> None:
        try:
            up = socket.create_connection(self.upstream, timeout=20)
        except OSError:
            self._fail(sock)
            return
        # 客户端发给代理的请求本来就是 absolute-form(`GET http://h/p`),
        # 上游代理直接认;只补一个认证头(已有就不重复加)。
        if b"proxy-authorization:" not in head.lower():
            idx = head.find(b"\r\n")
            head = (head[:idx + 2]
                    + f"Proxy-Authorization: {self.auth_header}\r\n".encode("latin-1")
                    + head[idx + 2:])
        try:
            up.sendall(head)
        except OSError:
            up.close()
            self._fail(sock)
            return
        _pipe(sock, up)

    @staticmethod
    def _fail(sock: socket.socket) -> None:
        try:
            sock.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            pass


class ProxyBridge:
    """本机免认证代理。用法:`with ProxyBridge(url) as server_url: ...`"""

    def __init__(self, upstream_url: str) -> None:
        self.upstream_url = (upstream_url or "").strip()
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None
        self.pool: _TunnelPool | None = None
        self.port = 0

    @property
    def server_url(self) -> str:
        """给 chromium 用的 `--proxy-server` 值(本机、无认证)。"""
        return f"http://127.0.0.1:{self.port}"

    def prewarm(self, hosts: list[str], n: int = 2) -> None:
        """★ 预拨隧道:浏览器要连之前就把 CONNECT 建好。

        `hosts` 传域名(不带端口,统一按 443 处理)或 `host:port`。
        调用方:`browser.read_page` 在导航前用目标页的 host 调一次 ——
        这段拨号(6~14s)就藏在"浏览器启动 + 注入 cookie"的时间里了。
        """
        if self.pool is None:
            return
        targets = []
        for h in hosts:
            h = (h or "").strip()
            if not h:
                continue
            targets.append(h if ":" in h else f"{h}:443")
        self.pool.prewarm(targets, n=n)

    def stats(self) -> dict:
        return self.pool.stats() if self.pool is not None else {}

    def start(self) -> str:
        p = urlsplit(self.upstream_url)
        host = p.hostname or ""
        port = p.port or 80
        if not host:
            raise ValueError(f"代理地址认不出:{self.upstream_url!r}")
        auth = ""
        if p.username:
            raw = f"{unquote(p.username)}:{unquote(p.password or '')}"
            auth = "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii")

        self.pool = _TunnelPool((host, port), auth)
        handler = type("_BoundHandler", (_Handler,),
                       {"upstream": (host, port), "auth_header": auth,
                        "pool": self.pool})
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._server.allow_reuse_address = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True, name="proxy-bridge")
        self._thread.start()
        logger.info("代理桥已起:%s → %s:%s", self.server_url, host, port)
        return self.server_url

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if self.pool is not None:
            self.pool.close()
            self.pool = None
        if srv is None:
            return
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:  # noqa: BLE001 - 关桥失败不该带崩浏览器收尾
            pass
        logger.debug("代理桥已停(端口 %s)", self.port)

    def __enter__(self) -> str:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
