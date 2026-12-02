# -*- coding: utf-8 -*-
"""发卡管理工具(卖给客户的人用):issue/list/revoke/reset。

    python tools/license_admin.py --server http://127.0.0.1:9777 \
        --admin-key test123 issue --n 10 --days 30 --note "客户A"
    python tools/license_admin.py ... list
    python tools/license_admin.py ... revoke  --card <卡密>
    python tools/license_admin.py ... reset   --card <卡密>   # 换机解绑
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def call(server: str, admin_key: str, method: str, path: str,
         payload: dict | None = None) -> dict:
    req = urllib.request.Request(
        server.rstrip("/") + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json",
                 "X-Admin-Key": admin_key},
        method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser(description="卡密管理")
    ap.add_argument("--server", required=True)
    ap.add_argument("--admin-key", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_i = sub.add_parser("issue", help="发卡")
    p_i.add_argument("--n", type=int, default=1)
    p_i.add_argument("--days", type=int, default=30,
                     help="自定义时长(没指定 --plan 时生效)")
    p_i.add_argument("--plan", default="",
                     help="套餐:monthly/quarterly/yearly —— 时长与该产品的"
                          "AI 额度按套餐走(矩阵:9.9/26.9/89,含每月 100 万 tok)")
    p_i.add_argument("--note", default="")
    sub.add_parser("list", help="列卡")
    p_e = sub.add_parser("events", help="审计回查(某卡/全部最近的访问记录)")
    p_e.add_argument("--card", default="")
    p_e.add_argument("--limit", type=int, default=200)
    p_r = sub.add_parser("revoke", help="远程禁用")
    p_r.add_argument("--card", required=True)
    p_s = sub.add_parser("reset", help="解绑机器(换机)")
    p_s.add_argument("--card", required=True)
    p_s.add_argument("--force", action="store_true",
                     help="重置超 5 次仍要解绑时使用")
    args = ap.parse_args()

    try:
        if args.cmd == "issue":
            r = call(args.server, args.admin_key, "POST", "/admin/issue",
                     {"n": args.n, "duration_days": args.days,
                      "note": args.note, "plan": args.plan})
            plan = r.get("plan", "custom")
            quota = r.get("llm_quota", 0)
            extra = (f",套餐 {plan},每月 {quota / 10000:.0f} 万 tok"
                     if quota else "")
            print(f"已发 {r['issued']} 张({r.get('days', args.days)} 天{extra}):")
            for k in r["keys"]:
                print(" ", k)
        elif args.cmd == "list":
            r = call(args.server, args.admin_key, "GET", "/admin/list")
            print(f"{'卡密':<24}{'状态':<8}{'到期':<20}{'套餐':<9}"
                  f"{'本月AI':<16}{'最近IP':<16}标记/备注")
            for c in r["cards"]:
                mark = c.get("flag") or c["note"]
                q = int(c.get("llm_quota") or 0)
                u = int(c.get("llm_used") or 0)
                usage = f"{u}/{q}" if q else "不限额"
                print(f"{c['key']:<24}{c['status']:<8}{c['expires_at'] or '-':<20}"
                      f"{(c.get('plan') or '-'):<9}{usage:<16}"
                      f"{(c.get('last_ip') or '-'):<16}{mark}")
        elif args.cmd == "events":
            q = f"?card={args.card}&limit={args.limit}" if args.card \
                else f"?limit={args.limit}"
            r = call(args.server, args.admin_key, "GET", "/admin/events" + q)
            print(f"{'时间':<20}{'卡密':<24}{'事件':<18}{'IP':<16}详情")
            for e in r["events"]:
                print(f"{e['ts']:<20}{e['card_key']:<24}{e['kind']:<18}"
                      f"{e['ip']:<16}{e['detail']}")
        elif args.cmd == "revoke":
            r = call(args.server, args.admin_key, "POST", "/admin/revoke",
                     {"card_key": args.card})
            print("已禁用:", r["revoked"], "(客户端下次心跳即退出)")
        elif args.cmd == "reset":
            r = call(args.server, args.admin_key, "POST", "/admin/reset",
                     {"card_key": args.card, "force": args.force})
            print("已解绑:", r["reset"], f"(第 {r['reset_count']} 次重置,可在新机器重新激活)")
    except Exception as exc:
        detail = ""
        if hasattr(exc, "read"):
            try:
                detail = exc.read().decode()[:200]
            except Exception:
                pass
        print(f"失败:{exc} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
