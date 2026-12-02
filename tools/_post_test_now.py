# -*- coding: utf-8 -*-
"""发帖测试(2026-11-05):用**已有资源**跑完整闭环一次。
流程:画像对齐补料 → plan(过可用链闸) → schedule 落任务 → 立即执行 → 汇报。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    from app.db.database import get_session_factory
    from app.services.publisher import publish
    from app.services.strategist import (Strategist, ensure_persona_materials)
    from config.settings import get_settings

    st = get_settings()
    db = get_session_factory()()
    try:
        # 1) 画像对齐补料(与调度器 _run_plan 同一份逻辑)
        made = ensure_persona_materials(db)
        print(f"[1] 画像补料:新增 {made} 条素材")

        # 2) 出计划(取 1 条,小批量测试)
        plans = Strategist(db).plan(n=3, autonomy="L2")
        if not plans:
            print("[2] !! 计划仍为空,终止")
            return 1
        for p in plans:
            print(f"[2] 计划:素材#{p.material_id} -> 账号#{p.account_id} "
                  f"目标位#{p.target_id} 分{p.score}")

        # 3) 落任务
        from app.services.publisher import schedule
        tasks = schedule(db, plans[:1], st)   # 只发 1 条,控制测试规模
        tid = tasks[0].id
        print(f"[3] 已落任务 #{tid}")

        # 4) 立即执行(与调度器共用 run_task:含门禁/退避/终态闭环)
        from app.db.models import PublishTask
        from app.services.scheduler import run_task
        t = db.get(PublishTask, tid)
        t.status = "running"
        db.commit()
        status, res = run_task(db, t, st)
        print(f"[4] 执行结果:{status}")
        if res is not None:
            print(f"    ok={getattr(res, 'ok', None)} url={getattr(res, 'url', '')}")
            print(f"    error={getattr(res, 'error', '')}")
        return 0 if status == "done" else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
