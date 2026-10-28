"""任务进度路由: 前端轮询这里拿进度和实时日志"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from server import jobs

router = APIRouter(tags=["jobs"])


@router.get("/jobs")
def list_jobs(limit: int = Query(10, ge=1, le=50)) -> dict:
    items = [j.to_dict(log_tail=20) for j in jobs.runner.list(limit)]
    running = jobs.runner.any_running()
    return {"items": items,
            "running": running.to_dict(log_tail=80) if running else None}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, log_tail: int = Query(80, ge=0, le=400)) -> dict:
    j = jobs.runner.get(job_id)
    if j is None:
        raise HTTPException(404, detail=f"任务 {job_id} 不存在(可能已被清理)")
    return j.to_dict(log_tail=log_tail)
