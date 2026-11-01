"""出站请求安全（SSRF 防护）。

只允许 http/https，并且目标必须是**公网地址**：
- 拒绝回环、私网、链路本地、保留、组播、CGNAT；
- 每一跳重定向都重新校验（最多 3 跳）；
- 限制响应体大小，避免被大文件打爆内存。

测试/内网部署需要抓本机图片时，显式设置 `ALLOW_PRIVATE_NETWORK=1`。
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import requests

from config.settings import settings

MAX_BYTES = 12 * 1024 * 1024
MAX_REDIRECTS = 3


class UnsafeUrl(ValueError):
    """URL 协议/主机/解析结果不安全。"""


def _ip_ok(ip: ipaddress._BaseAddress) -> bool:
    # IPv4-mapped IPv6（::ffff:127.0.0.1）要按内层 IPv4 判断
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"))
    )


def _check_host(host: str, port: int) -> None:
    host = (host or "").strip().strip("[]")
    if not host:
        raise UnsafeUrl("URL 没有主机名")
    if settings.allow_private_network:
        return
    if host.lower() in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise UnsafeUrl(f"禁止访问本机/内网主机: {host}")
    try:
        ip = ipaddress.ip_address(host)
        if not _ip_ok(ip):
            raise UnsafeUrl(f"禁止访问内网/保留地址: {host}")
        return
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise UnsafeUrl(f"域名解析失败: {host} ({exc})") from exc
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not _ip_ok(ip):
            raise UnsafeUrl(f"域名解析到内网/保留地址: {host} -> {addr}")


def validate_url(url: str) -> str:
    u = (url or "").strip()
    p = urlparse(u)
    if p.scheme.lower() not in ("http", "https"):
        raise UnsafeUrl("只允许 http/https 地址")
    if p.username or p.password:
        raise UnsafeUrl("URL 不允许携带账号密码")
    port = p.port or (443 if p.scheme.lower() == "https" else 80)
    _check_host(p.hostname or "", port)
    return u


@dataclass
class Fetched:
    url: str
    status_code: int
    content: bytes
    headers: dict[str, str]


def safe_get(url: str, *, timeout: float = 20, headers: dict[str, str] | None = None,
             max_bytes: int = MAX_BYTES) -> Fetched:
    """带 SSRF 防护的 GET。失败抛 ValueError/requests 异常，调用方自行兜底。"""
    current = validate_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        r = requests.get(current, timeout=timeout, headers=headers or {},
                         allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location") or ""
            if not loc:
                raise UnsafeUrl("重定向没有 Location")
            current = validate_url(urljoin(current, loc))
            continue
        length = r.headers.get("content-length")
        if length:
            try:
                if int(length) > max_bytes:
                    raise UnsafeUrl("响应体过大")
            except ValueError:
                pass
        content = r.content or b""
        if len(content) > max_bytes:
            raise UnsafeUrl("响应体过大")
        return Fetched(url=current, status_code=r.status_code,
                       content=content,
                       headers={k.lower(): v for k, v in r.headers.items()})
    raise UnsafeUrl("重定向次数过多")
