"""每日出稿路由 —— 状态 / 手动跑一轮。

★ 正常节奏由 `server/generation_scheduler.py` 到点自动跑（安装版默认开），
  这里只给排障/补跑用；`force=true` 时忽略「还没到 GENERATION_AT」和
  「今天已跑过」。出稿会真的烧云端 LLM，安装版在
  `server/main.py::_license_block` 里按卡密校验。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from server import generation_scheduler as gen_sched
from server import jobs

router = APIRouter(tags=["generation"])


@router.get("/generation/status")
def generation_status() -> dict:
    """出稿调度器状态：开关 / 时间点 / 上次结果。"""
    return gen_sched.scheduler.status()


@router.post("/generation/run")
def generation_run(force: bool = Query(False, description="手动立即跑一轮(忽略到点与今日已跑)")) -> dict:
    """手动触发一轮出稿（异步 job）。

    ★ 每天一轮的幂等靠 `generation_last_day` 落在库旁 JSON；`force=true`
      只给排障用，不会写「今日已跑」以外的任何东西。
    """
    running = jobs.runner.any_running()
    if running:
        raise HTTPException(409, detail=f"已有任务在执行({running.kind}), 请等它跑完")
    st = gen_sched.scheduler.status()
    if not st["enabled"]:
        raise HTTPException(
            409, detail="每日出稿未开启（GENERATION_AUTO=0）。"
                       "确认要让本机自动出稿后设为 1 并重启。")

    if not force:
        import time as _t

        from server.generation_scheduler import _today_at, generation_at

        if _t.time() < _today_at(generation_at()):
            raise HTTPException(
                400, detail=f"还没到今天的 {st['generation_at']}；确实要现在跑就用 force=true")

    def work(job: jobs.Job) -> dict:
        job.update(message="按方案出稿")
        res = gen_sched.scheduler.run_once(force=True)
        targets = res.get("targets") or 0
        job.update(total=int(targets), done=int(targets),
                   message=f"处理 {targets} 个号 / {res.get('tasks', 0)} 篇")
        return res

    job = jobs.runner.submit("generation", work, message="准备每日出稿")
    return {"job_id": job.id, "status": st}
