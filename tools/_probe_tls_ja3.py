# -*- coding: utf-8 -*-
"""探针：我们的 aiohttp 通道与"像真机/像浏览器"差多少（JA3/JA4）。

起因：`aiotieba` 在 `Client.__aenter__` 里把 SSLContext 写死成
`minimum_version=TLSv1.2, maximum_version=TLSv1.2`。也就是说**贴吧全通道
（读+写）在 ClientHello 里声明"我只支持 TLS 1.2"** —— 而真机 OkHttp 默认
支持 1.3。这不是"伪装得不像"，是"声明了一个过时的客户端能力"。

本探针只测量，不改任何东西：

  ① `aiotieba_now`   —— 复刻 aiotieba 的 SSLContext（TLS1.2 固定）
  ② `tls12_13`       —— TLS1.2~1.3 + Chrome 顺序 cipher（拟改方案）
  ③ `curl_cffi`      —— curl_cffi impersonate=chrome131（我们知乎/微博用的那套）

用法：
    python tools/_probe_tls_ja3.py
    python tools/_probe_tls_ja3.py --proxy http://user:pass@host:port
"""
from __future__ import annotations

import argparse
import asyncio
import json
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TARGET = "https://tls.peet.ws/api/all"
UA = "bdtb for Android 22.12.1.0"

#: Chrome 的 cipher 顺序（去掉 TLS1.3 专属的几个 —— OpenSSL 的 1.3 套件由
#: `set_ciphersuites` 管，`set_ciphers` 只影响 <=1.2 部分，这里按 Chrome 的
#: TLS1.2 段顺序排）。
CHROME_CIPHERS = ":".join([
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
])


def _ctx_aiotieba_now() -> ssl.SSLContext:
    """逐字复刻 aiotieba `Client.__aenter__` 里的那段。

    ⚠️ 这里必须**先** `check_hostname=False` **再** `verify_mode=CERT_NONE`：
    `PROTOCOL_TLS_CLIENT` 默认强制校验，反过来赋值会抛 ValueError。而把这两
    个当构造参数传（aiotieba 的写法）时 verify_mode 并不总能压住默认值 ——
    探针第一版就是这么踩的（证书校验失败），别学。
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _ctx_proposed() -> ssl.SSLContext:
    """拟改方案：放开 1.3 + Chrome 顺序 cipher。

    ⚠️ **不设 ALPN h2**：aiohttp 不支持 HTTP/2，协商到 h2 会直接坏掉。
    真机 OkHttp 会协商 h2，这一点我们**追不平**（是传输层能力，不是伪装）。
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.MAXIMUM_SUPPORTED
    ctx.set_ciphers(CHROME_CIPHERS)
    return ctx


async def _probe_aiohttp(label: str, ctx: ssl.SSLContext,
                         proxy: str = "") -> dict:
    import aiohttp

    connector = aiohttp.TCPConnector(ssl=ctx)
    async with aiohttp.ClientSession(connector=connector) as s:
        async with s.get(TARGET, headers={"User-Agent": UA},
                         proxy=proxy or None) as r:
            data = await r.json()
    return _slim(label, data)


def _probe_curl_cffi(label: str, proxy: str = "") -> dict:
    from curl_cffi import requests as cffi

    r = cffi.get(TARGET, impersonate="chrome131",
                 proxies={"https": proxy, "http": proxy} if proxy else None,
                 timeout=20)
    return _slim(label, r.json())


def _slim(label: str, data: dict) -> dict:
    tls = data.get("tls") or {}
    return {
        "label": label,
        "tls_version": tls.get("tls_version_negotiated"),
        "ja3": tls.get("ja3"),
        "ja3_hash": tls.get("ja3_hash"),
        "ja4": tls.get("ja4"),
        "alpn": tls.get("ja3_alpn") or (tls.get("ja3") or "").split(",")[-1],
        "ciphers_n": len(tls.get("ciphers") or []),
        "ext_n": len(tls.get("extensions") or []),
        "http_version": data.get("http_version"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", default="", help="http://user:pass@host:port")
    args = ap.parse_args()

    rows: list[dict] = []
    for label, ctx in (("aiotieba_now(1.2 fixed)", _ctx_aiotieba_now()),
                       ("tls12_13+chrome_ciphers", _ctx_proposed())):
        try:
            rows.append(asyncio.run(_probe_aiohttp(label, ctx, args.proxy)))
        except Exception as exc:  # noqa: BLE001 - 探针要能继续测下一组
            rows.append({"label": label, "error": f"{type(exc).__name__}: {exc}"})
    try:
        rows.append(_probe_curl_cffi("curl_cffi chrome131", args.proxy))
    except Exception as exc:  # noqa: BLE001
        rows.append({"label": "curl_cffi chrome131",
                     "error": f"{type(exc).__name__}: {exc}"})

    for r in rows:
        print("-" * 72)
        for k, v in r.items():
            if k == "ja3" and isinstance(v, str) and len(v) > 90:
                v = v[:90] + "…"
            print(f"  {k:<22} {v}")

    hashes = {r.get("ja3_hash") for r in rows if r.get("ja3_hash")}
    print("-" * 72)
    print(f"  不同 JA3 指纹数: {len(hashes)} / {len([r for r in rows if r.get('ja3_hash')])}")
    out = Path("logs/tls_probe.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  明细 → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
