# -*- coding: utf-8 -*-
"""第一次发帖测试(2026-11-04):贴吧+知乎,小批量 5 条。
流程:清空壳素材 → 选 done 转存配对 → /api/pipeline/rewrite 生成真素材
     → /api/pipeline/plan 出计划 → /api/pipeline/confirm 落任务
     → /api/pipeline/publish/{id} 逐条执行 → 汇报结果。
"""
import sqlite3
import sys
import urllib.request
import json

BASE = "http://127.0.0.1:9006/api/pipeline"
DB = r"D:\code\zidongfatieyanghao\data\matrix.db"


def api(path: str, payload: dict | None = None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def main() -> int:
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row

    # 1) 清掉 10-22 的两条空壳素材(无标题无正文,被计划选中会发出空帖)
    n = db.execute("DELETE FROM materials WHERE title='' AND body='' "
                   "AND pan_link_id IS NULL AND source_post_id IS NULL").rowcount
    db.commit()
    print(f"[1] 空壳素材清理:{n} 条")

    # 2) 选配对:done 转存 + 有源帖,按源帖平台分贴吧/知乎,各取最新
    def pick(platform: str, k: int) -> list[dict]:
        rows = db.execute(
            "SELECT pl.id plid, sp.id spid FROM pan_links pl "
            "JOIN source_posts sp ON sp.id = pl.source_post_id "
            "WHERE pl.status='done' AND pl.our_url != '' AND sp.platform=? "
            "ORDER BY pl.id DESC LIMIT ?", (platform, k)).fetchall()
        return [{"pan_link_id": r["plid"], "source_post_id": r["spid"],
                 "platform": platform} for r in rows]

    pairs = pick("tieba", 3) + pick("zhihu", 2)
    print(f"[2] 配对选取:{len(pairs)} 条(tieba 3 + zhihu 2)")

    # 3) 生成素材(断点续跑:已有 pending 真素材则跳过,避免重复生成)
    mats = [r["id"] for r in db.execute(
        "SELECT id FROM materials WHERE state='pending'")]
    if not mats:
        for p in pairs:
            try:
                r = api("/rewrite", {"source_post_id": p["source_post_id"],
                                     "pan_link_id": p["pan_link_id"],
                                     "platform": p["platform"], "n_variants": 1})
                mats += r.get("ids", [])
                print(f"    rewrite pan#{p['pan_link_id']} -> material {r.get('ids')}")
            except Exception as exc:  # noqa: BLE001
                print(f"    rewrite 失败 {p}: {exc}")
        if not mats:
            print("!! 没有任何素材生成,终止")
            return 1
    print(f"[3] 素材:{len(mats)} 条(已存在,跳过生成)" if len(mats) == 5
          else f"[3] 素材生成:{len(mats)} 条")

    # 4) 出计划(POST,空 body)
    plan = api("/plan", {})
    plans = plan.get("plans", [])
    print(f"[4] 计划:{len(plans)} 条 (自主度 {plan.get('autonomy')}, "
          f"冷启动 {plan.get('cold_start')})")
    for p in plans:
        print(f"    素材{p['material_id']} -> 账号{p['account_id']} "
              f"目标位{p['target_id']} 时段{p['slot']} 分{p['score']}")
    if not plans:
        print("!! 没有可排计划,终止")
        return 1

    # 5) 确认落任务
    r = api("/confirm", {"plans": plans})
    task_ids = r.get("task_ids") or r.get("ids") or []
    print(f"[5] 确认落任务:{json.dumps(r, ensure_ascii=False)[:200]}")
    if not task_ids:
        print("!! confirm 未返回任务 id,终止(confirm 返回键名需核对)")
        return 1

    # 6) 逐条执行(断点续跑:已有待发任务直接用,不重复落)
    if not task_ids:
        task_ids = [r["id"] for r in db.execute(
            "SELECT id FROM publish_tasks WHERE status='pending'")]
    results = []
    for tid in task_ids:
        try:
            r = api(f"/publish/{tid}", {})
            results.append((tid, r))
            print(f"    publish #{tid}: {json.dumps(r, ensure_ascii=False)[:160]}")
        except Exception as exc:  # noqa: BLE001
            print(f"    publish #{tid} 失败: {exc}")
            results.append((tid, {"error": str(exc)}))

    ok = sum(1 for _, r in results if r.get("status") == "published"
             or r.get("url"))
    print(f"[6] 执行完成:{ok}/{len(results)} 成功")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
