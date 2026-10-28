"""后台任务管理 —— Web 层的长任务(洗稿/决策出稿)都从这里跑

为什么必须有这一层: 一次洗稿要抓正文 + 多版 LLM 调用, 动辄一分钟以上。
HTTP 请求里同步跑会超时, 前端也拿不到进度。所以改成:
    提交 → 立刻返回 job_id → 前端轮询 /api/jobs/{id} → 同时读实时日志

两个关键约束:
1. **串行**: 洗稿会写 rewrite_tasks 并算 variant_no, 并发会算出重复版本号
   (以前控制台用一把全局锁就是这个原因)。这里统一收在 _SERIAL 上。
2. **日志旁路**: 复用 core.log 的 sink, 把业务代码里现成的 log() 直接喂给前端,
   不需要为了"显示进度"去改造流水线。
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field

# 全局串行锁: 同一时刻只允许一个写库任务
_SERIAL = threading.Lock()

_MAX_LOGS = 400


@dataclass
class Job:
    id: str
    kind: str                       # rewrite / decide / push_all
    state: str = "queued"           # queued / running / done / error
    message: str = "排队中"
    total: int = 0
    done: int = 0
    error: str = ""
    result: dict = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    created_at: float = 0.0
    finished_at: float = 0.0

    @property
    def running(self) -> bool:
        return self.state in ("queued", "running")

    @property
    def percent(self) -> int:
        if self.total <= 0:
            return 100 if self.state == "done" else 0
        return min(100, int(self.done * 100 / self.total))

    def append_log(self, msg: str) -> None:
        self.logs.append(msg[:500])
        if len(self.logs) > _MAX_LOGS:
            del self.logs[:-_MAX_LOGS]

    def update(self, message: str | None = None, total: int | None = None,
               done: int | None = None, inc: int = 0) -> None:
        if message is not None:
            self.message = message
        if total is not None:
            self.total = total
        if done is not None:
            self.done = done
        if inc:
            self.done += inc

    def to_dict(self, log_tail: int = 60) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "message": self.message,
            "total": self.total,
            "done": self.done,
            "percent": self.percent,
            "error": self.error,
            "result": self.result,
            "logs": self.logs[-log_tail:],
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class JobRunner:
    """极简线程任务池。单机自用足够; 将来部署多实例时要换成 RQ/Celery。"""

    def __init__(self, keep: int = 60):
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._keep = keep

    # ---------------------------------------------------------------- 提交
    def submit(self, kind: str, fn, *, total: int = 0, message: str = "排队中") -> Job:
        """fn(job) -> dict, 返回值会放进 job.result。"""
        job = Job(id=uuid.uuid4().hex[:10], kind=kind, total=total,
                  message=message, created_at=time.time())
        with self._lock:
            self._jobs[job.id] = job
            self._trim()
        threading.Thread(target=self._run, args=(job, fn), daemon=True,
                         name=f"job-{job.id}").start()
        return job

    def _run(self, job: Job, fn) -> None:
        from core.log import add_sink, remove_sink

        add_sink(job.append_log)
        try:
            acquired = _SERIAL.acquire(timeout=1800)
            if not acquired:
                raise RuntimeError("等待上一个任务超时(30 分钟), 请稍后重试")
            try:
                job.state = "running"
                job.message = "执行中"
                job.result = fn(job) or {}
                job.state = "done"
                job.message = "已完成"
            finally:
                _SERIAL.release()
        except Exception as e:  # noqa: BLE001
            job.error = str(e)[:800]
            job.state = "error"
            job.message = f"失败: {e}"
        finally:
            job.finished_at = time.time()
            remove_sink(job.append_log)

    # ---------------------------------------------------------------- 查询
    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def latest(self, kind: str | None = None) -> Job | None:
        with self._lock:
            items = [j for j in self._jobs.values() if kind is None or j.kind == kind]
        if not items:
            return None
        return max(items, key=lambda j: j.created_at)

    def any_running(self) -> Job | None:
        with self._lock:
            items = [j for j in self._jobs.values() if j.running]
        return max(items, key=lambda j: j.created_at) if items else None

    def list(self, limit: int = 20) -> list[Job]:
        with self._lock:
            items = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return items[:limit]

    def _trim(self) -> None:
        if len(self._jobs) <= self._keep:
            return
        finished = sorted((j for j in self._jobs.values() if not j.running),
                          key=lambda j: j.created_at)
        for j in finished[:len(self._jobs) - self._keep]:
            self._jobs.pop(j.id, None)


runner = JobRunner()
