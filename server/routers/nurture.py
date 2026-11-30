"""养号稿路由: 状态 / 历史 / 生成(后台任务)"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from config.settings import settings
from core import accounts, db
from server import jobs
from server.schemas import NurtureBacklogIn, NurtureIn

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


@router.get("/nurture/publish-status")
def nurture_publish_status() -> dict:
    """养号稿「每日单发」调度器状态（开关 / 时间点 / 上次结果）。"""
    from server.nurture_publish_scheduler import scheduler as np_scheduler

    return np_scheduler.status()


@router.post("/nurture/publish-run")
def nurture_publish_run(force: bool = Query(False, description="手动立即跑一轮(仍受总开关)")) -> dict:
    """手动触发一轮养号稿单发（异步 job）。

    ★ 正常节奏由 `server/nurture_publish_scheduler.py` 到点自动跑；
      这里只给排障用：`force=true` 时忽略「还没到 NURTURE_PUBLISH_AT」。
      每天每号最多一条的幂等仍在 —— 排过就跳过。
    """
    from server import jobs
    from server import nurture_publish_scheduler as np_sched

    running = jobs.runner.any_running()
    if running:
        raise HTTPException(409, detail=f"已有任务在执行({running.kind}), 请等它跑完")
    st = np_sched.scheduler.status()
    if not st["enabled"]:
        raise HTTPException(
            409, detail="养号稿单发未开启（需 NURTURE_PUBLISH_ENABLED=1 且 "
                       "WX_ALLOW_FREEPUBLISH=1）")

    if not force:
        import time as _t

        from server.nurture_publish_scheduler import _today_at, publish_at

        if _t.time() < _today_at(publish_at()):
            raise HTTPException(
                400, detail=f"还没到今天的 {st['publish_at']}；确实要现在发就用 force=true")

    def work(job: jobs.Job) -> dict:
        job.update(message="挑选各号养号稿")
        res = np_sched.scheduler.run_once(force=True)
        results = res.get("results") or []
        job.update(total=len(results), done=len(results),
                   message=f"处理 {len(results)} 个号")
        return res

    job = jobs.runner.submit("nurture_publish", work, message="准备养号稿单发")
    return {"job_id": job.id, "status": st}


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
    # ★ 积压投放额度: 一次投太多会被风控, 所以页面上要看得到"今天还能投几篇"
    #   和"还压着多少篇"。account_id 为空时按默认号展示(与 status 同口径)。
    try:
        quota = max(0, int(settings.nurture_push_per_day))
        q_acct = account_id
        if q_acct is None:
            q_acct = st.get("account_id") or 0
        used = db.nurture_pushed_today(int(q_acct or 0)) if quota > 0 else 0
        backlog = len(db.nurture_backlog(int(q_acct or 0), limit=500)) if quota > 0 else 0
    except Exception:  # noqa: BLE001 - 额度展示失败不能拖垮状态页
        quota, used, backlog = 0, 0, 0
    return {"status": st, "items": items, "account_id": account_id,
            "push_quota": {"per_day": quota, "used_today": used,
                           "left_today": max(0, quota - used), "backlog": backlog},
            "publish_scheduler": _nurture_publish_status()}


def _nurture_publish_status() -> dict:
    """养号稿单发的简要状态（嵌进 /nurture，前端不用再拉一次）。"""
    try:
        from server.nurture_publish_scheduler import scheduler as np_scheduler

        st = np_scheduler.status()
        return {"enabled": st["enabled"], "publish_at": st["publish_at"],
                "thread_alive": st["thread_alive"], "last_error": st["last_error"]}
    except Exception:  # noqa: BLE001 - 状态展示失败不能拖垮养号页
        return {"enabled": False, "publish_at": "", "thread_alive": False,
                "last_error": "无法读取养号发表调度器状态"}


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


@router.post("/nurture/push-backlog")
def nurture_push_backlog(body: NurtureBacklogIn) -> dict:
    """把积压的养号稿按每日额度慢慢推进草稿箱(同步执行)。

    ★ 一次投太多会被风控: 默认每号每天只投 `NURTURE_PUSH_PER_DAY` 篇,
      额度用完了返回 pushed=0 + 原因, 不是错误。
    ★ 只取 status='rewritten' 的老稿、从最早一篇开始, 投成功的才标 drafted,
      失败的仍留在 rewritten 等下次 —— 不会把失败当"已投"跳过。
    """
    from pipeline import nurture

    running = jobs.runner.any_running()
    if running:
        raise HTTPException(409, detail=f"已有任务在执行({running.kind}), 请等它跑完")
    acct = body.account_id
    if not acct:
        from publishers import dispatch as _dsp

        acct = _dsp._target_id(0)
    if not acct:
        raise HTTPException(400, detail="没有可用的公众号: 先配 .env 或 mplogin 扫码")

    quota = max(0, int(settings.nurture_push_per_day))
    if quota <= 0 and not body.force:
        return {"pushed": 0, "titles": [],
                "message": "NURTURE_PUSH_PER_DAY=0：养号稿只出稿不自动投"}
    try:
        used = db.nurture_pushed_today(acct)
    except Exception:  # noqa: BLE001
        used = 0
    limit = body.limit or None
    if limit is None and not body.force:
        limit = max(0, quota - used)
        if limit <= 0:
            return {"pushed": 0, "titles": [],
                    "message": f"今天这个号已经投了 {used}/{quota} 篇，明天再投下一篇"}

    out = nurture.push_backlog(acct, limit=limit, force_quota=body.force)
    return {
        "pushed": len(out),
        "titles": [t.new_title for t in out],
        "account_id": acct,
        "quota": {"per_day": quota, "used_today": used + len(out)},
        "message": (f"已投 {len(out)} 篇" if out
                    else "没有可投的积压养号稿(或全部投放失败, 详见日志)"),
    }
