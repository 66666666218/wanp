#!/usr/bin/env python3
"""贴吧换赛道发帖测试(2026-11-04,#14 封号事故后的回归验证)。

与之前失败那单的本质区别:
1. 领域闸:只会被派到教育/资源类吧(考研资料 × 贴吧目标位过 DOMAIN_COMPAT)
2. 安全文案:新 prompt(亲历口吻/无营销词/链接后置)+ risky_hit 硬校验
3. 账号 #4 的 restricted 冷却 17:37 到期,脚本先自动恢复+洗白

完全自包含(不依赖 Web 服务在跑):本地直连 DB + 进程内跑完整链路。
用法:python -X utf8 tools/_tieba_lane_test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    from config.settings import get_settings
    st = get_settings()

    from app.db.database import get_session_factory
    from app.db.models import Account, Material, PanLink, PublishTask, SourcePost
    from app.adapters.base import WarmAction, get_adapter
    from app.services.account_hub import AccountHub
    from app.services.rewriter import make_material, risky_hit
    from app.services.strategist import Strategist, autonomy_level
    from app.services.publisher import schedule as _sched
    from app.services.scheduler import run_task
    from sqlalchemy import select

    db = get_session_factory()()

    # 1) 冷却到期的号先降级回池,再把 #4 洗回 healthy
    hub = AccountHub(db, st)
    n = hub.recover_expired()
    print(f"[1] 冷却到期恢复:{n} 个号")
    acc = db.get(Account, 4)
    if acc.state != "healthy":
        ok = get_adapter("tieba").warm(
            acc, WarmAction(kind="browse", target="11160176301"))
        print(f"    养号动作 browse:{ok}", end=" ")
        if ok:
            hub.report(acc, True)
            db.refresh(acc)
        print(f"→ 状态:{acc.state}")
        if acc.state != "healthy":
            print("!! 账号 #4 没洗回 healthy,终止(别硬发)")
            return 1

    # 2) 用新 prompt 生成贴吧形态的考研素材
    pan = db.get(PanLink, 1389)
    sp = db.get(SourcePost, 983)
    mats = make_material(db, source_post=sp, pan_link=pan, platform="tieba",
                         persona="热心网友", n_variants=1)
    if not mats:
        print("!! 素材生成失败(全部被相似度/高危词过滤),终止")
        return 1
    mat = mats[0]
    hit = risky_hit(mat.title or "") or risky_hit(mat.body or "")
    print(f"[2] 素材#{mat.id} domain={mat.domain} 高危词={hit}")
    print(f"    标题:{mat.title}")

    # 3) 出计划(领域闸生效),只取 账号4 的
    sg = Strategist(db)
    plans = sg.plan(n=6, autonomy=autonomy_level(st.agent_autonomy))
    mine = [p for p in plans if p.account_id == 4]
    print(f"[3] 计划 {len(plans)} 条,账号#4 的 {len(mine)} 条")
    for p in mine:
        print(f"    素材{p.material_id} → 目标位{p.target_id} 分{p.score}")
    if not mine:
        print("!! 没有账号#4 的计划(领域闸把全部吧过滤了?),终止")
        return 1

    # 4) 落任务 + 执行
    tasks = _sched(db, mine[:1])
    if not tasks:
        print("!! 落任务失败,终止")
        return 1
    t = tasks[0]
    print(f"[4] 任务#{t.id} 开始执行…")
    status, res = run_task(db, t, st)
    url = getattr(res, "url", "") if res else ""
    print(f"[5] 结果:status={status} url={url} err={t.fail_reason[:120]}")

    # 5) 只在真成功时记存活;结果未知/失败一律如实
    if status == "done" and url:
        print("✓ 发布成功(已记录,存活巡检稍后自动核验)")
    else:
        print("✗ 未成功(如实记录,不重试硬撞)")
    db.close()
    return 0 if (status == "done" and url) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
