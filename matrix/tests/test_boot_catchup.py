# -*- coding: utf-8 -*-
"""冷启动补跑(2026-11-20)。

## 为什么要这条

实测：11-20 12:01:39 该出计划，服务 12:02:15 才起来 —— **12:00 这一班直接
跳过**，下一班 18:00。中间 6 小时没有任何新任务进库，而日志一片安宁。

APScheduler 的 `misfire_grace_time` 补不了这种缺口：它管的是"调度器活着但
被阻塞"，进程根本不在的时候那一班就是没了。

## 三条纪律（这一组就是在钉它们）

1. **判据是心跳缺口，不是"进程刚起"**。重启很常见（看门狗/改配置/部署），
   一重启就补一遍计划，一天能排十几次，把日限和素材库存一起打爆。
2. **只补低频作业**（plan / collect）。publish 10 分钟一轮，下一次自然补上，
   多一条补跑路径就多一份"重复执行"的风险。
3. **只在该跑的时段补**。凌晨补一班计划没有任何意义（发不出去），还会让
   第二天的日限被提前吃掉。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import scheduler as sch  # noqa: E402


class _FakeSched:
    def __init__(self) -> None:
        self.jobs: list[tuple[object, dict]] = []

    def add_job(self, fn, **kw) -> None:
        self.jobs.append((fn, kw))


class _FakeSession:
    def __init__(self, beats) -> None:
        self._beats = beats

    def scalars(self, _q):
        beats = self._beats

        class _R:
            def all(self):
                return list(beats)

        return _R()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Beat:
    def __init__(self, job_id, last_run_at) -> None:
        self.job_id = job_id
        self.last_run_at = last_run_at


def _install(monkeypatch, beats, now):
    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(sch, "datetime", _DT)
    monkeypatch.setattr(sch, "get_session_factory",
                        lambda: (lambda: _FakeSession(beats)))


def _run(monkeypatch, beats, now):
    sched = _FakeSched()
    handlers = {k: (lambda: None) for k in sch._BOOT_CATCHUP}
    _install(monkeypatch, beats, now)
    sch._boot_catchup(sched, handlers)
    return sched.jobs


def test_missed_plan_is_caught_up(monkeypatch) -> None:
    """错过一整轮(>6.5h)且在白天 → 补一班。"""
    now = datetime(2026, 11, 20, 12, 5)
    beats = [_Beat("plan", now - timedelta(hours=7)),
             _Beat("collect", now - timedelta(minutes=30))]
    jobs = _run(monkeypatch, beats, now)
    ids = [kw.get("id") for _, kw in jobs]
    assert "plan:boot" in ids, jobs
    assert "collect:boot" not in ids, "collect 才半小时前跑过,不该补"


def test_recent_run_is_not_caught_up(monkeypatch) -> None:
    """只是重启，不是错过 —— 不许补（否则一天排出十几条计划）。"""
    now = datetime(2026, 11, 20, 13, 0)
    beats = [_Beat("plan", now - timedelta(hours=4))]
    assert _run(monkeypatch, beats, now) == []


def test_night_hours_are_skipped(monkeypatch) -> None:
    """凌晨补计划没意义（发不出去，还提前吃掉第二天日限）。"""
    now = datetime(2026, 11, 20, 3, 30)
    beats = [_Beat("plan", now - timedelta(hours=9))]
    assert _run(monkeypatch, beats, now) == []


def test_unknown_job_is_ignored(monkeypatch) -> None:
    """库里没有心跳的新库 / 没注册的作业:不补，也不炸。"""
    now = datetime(2026, 11, 20, 12, 5)
    assert _run(monkeypatch, [], now) == []


def test_catchup_uses_same_wrapped_handler(monkeypatch) -> None:
    """补跑必须走同一份执行体 —— 否则补的那一班不落心跳、不告警（隐形作业）。"""
    now = datetime(2026, 11, 20, 12, 5)
    beats = [_Beat("plan", now - timedelta(hours=7))]
    sched = _FakeSched()
    marker = object()
    handlers = {"plan": marker, "collect": lambda: None}
    _install(monkeypatch, beats, now)
    sch._boot_catchup(sched, handlers)
    assert sched.jobs and sched.jobs[0][0] is marker


def test_run_date_is_delayed(monkeypatch) -> None:
    """补跑不抢启动瞬间：延后 60~180s。"""
    now = datetime(2026, 11, 20, 12, 5)
    beats = [_Beat("plan", now - timedelta(hours=7))]
    jobs = _run(monkeypatch, beats, now)
    _fn, kw = jobs[0]
    delay = (kw["run_date"] - now).total_seconds()
    assert 60 <= delay <= 180, delay
    assert kw["trigger"] == "date"
