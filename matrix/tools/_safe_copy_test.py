#!/usr/bin/env python3
"""安全文案换赛道测试:素材#6(新 prompt 生成)发知乎账号#1。"""
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:9006/api/pipeline"
MATERIAL = 9
ACCOUNT_PLATFORM = "zhihu"


def api(path: str, payload: dict | None = None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read().decode())


def main() -> int:
    plan = api("/plan?n=8", {})
    plans = plan.get("plans", [])
    print(f"[1] 计划 {len(plans)} 条")
    pick = [p for p in plans
            if p["material_id"] == MATERIAL
            and p.get("account_id") in (1, 2)]
    if not pick:
        print("!! 计划中没有 素材#6×知乎 的配对:", plans)
        return 1
    chosen = pick[0]
    print(f"[2] 选定:素材{chosen['material_id']} × 知乎账号{chosen['account_id']}"
          f" 分{chosen['score']}")
    r = api("/confirm", {"plans": [chosen]})
    ids = r.get("ids") or []
    print(f"[3] 落任务:{ids}")
    if not ids:
        return 1
    r = api(f"/publish/{ids[0]}", {})
    print(f"[4] 发布: {json.dumps(r, ensure_ascii=False)[:220]}")
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
