# -*- coding: utf-8 -*-
"""发卡管理工具(卖给客户的人用):issue/list/revoke/reset + 独立 AI key。

    python tools/license_admin.py --server http://127.0.0.1:9777 \
        --admin-key test123 issue --n 10 --days 30 --note "客户A"
    python tools/license_admin.py ... list
    python tools/license_admin.py ... revoke  --card <卡密>
    python tools/license_admin.py ... reset   --card <卡密>   # 换机解绑

    # 只买 AI 额度的客户:发独立 key,和软件卡完全分开
    python tools/license_admin.py ... issue-key --quota 1000000 --days 30 --note "客户A"
    python tools/license_admin.py ... list-key
    python tools/license_admin.py ... revoke-key --key wpk_xxx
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
    p_ik = sub.add_parser("issue-key", help="发独立 AI key(不占软件卡)")
    p_ik.add_argument("--n", type=int, default=1)
    p_ik.add_argument("--quota", type=int, default=0,
                      help="每月 token 上限,0=不限额")
    p_ik.add_argument("--days", type=int, default=0,
                      help="有效天数,0=长期有效")
    p_ik.add_argument("--note", default="")
    sub.add_parser("list-key", help="列独立 AI key")
    p_rk = sub.add_parser("revoke-key", help="禁用独立 AI key")
    p_rk.add_argument("--key", required=True)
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
        elif args.cmd == "issue-key":
            r = call(args.server, args.admin_key, "POST", "/admin/key/issue",
                     {"n": args.n, "quota": args.quota,
                      "days": args.days, "note": args.note})
            q = int(r.get("quota") or 0)
            extra = f",每月 {q / 10000:.0f} 万 tok" if q else ",不限额"
            exp = r.get("expires_at") or "长期有效"
            print(f"已发 {r['issued']} 个 AI key({exp}{extra}):")
            for k in r["keys"]:
                print(" ", k)
        elif args.cmd == "list-key":
            r = call(args.server, args.admin_key, "GET", "/admin/key/list")
            print(f"{'AI key':<34}{'状态':<10}{'到期':<20}{'本月AI':<16}备注")
            for k in r["keys"]:
                q = int(k.get("quota") or 0)
                u = int(k.get("used") or 0)
                usage = f"{u}/{q}" if q else "不限额"
                print(f"{k['key']:<34}{k['status']:<10}"
                      f"{(k.get('expires_at') or '-'):<20}{usage:<16}"
                      f"{k.get('note') or ''}")
        elif args.cmd == "revoke-key":
            r = call(args.server, args.admin_key, "POST", "/admin/key/revoke",
                     {"key": args.key})
            print("已禁用:", r["revoked"], "(客户端下次调用 AI 即停)")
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
