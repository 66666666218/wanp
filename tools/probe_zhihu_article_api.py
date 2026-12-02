"""探测知乎发文章接口：确认端点、body 字段，以及 body 是否参与签名。

★ 零业务副作用：故意发**空标题空正文**，服务端必然拒绝。返回的业务错误码
  能说明三件事：端点对不对、签名（含 body）对不对、还缺哪些字段。
  与贴吧 `--probe` 同一套思路 —— 用"必被拒"的请求换信息。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import json  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.credentials import credential_of  # noqa: E402
from app.infra.egress import request_context  # noqa: E402
from tools.probe_zhihu_protocol import _dc0, sign  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=6)
    ap.add_argument("--host", default="zhuanlan.zhihu.com",
                    help="发布接口在 zhuanlan 域（www 域返回 404）")
    ap.add_argument("--path", default="/api/articles")
    ap.add_argument("--dry", action="store_true",
                    help="只打印将要发送的内容，不发请求")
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
    print(f"账号 {acc.nickname} | d_c0={dc0[:12]}…")

    # 最小 body：字段名取自知乎创作接口的常见形态，故意留空以触发校验
    payload = {
        "title": "",
        "content": "",
        "commentPermission": "all",
        "column": None,
        "topics": [],
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    print(f"POST https://{args.host}{args.path}")
    print(f"body({len(body)} 字节) = {body}")

    if args.dry:
        print("（--dry：不发送）")
        return 0

    sig = sign(args.path, dc0, body)
    print(f"签名(含 body)  {sig}")

    headers = {
        "x-zse-93": "101_3_3.0",
        "x-zse-96": sig,
        "x-requested-with": "fetch",
        "Referer": f"https://{args.host}/write",
        "Origin": f"https://{args.host}",
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "Cookie": cookie,
    }

    import requests

    kwargs = ctx.request_kwargs(headers=headers, timeout=25)
    try:
        resp = requests.post("https://" + args.host + args.path,
                             data=body.encode("utf-8"), **kwargs)
    except Exception as exc:                              # noqa: BLE001
        print(f"✗ 请求异常 {type(exc).__name__}: {exc}")
        return 5

    print(f"\nHTTP {resp.status_code}")
    text = resp.text[:600]
    print(text)

    if resp.status_code == 403:
        print("\n→ 403：签名或指纹没过（若带 body 才 403，说明 body 不该参与签名）")
    elif resp.status_code in (400, 422):
        print("\n→ 业务校验拦截：说明端点/签名都对，只是内容不合法")
    elif resp.status_code == 200:
        print("\n! 200 —— 空内容竟然被接受，需立刻核查是否生成了文章")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
