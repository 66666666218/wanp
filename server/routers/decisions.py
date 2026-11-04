"""决策路由: 看今天该发什么 / 按方案出稿 / 审计流水"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Query

from config.settings import settings
from core import db
from server import jobs
from server.schemas import DecideApplyIn

router = APIRouter(tags=["decisions"])


def _factor(f) -> dict:
    return {"key": f.key, "label": f.label, "score": round(f.score, 1),
            "weight": f.weight, "contrib": round(f.contrib, 1), "note": f.note}


def _decision(d) -> dict:
    dem = None
    if d.dem is not None:
        dem = {
            "score": d.dem.score,
            "level": d.dem.level,
            "corpus": d.dem.corpus_size,
            "evidences": [{"term": e.term, "count": e.count,
                           "weight": round(e.weight, 2), "samples": e.samples}
                          for e in d.dem.evidences],
        }
    return {
        "article_id": d.cd.article_id,
        "title": d.cd.title,
        "url": d.cd.url,
        "author": d.cd.author,
        "score": d.score,
        "grade": d.grade,
        "action": d.action,
        "action_cn": d.action_cn,
        "category": d.cat,
        "variants": d.variants,
        "style": d.style,
        "theme": d.theme,
        "blocks": d.blocks,
        # notes 与 blocks 分开返回: blocks = 不能发, notes = 能发但有话要说
        # (类目扎堆顺延 / 名额已排满 / 破例放出)。前端把它们显示成两种颜色。
        "notes": list(d.notes),
        "factors": [_factor(f) for f in d.factors],
        "pros": d.pros(),
        "cons": d.cons(),
        "brief": d.brief(),
        "chain": d.chain(),
        "read_num": d.cd.read_num,
        "res_repost": d.cd.res_repost,
        "repost": d.cd.repost,
        "demand": dem,
    }


@router.get("/decisions")
def decisions(days: int = Query(7, ge=1, le=90),
              pool: int = Query(0, ge=0, le=300),
              account_id: int = Query(0, ge=0, description="按哪个号的视角评估")) -> dict:
    from pipeline import decider
    from sources import demand

    ds = decider.evaluate(days=days, pool=pool or settings.decide_pool, account_id=account_id)
    # 配额口径与评估口径保持一致：按号算就只看这个号
    acct = account_id if settings.per_account_progress else None
    used, cap = db.advanced_today(acct), settings.quota_for(acct)
    qualified = sum(1 for d in ds if not d.blocks and d.score >= settings.decide_pass)
    return {
        "items": [_decision(d) for d in ds],
        "summary": {
            "total": len(ds),
            "publish": sum(1 for d in ds if d.action == "publish"),
            "hold": sum(1 for d in ds if d.action == "hold"),
            "skip": sum(1 for d in ds if d.action == "skip"),
            "qualified": qualified,
            # 建议发的稿子在类目上怎么分布 —— 一行就能看出"今天是不是全是招聘公告"
            "cat_dist": decider.cat_distribution(ds),
            "noted": sum(1 for d in ds if d.notes),
            # 云端候选 429/503 等原因：页面必须显式提示, 不能只显示"没有候选"
            "candidate_error": decider.last_candidate_error(),
        },
        "quota": {"used": used, "cap": cap, "drafted": db.drafted_today(acct),
                  "full": used >= cap,
                  "scope": "account" if acct is not None else "global",
                  "account_id": account_id},
        "thresholds": {"pass": settings.decide_pass, "hold": settings.decide_hold,
                       "cooldown_days": settings.cooldown_days,
                       "demand_days": settings.demand_days,
                       "max_per_cat": settings.decide_max_per_cat},
        "sources": demand.sources_report(settings.demand_days),
        "days": days,
    }


@router.post("/decisions/apply")
def apply(body: DecideApplyIn) -> dict:
    running = jobs.runner.any_running()
    if running:
        raise HTTPException(409, detail=f"已有任务在执行({running.kind}), 请等它跑完")

    def work(job: jobs.Job) -> dict:
        from pipeline import decider

        return decider.apply(days=body.days, push=body.push, force=body.force,
                             limit=body.limit, variants=body.variants,
                             account_id=body.account_id,
                             progress=lambda d, t, m: job.update(done=d, total=t, message=m))

    job = jobs.runner.submit("decide", work, message="评估候选中")
    return {"job_id": job.id, "state": job.state}


@router.get("/decisions/history")
def history(hours: int = Query(24, ge=1, le=24 * 30),
            limit: int = Query(50, ge=1, le=500),
            account_id: int | None = Query(None, ge=0, description="只看某个号的决策流水")) -> dict:
    rows = db.recent_decisions(limit=limit, since_hours=hours, account_id=account_id)
    items = []
    for r in rows:
        try:
            factors = json.loads(r["factors"] or "[]")
        except Exception:  # noqa: BLE001
            factors = []
        items.append({
            "id": r["id"],
            "article_id": r["article_id"],
            "title": r["title"],
            "score": r["score"],
            "action": r["action"],
            "acted": bool(r["acted"]),
            "variants": r["variants"],
            "style": r["style"],
            "factors": factors,
            "reasons": r["reasons"],
            "blocks": r["blocks"],
            "created_at": r["created_at"],
        })
    return {"items": items, "summary": db.decision_summary(hours, account_id=account_id)}
