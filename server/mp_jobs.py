"""mp 长任务：扫码登录/扫码续期（独立于洗稿串行锁）。

扫码要等用户手机确认，可能 1~10 分钟；不能塞进普通 HTTP 请求。这里用
一个轻量线程任务 + 轮询接口：
    POST /api/mp/login        → job_id
    GET  /api/mp/jobs/{id}    → 状态/结果
    GET  /api/mp/jobs/{id}/qr → 二维码 PNG
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field

_MAX_LOGS = 300
#: 同一时刻只允许一个 mp 浏览器任务，避免多个 Playwright 抢资源
_LOCK = threading.Lock()


@dataclass
class MpJob:
    id: str
    kind: str                       # login / qr_renew
    state: str = "queued"           # queued / running / waiting_scan / done / error
    message: str = "排队中"
    error: str = ""
    result: dict = field(default_factory=dict)
    qr_path: str = ""
    logs: list[str] = field(default_factory=list)
    created_at: float = 0.0
    finished_at: float = 0.0

    def log(self, msg: str) -> None:
        self.logs.append(str(msg)[:500])
        if len(self.logs) > _MAX_LOGS:
            del self.logs[:-_MAX_LOGS]

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "message": self.message,
            "error": self.error,
            "result": self.result,
            "has_qr": bool(self.qr_path),
            "logs": self.logs[-80:],
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class _Runner:
    def __init__(self, keep: int = 40):
        self._jobs: dict[str, MpJob] = {}
        self._lock = threading.Lock()
        self._keep = keep

    def submit(self, kind: str, fn) -> MpJob:
        job = MpJob(id=uuid.uuid4().hex[:10], kind=kind, created_at=time.time())
        with self._lock:
            self._jobs[job.id] = job
            self._trim()
        threading.Thread(target=self._run, args=(job, fn), daemon=True,
                         name=f"mp-job-{job.id}").start()
        return job

    def _run(self, job: MpJob, fn) -> None:
        acquired = False
        try:
            # 排队时给前端一个明确状态
            acquired = _LOCK.acquire(timeout=1800)
            if not acquired:
                raise RuntimeError("等待上一个扫码任务超时(30 分钟)")
            job.state = "running"
            job.message = "执行中"
            job.result = fn(job) or {}
            if job.state != "error":
                job.state = "done"
                job.message = job.result.get("message", "已完成")
        except Exception as e:  # noqa: BLE001
            job.error = str(e)[:800]
            job.state = "error"
            job.message = f"失败: {e}"
        finally:
            if acquired:
                _LOCK.release()
            job.finished_at = time.time()

    def get(self, job_id: str) -> MpJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, limit: int = 20) -> list[MpJob]:
        with self._lock:
            items = sorted(self._jobs.values(), key=lambda j: j.created_at,
                           reverse=True)
        return items[:limit]

    def _trim(self) -> None:
        if len(self._jobs) <= self._keep:
            return
        finished = sorted((j for j in self._jobs.values()
                           if j.state in ("done", "error")),
                          key=lambda j: j.created_at)
        for j in finished[:len(self._jobs) - self._keep]:
            self._jobs.pop(j.id, None)


runner = _Runner()
