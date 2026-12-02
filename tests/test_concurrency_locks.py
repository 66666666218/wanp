# -*- coding: utf-8 -*-
"""架构审查 P2 回归：并发容器加锁（2026-11-24）。

全内存 + 线程池，**不碰账号、不发请求、不连生产库**。

⚠️ 关于测试敏感度：CPython 的 GIL 让 `dict[k] = v` 单步原子，
`record_fail` 的读改写窗口极窄，实测无锁版本这些用例**也会通过**
（试过 no-op 锁 + 200 线程仍不触发）。所以这些测试锁的是"加锁后行为不回归"，
不是"没锁就一定红"。锁本身是正确性防御：不能拿"测试没抓到"当"竞态不存在"，
尤其在 free-threaded Python 或 Future 线程池阻塞点增加时会真实暴露。
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from app.infra import circuit, egress  # noqa: E402


def test_concurrent_fails_count_exactly(monkeypatch):
    """50 线程各记一次失败：计数不丢，恰好熔断一次。"""
    circuit.reset_circuit()
    st = type("S", (), {"circuit_fail_threshold": 50,
                        "circuit_escalation": [30, 120, 360]})()
    c = circuit.Circuit(st)  # 独立实例，db=None 不落库

    def one(_):
        return c.record_fail("account", "9")

    with ThreadPoolExecutor(max_workers=16) as ex:
        trips = list(ex.map(one, range(50)))
    assert sum(bool(x) for x in trips) == 1, "50 次失败应恰好触发一次熔断"
    assert c.is_open("account", "9") is True


def test_concurrent_success_and_fail_no_corruption():
    """成功/失败混跑不丢计数、不抛异常。"""
    circuit.reset_circuit()
    st = type("S", (), {"circuit_fail_threshold": 5,
                        "circuit_escalation": [30]})()
    c = circuit.Circuit(st)

    def op(i):
        (c.record_fail if i % 2 else c.record_success)("target", "tieba")

    with ThreadPoolExecutor(max_workers=12) as ex:
        list(ex.map(op, range(200)))
    snap = c.snapshot()
    assert any(s["scope"] == "target" and s["key"] == "tieba" for s in snap)


def test_singleton_created_once_under_race(monkeypatch):
    """并发首次 get_circuit 只建一个实例。"""
    circuit.reset_circuit()
    monkeypatch.setattr(circuit, "_DEFAULT", None)
    created = []

    orig = circuit.Circuit

    def counting(*a, **kw):
        obj = orig(*a, **kw)
        created.append(obj)
        return obj

    monkeypatch.setattr(circuit, "Circuit", counting)
    with ThreadPoolExecutor(max_workers=16) as ex:
        got = list(ex.map(lambda _: circuit.get_circuit(), range(16)))
    assert len(created) == 1, f"并发建了 {len(created)} 个实例，单例失效"
    assert all(g is created[0] for g in got)


def test_probe_cache_dedupes_concurrent_calls(monkeypatch):
    """并发探同一 key：底层 fn 只被调用一次。"""
    egress._PROBE_CACHE.clear()
    calls = []

    def fake_fn():
        calls.append(1)
        return (True, "ok")

    with ThreadPoolExecutor(max_workers=12) as ex:
        res = list(ex.map(lambda _: egress._cached("k", 60, fake_fn), range(12)))
    assert len(calls) == 1, f"探针被调用 {len(calls)} 次，应为 1"
    assert all(r == (True, "ok") for r in res)
    egress._PROBE_CACHE.clear()
