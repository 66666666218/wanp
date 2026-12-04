"""验证知乎纯协议签名是否被服务端接受（只读接口，零副作用）。

用 `tools/zhihu_sign.js` 在本地算 `x-zse-96`，再用项目统一的出口/头去发
一个 `/api/v4/me`。200 = 签名通了；403 + 10001/10002 = 签名不对。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.credentials import credential_of  # noqa: E402
from app.infra.egress import request_context  # noqa: E402

SIGN = Path(__file__).resolve().parent / "zhihu_sign.js"


def _dc0(cookie: str) -> str:
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "d_c0":
            return value
    return ""


def sign(path: str, dc0: str, body: str | None = None) -> str:
    cmd = ["node", str(SIGN), path, dc0]
    if body is not None:
        cmd.append(body)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(f"签名失败: {out.stderr.strip()[:200]}")
    return out.stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--path", default="/api/v4/me?include=is_realname")
    args = ap.parse_args()

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 {args.account} 不存在")
            return 3
        cookie = credential_of(acc, "cookie")
        ctx = request_context(acc, xhr=True)

    if not cookie:
        print("✗ 账号没有 cookie 凭据")
        return 3

    dc0 = _dc0(cookie)
    print(f"账号 {acc.nickname} | d_c0 = {dc0!r}")
    print(f"出口 {ctx.proxy_url or '（本机）'} | UA {ctx.ua[:60]!r}")

    sig = sign(args.path, dc0)
    print(f"签名 {sig}")

    url = "https://www.zhihu.com" + args.path
    headers = {
        "x-zse-93": "101_3_3.0",
        "x-zse-96": sig,
        "x-requested-with": "fetch",
        "Referer": "https://www.zhihu.com/",
        "Cookie": cookie,
        # ★ 只声明 gzip/deflate：requests 不自带 brotli 解码，声明 br 会拿到
        #   二进制乱码，看起来像"签名错"其实是解压问题。
        "Accept-Encoding": "gzip, deflate",
    }

    import requests

    kwargs = ctx.request_kwargs(headers=headers, timeout=20)
    try:
        resp = requests.get(url, **kwargs)
    except Exception as exc:                              # noqa: BLE001
        print(f"✗ 请求异常 {type(exc).__name__}: {exc}")
        return 5

    print(f"\nHTTP {resp.status_code}")
    body = resp.text[:400]
    print(body)

    if resp.status_code == 200:
        try:
            data = resp.json()
            print(f"\n✓ 签名被接受 —— 用户 {data.get('name')!r} "
                  f"id={data.get('id')}")
            return 0
        except Exception:                                 # noqa: BLE001
            print("\n? 200 但不是 JSON")
            return 0

    try:
        err = resp.json()
        print(f"\n✗ 被拒: {json.dumps(err, ensure_ascii=False)[:300]}")
    except Exception:                                     # noqa: BLE001
        pass
    return 6


if __name__ == "__main__":
    raise SystemExit(main())
