"""知乎点赞（赞同）协议路验证 —— 只读探针之外的第一条写旁路。

历史结论是「0/8 全失败，投票端点要 x-zse-96，裸 cookie 打过去 500 空体」。
2026-11-18 签名链已在只读端点与写路径上双双验证可用，所以这里补最后一步：
**带签名的 POST**。

真报文（公开逆向资料的共同描述）：
    POST https://www.zhihu.com/api/v4/answers/{aid}/voters
    body: {"type": "up"}          # up=赞同, neutral=取消
    header: x-zse-93 / x-zse-96（签名原文含 path + body）

用法：
    python tools/_reverse_zhihu_vote.py --account 5 --aid 123456          # 只构造
    python tools/_reverse_zhihu_vote.py --account 5 --aid 123456 --confirm # 实发
    ... --confirm --cancel                                               # 取消赞同
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def build_headers(cookie: str, path: str, body: str) -> dict:
    from tools.zhihu_draft import ZSE93, _dc0, _xsrf, sign

    dc0 = _dc0(cookie)
    if not dc0:
        raise SystemExit("cookie 里没有 d_c0，签不出来")
    return {
        "Content-Type": "application/json",
        "x-requested-with": "fetch",
        "x-xsrftoken": _xsrf(cookie),
        "x-zse-93": ZSE93,
        "x-zse-96": sign(path, dc0, body),
        "Referer": "https://www.zhihu.com/",
        "Origin": "https://www.zhihu.com",
        "Accept": "application/json, text/plain, */*",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--aid", required=True)
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--cancel", action="store_true")
    args = ap.parse_args()

    from tools.zhihu_draft import _load

    nick, cookie, ctx = _load(args.account)
    body = json.dumps({"type": "neutral" if args.cancel else "up"},
                      separators=(",", ":"))
    path = f"/api/v4/answers/{args.aid}/voters"
    url = "https://www.zhihu.com" + path
    print(f"账号 #{args.account} {nick} | 出口 {ctx.proxy_url or '本机'}")
    print(f"报文 POST {path}  body={body}")

    try:
        hdrs = build_headers(cookie, path, body)
        print(f"x-zse-96 = {hdrs['x-zse-96'][:24]}…")
    except SystemExit as exc:
        print(f"[构造失败] {exc}")
        return 1

    if not args.confirm:
        print("\n（未发送。加 --confirm 实发）")
        return 0

    from app.infra.http import request_via

    r = request_via(ctx, "POST", url, cookie=cookie, headers=hdrs,
                    timeout=30, data=body.encode("utf-8"))
    print(f"\nHTTP {r.status_code}")
    print((r.text or "<空响应体>")[:400])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
