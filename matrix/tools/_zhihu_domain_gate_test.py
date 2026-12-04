#!/usr/bin/env python3
"""知乎发帖测试(2026-11-04,新代码+领域闸验证)。

流程:plan(验证领域闸生效)→ 只确认「素材#4 考研资料 × 知乎账号」1 条
     → confirm 落任务 → publish 执行 → survival 存活检查。

防封号纪律:只发 1 条;走正式门禁(冷却/日限/相似度全生效);
            素材 #4 是考研资料,与账号画像领域一致。
"""
import json
import sqlite3
import sys
import urllib.request

BASE = "http://127.0.0.1:9006/api/pipeline"
DB = r"D:\code\zidongfatieyanghao\data\matrix.db"
TEST_MATERIAL = 4          # 考研资料,pending 未用


def api(path: str, payload: dict | None = None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read().decode())


def main() -> int:
    # 1) 出计划(比默认多一点,看领域闸把谁挡在门外)
    plan = api("/plan?n=8", {})
    plans = plan.get("plans", [])
    print(f"[1] 计划 {len(plans)} 条(自主度 {plan.get('autonomy')},"
          f"冷启动 {plan.get('cold_start')})")
    for p in plans:
        print(f"    素材{p['material_id']} -> 账号{p['account_id']} "
              f"目标位{p['target_id']} 分{p['score']}")

    # 2) 领域闸验证:影视素材(#2/#3)不许出现在计划里(账号都是考研资料画像)
    db = sqlite3.connect(DB)
    domains = dict(db.execute("select id, domain from materials"))
    leaked = [p for p in plans
              if domains.get(p["material_id"]) == "影视"]
    print(f"[2] 领域闸:影视素材被画像过滤 = {'✓ 挡住了' if not leaked else '✗ 漏了 ' + str(leaked)}")

    # 3) 挑知乎配对:素材#4 × 知乎账号,只取 1 条
    acc_plat = dict(db.execute("select id, platform from accounts"))
    zhihu_plans = [p for p in plans
                   if p["material_id"] == TEST_MATERIAL
                   and acc_plat.get(p["account_id"]) == "zhihu"]
    db.close()
    if not zhihu_plans:
        print("!! 计划里没有 素材#4×知乎 的配对,终止(检查画像过滤/门禁)")
        return 1
    chosen = zhihu_plans[0]
    print(f"[3] 选定:素材{chosen['material_id']} × 知乎账号{chosen['account_id']}")

    # 4) 只确认这一条 → 落任务
    r = api("/confirm", {"plans": [chosen]})
    ids = r.get("ids") or []
    print(f"[4] 落任务:{r.get('scheduled')} 条,id={ids}")
    if not ids:
        print("!! confirm 未落任务,终止")
        return 1

    # 5) 执行发布
    r = api(f"/publish/{ids[0]}", {})
    print(f"[5] 发布: {json.dumps(r, ensure_ascii=False)[:200]}")
    if not r.get("ok"):
        print("!! 发布失败,终止")
        return 1

    # 6) 存活检查
    s = api("/survival?limit=10", None)
    print(f"[6] 存活巡检: {json.dumps(s, ensure_ascii=False)[:300]}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
