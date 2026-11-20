"""mp 长任务队列回归。

`server/mp_jobs.py` 是本次体检发现的 5 个无测试模块之一。它有两条容易写错的
约定，正是这里要钉住的：

1. **全局串行**：同一时刻只允许一个 Playwright 浏览器任务（`_LOCK`），
   排队超时 30 分钟要报明确错误，而不是无限等待。
2. **有界内存**：任务表只保留 40 条、日志只留 300 行 —— 这是一直跑在托盘里的
   服务，泄漏等于慢性崩溃。
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import mp_jobs
from server.mp_jobs import MpJob, _Runner


class TestMpJob:
    def test_to_dict_hides_qr_path(self):
        """前端只用 has_qr 判断，不该拿到本地文件路径。"""
        j = MpJob(id="a", kind="login", qr_path="C:/secret/qr.png")
        d = j.to_dict()
        assert d["has_qr"] is True
        assert "qr_path" not in d

    def test_has_qr_false_without_path(self):
        assert MpJob(id="a", kind="login").to_dict()["has_qr"] is False

    def test_log_trims_message_and_keeps_tail(self):
        j = MpJob(id="a", kind="login")
        j.log("x" * 900)
        assert len(j.logs[0]) == 500

        for i in range(400):
            j.log(f"line{i}")
        assert len(j.logs) == mp_jobs._MAX_LOGS
        assert j.logs[-1] == "line399"

    def test_to_dict_only_returns_last_80_logs(self):
        j = MpJob(id="a", kind="login")
        for i in range(120):
            j.log(f"l{i}")
        logs = j.to_dict()["logs"]
        assert len(logs) == 80
        assert logs[-1] == "l119"


class TestRunner:
    def test_submit_runs_and_reaches_done(self):
        r = _Runner()
        done = threading.Event()

        def fn(job):
            job.log("doing")
            return {"message": "成功"}

        job = r.submit("login", fn)
        for _ in range(200):
            if r.get(job.id).state in ("done", "error"):
                done.set()
                break
            time.sleep(0.01)
        assert done.is_set()
        got = r.get(job.id)
        assert got.state == "done"
        assert got.message == "成功"
        assert got.finished_at > 0

    def test_fn_exception_becomes_error_state(self):
        r = _Runner()

        def boom(job):
            raise RuntimeError("扫码失败")

        job = r.submit("login", boom)
        for _ in range(200):
            if r.get(job.id).state == "error":
                break
            time.sleep(0.01)
        got = r.get(job.id)
        assert got.state == "error"
        assert "扫码失败" in got.error
        assert got.message.startswith("失败:")

    def test_fn_returning_none_is_ok(self):
        r = _Runner()
        job = r.submit("login", lambda j: None)
        for _ in range(200):
            if r.get(job.id).state in ("done", "error"):
                break
            time.sleep(0.01)
        assert r.get(job.id).state == "done"

    def test_results_are_remembered_and_listed_newest_first(self):
        r = _Runner()
        a = r.submit("login", lambda j: {"n": 1})
        b = r.submit("login", lambda j: {"n": 2})
        for _ in range(300):
            if all(r.get(x.id).state == "done" for x in (a, b)):
                break
            time.sleep(0.01)
        ids = [j.id for j in r.list()]
        assert set(ids[:2]) == {a.id, b.id}
        assert {j.result.get("n") for j in r.list()} == {1, 2}

    def test_list_honours_limit(self):
        r = _Runner()
        for _ in range(5):
            r.submit("login", lambda j: None)
        assert len(r.list(limit=2)) == 2

    def test_unknown_id_returns_none(self):
        assert _Runner().get("nope") is None

    def test_trim_keeps_only_finished_jobs_up_to_keep(self):
        r = _Runner(keep=2)
        done_jobs = []
        for _ in range(4):
            j = MpJob(id=f"j{len(done_jobs)}", kind="login", created_at=time.time())
            j.state = "done"
            with r._lock:
                r._jobs[j.id] = j
                done_jobs.append(j)
        with r._lock:
            r._trim()
        assert len(r._jobs) <= 2
        # 保留的应是最新的两条
        assert set(r._jobs) == {"j2", "j3"}

    def test_trim_never_drops_running_jobs(self):
        """正在跑的任务被 trim 掉，前端就永远轮询不到结果了。"""
        r = _Runner(keep=1)
        running = MpJob(id="run", kind="login", state="running")
        fin = MpJob(id="fin", kind="login", state="done", created_at=time.time())
        with r._lock:
            r._jobs.update({"run": running, "fin": fin})
            r._trim()
        assert "run" in r._jobs

    def test_jobs_are_serialized_by_global_lock(self):
        """两个任务不能同时执行 —— 多个 Playwright 抢资源会把机器拖垮。"""
        r = _Runner()
        active = []
        peak = [0]
        guard = threading.Lock()

        def fn(job):
            with guard:
                active.append(job.id)
                peak[0] = max(peak[0], len(active))
            time.sleep(0.15)
            with guard:
                active.remove(job.id)
            return {}

        r.submit("login", fn)
        r.submit("login", fn)
        for _ in range(400):
            if sum(1 for j in r.list() if j.state == "done") == 2:
                break
            time.sleep(0.01)
        assert peak[0] == 1
