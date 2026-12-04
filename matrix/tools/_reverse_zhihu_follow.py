"""知乎关注接口路由探针（零副作用）。

用**不存在的 uid** 打关注端点：如果返回的是"用户不存在"一类的业务错误，
说明**签名过了、路由在、只是对象不存在**；如果返回 403/10003，说明被
签名墙或 unhuman 拦住。这与之前用 fake article id 验证 zhuanlan publish
是同一手法 —— 不产生任何真实关注关系。

    POST /api/v4/members/{uid}/followers      关注
    DELETE 同 URL                              取消关注

用法：
    python tools/_reverse_zhihu_follow.py --account 5           # 只构造
    python tools/_reverse_zhihu_follow.py --account 5 --confirm  # 实发（假 uid）
    ... --uid 123456 --confirm                                   # 真关注（有副作用）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FAKE_UID = "9999999999999"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--uid", default=FAKE_UID)
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--unfollow", action="store_true")
    args = ap.parse_args()

    from tools.zhihu_draft import ZSE93, _dc0, _load, _xsrf, sign

    nick, cookie, ctx = _load(args.account)
    path = f"/api/v4/members/{args.uid}/followers"
    method = "DELETE" if args.unfollow else "POST"
    body = ""
    dc0 = _dc0(cookie)
    if not dc0:
        raise SystemExit("cookie 里没有 d_c0，签不出来")
    hdrs = {
        "Content-Type": "application/json",
        "x-requested-with": "fetch",
        "x-xsrftoken": _xsrf(cookie),
        "x-zse-93": ZSE93,
        "x-zse-96": sign(path, dc0, body),
        "Referer": "https://www.zhihu.com/",
        "Origin": "https://www.zhihu.com",
        "Accept": "application/json, text/plain, */*",
    }
    print(f"账号 #{args.account} {nick} | 出口 {ctx.proxy_url or '本机'}")
    print(f"报文 {method} {path}  uid={args.uid}"
          f"{'（假 uid，零副作用）' if args.uid == FAKE_UID else '（真实 uid！）'}")
    if not args.confirm:
        print("\n（未发送。加 --confirm 实发）")
        return 0

    from app.infra.http import request_via

    r = request_via(ctx, method, "https://www.zhihu.com" + path, cookie=cookie,
                    headers=hdrs, timeout=30,
                    data=(body.encode("utf-8") if body else None))
    print(f"\nHTTP {r.status_code}")
    print((r.text or "<空响应体>")[:300])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
