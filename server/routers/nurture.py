"""养号稿路由: 状态 / 历史 / 生成(后台任务)"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from core import accounts, db
from server import jobs
from server.schemas import NurtureIn

router = APIRouter(tags=["nurture"])


def _item(r) -> dict:
    return {
        "id": r["id"],
        "article_id": r["article_id"],
        "title": r["new_title"] or "",
        "digest": r["digest"] or "",
        "direction": r["src_title"] or "",
        "theme": r["theme"] or "",
        "status": r["status"],
        "account_id": int(r["account_id"] or 0),
        "word_count": r["word_count"] or 0,
        "flavor_score": r["flavor_score"] or 0,
        "compliance": r["compliance"] or "",
        "tokens": r["tokens"] or 0,
        "draft_media_id": r["draft_media_id"] or "",
        "error": r["error"] or "",
        "updated_at": r["updated_at"],
        "preview_url": f"/api/preview/{r['article_id']}/{r['variant_no']}",
    }


@router.get("/nurture")
def nurture_info(limit: int = Query(12, ge=1, le=100),
                 account_id: int | None = Query(None, ge=0,
                                                description="看哪个号的节奏; 空 = 全局")) -> dict:
    from pipeline import nurture

    accts = {a.id: a.name for a in accounts.list_accounts()}
    items = [_item(r) for r in db.nurture_tasks(limit, account_id=account_id)]
    for it in items:
        aid = it["account_id"]
        it["account_name"] = accts.get(aid) or ("默认账号(.env)" if aid == 0 else f"账号{aid}")
    st = nurture.status(account_id)
    return {"status": st, "items": items, "account_id": account_id}


@router.post("/nurture")
def nurture_create(body: NurtureIn) -> dict:
    """提交生成任务。LLM 写一篇要几十秒, 同步跑会超时, 所以走任务队列。"""
    from pipeline import nurture

    running = jobs.runner.any_running()
    if running:
        raise HTTPException(409, detail=f"已有任务在执行({running.kind}), 请等它跑完")

    # ★ 按目标号判断是否到期 —— 每个号有各自的 3 天周期
    st = nurture.status(body.account_id)
    if not st["due"] and not body.force:
        raise HTTPException(
            400,
            detail=f"「{body.account_id}」号还没到养号周期：上次 {st['last_text'] or '（从无）'}，"
                   f"下次可出 {st['next_text']}（每 {st['interval_days']} 天一篇）。"
                   f"确实现在就要出，勾选「忽略间隔」。")

    def work(job: jobs.Job) -> dict:
        job.update(message="正在生成养号稿")
        res = nurture.generate(account_id=body.account_id, direction=body.direction,
                               variants=body.variants, push=body.push, force=True)
        ok = [r for r in res if r.task is not None]
        job.update(done=len(ok), total=max(body.variants, 1))
        return {
            "created": len(ok),
            "pushed": sum(1 for r in ok if r.task.status == "drafted"),
            "titles": [r.task.new_title for r in ok],
            "directions": [r.direction for r in ok],
        }

    job = jobs.runner.submit("nurture", work, total=body.variants, message="排队中")
    return {"job_id": job.id, "total": body.variants}
