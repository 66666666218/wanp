"""洗稿路由: 提交后台任务, 立刻返回 job_id"""
from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException

from core import db
from core.log import log as _log
from server import jobs
from server.schemas import RewriteIn
from sources.redian_source import list_candidates

router = APIRouter(tags=["rewrite"])


@router.post("/rewrite")
def submit(body: RewriteIn) -> dict:
    running = jobs.runner.any_running()
    if running:
        raise HTTPException(
            409,
            detail=f"已有任务在执行({running.kind} · {running.message}), 请等它跑完 —— "
                   f"并发洗稿会算出重复的版本号",
        )

    def work(job: jobs.Job) -> dict:
        from pipeline.runner import process

        pool = list_candidates(days=body.days, only_swapped=False, limit=5000)
        by_id = {c.article_id: c for c in pool}
        if body.ids:
            targets = [by_id[i] for i in body.ids if i in by_id]
            missing = [i for i in body.ids if i not in by_id]
            if missing:
                _log(f"  ! {len(missing)} 个 id 不在候选池, 已跳过: {missing[:5]}")
        else:
            done = db.attempted_ids()      # 含 dup: 自动流程不重洗已撞车的篇, 省 token
            targets = [c for c in list_candidates(days=body.days, only_swapped=True,
                                                 limit=body.limit, exclude_ids=done)]

        if not targets:
            return {"articles": 0, "tasks": 0, "note": "没有可洗的候选"}

        job.update(total=len(targets), done=0, message=f"共 {len(targets)} 篇")
        _log(f"开始洗稿: {len(targets)} 篇 × {body.variants} 版 "
             f"(风格 {body.style} / 排版 {body.theme}"
             f"{' / 洗完投草稿' if body.push else ''})")

        tasks_total, ok_articles, failed = 0, 0, []
        for i, cd in enumerate(targets, 1):
            job.update(message=f"[{i}/{len(targets)}] {cd.title[:30]}")
            _log(f"\n[{i}/{len(targets)}] {cd.title[:40]} (redian 评分 {cd.score})")
            try:
                ts = process(cd, variants=body.variants, style=body.style, push=body.push,
                             extra_instruction=body.instruction, theme=body.theme,
                             force_mode=body.mode, account_id=body.account_id)
            except Exception as e:  # noqa: BLE001
                _log(f"  ! 失败: {e}")
                failed.append({"article_id": cd.article_id, "title": cd.title, "error": str(e)[:200]})
                job.update(inc=1)
                continue
            good = [t for t in ts if t.status == "rewritten"]
            tasks_total += len(good)
            if good:
                ok_articles += 1
            else:
                failed.append({"article_id": cd.article_id, "title": cd.title,
                               "error": (ts[0].error if ts else "无有效版本")[:200]})
            job.update(inc=1)
            time.sleep(0.8)      # 给抓取留喘息, 避免连续请求触发风控

        return {"articles": ok_articles, "tasks": tasks_total,
                "failed": failed, "pushed": body.push}

    job = jobs.runner.submit("rewrite", work, total=len(body.ids) or body.limit,
                             message="排队中")
    return {"job_id": job.id, "state": job.state}
