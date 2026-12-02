# -*- coding: utf-8 -*-
"""知乎读节流 + 巡检撞墙即停。

钉住的是 2026-11-25 那次归因修正的两条结论：

1. **unhuman 是频率惩罚窗口，不是账号级永久降权** —— 所以两个动作必须成立：
   读请求按账号排队（`zhihu_rate`）、撞一次就跳过该账号本轮剩余帖（`sweep`）。
2. **一条帖只打一个读接口** —— 旧实现打两个，20 条帖 40 请求/轮，
   每 20 分钟一轮 ≈ 2880 次/天，是"系统自己把号按在墙上"的直接来源。

节流测试用真实单调时钟、很小的时间片（0.05s），不 sleep 出几十秒。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.infra import zhihu_rate as zr  # noqa: E402


@pytest.fixture(autouse=True)
def _clean():
    zr.reset()
    yield
    zr.reset()


# ---------------------------------------------------------------- 节流器
def test_min_gap_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv("ZHIHU_READ_GAP_S", raising=False)
    assert zr.min_gap() == zr.DEFAULT_MIN_GAP_S
    monkeypatch.setenv("ZHIHU_READ_GAP_S", "3.5")
    assert zr.min_gap() == 3.5
    # 脏值不许炸，也不许变成 0（静默关掉节流比报错更危险）
    monkeypatch.setenv("ZHIHU_READ_GAP_S", "abc")
    assert zr.min_gap() == zr.DEFAULT_MIN_GAP_S


def test_first_request_is_not_delayed():
    assert zr.wait_turn(5, gap=0.05) == 0.0


def test_second_request_waits_for_gap():
    zr.wait_turn(5, gap=0.05)
    t0 = time.monotonic()
    slept = zr.wait_turn(5, gap=0.05)
    elapsed = time.monotonic() - t0
    assert slept > 0.02, "同账号第二个请求必须等够间隔"
    assert elapsed >= 0.04


def test_different_accounts_do_not_block_each_other():
    zr.wait_turn(5, gap=0.4)
    t0 = time.monotonic()
    assert zr.wait_turn(6, gap=0.4) == 0.0
    assert time.monotonic() - t0 < 0.05


def test_anonymous_is_never_throttled():
    assert zr.wait_turn(None, gap=5.0) == 0.0


def test_reset_clears_gap():
    zr.wait_turn(5, gap=0.4)
    zr.reset(5)
    assert zr.wait_turn(5, gap=0.4) == 0.0


# ---------------------------------------------------------------- 巡检撞墙即停
def _fake_post(pid, account_id):
    return SimpleNamespace(
        id=pid, account_id=account_id, platform="zhihu", alive=True,
        url=f"https://www.zhihu.com/question/1/answer/{pid}",
        checked_at=None, probe_state="", death_reason="", target_id=None,
        tid=str(pid), published_at=None)


def test_sweep_stops_probing_account_after_unhuman(monkeypatch):
    """#5 第一条就撞 unhuman → 后面同账号的帖一次都不许再打。"""
    from app.services import survival as sv

    posts = [_fake_post(100 + i, 5) for i in range(5)]
    seen: list[int] = []

    class _DB:
        def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: posts)

        def execute(self, *_a, **_kw):
            return SimpleNamespace(all=lambda: [])

        def commit(self):
            pass

        def get(self, *_a, **_kw):
            return None

    def _check(db, post, agg=None):
        seen.append(post.id)
        return True, "unhuman"

    monkeypatch.setattr(sv, "check_post", _check)
    monkeypatch.setattr(sv, "apply_account_decisions", lambda db, agg: {})
    monkeypatch.setattr(sv, "cluster_alert", lambda db: {})
    monkeypatch.setattr(sv, "_refresh_target_stats", lambda db, ids: 0)
    monkeypatch.setattr(sv, "maybe_feedback", lambda db, post: False)

    sv.sweep(_DB(), limit=10, st=SimpleNamespace())
    assert seen == [100], f"撞 unhuman 后应停止探测该账号，实际打了 {seen}"


def test_sweep_keeps_probing_other_accounts(monkeypatch):
    """#5 撞墙只停 #5，#3 的帖照常探 —— 别把"账号"和"平台"搞混。"""
    from app.services import survival as sv

    posts = [_fake_post(200, 5), _fake_post(300, 3), _fake_post(201, 5)]
    seen: list[int] = []

    class _DB:
        def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: posts)

        def execute(self, *_a, **_kw):
            return SimpleNamespace(all=lambda: [])

        def commit(self):
            pass

        def get(self, *_a, **_kw):
            return None

    def _check(db, post, agg=None):
        seen.append(post.id)
        return True, ("unhuman" if post.account_id == 5 else "")

    monkeypatch.setattr(sv, "check_post", _check)
    monkeypatch.setattr(sv, "apply_account_decisions", lambda db, agg: {})
    monkeypatch.setattr(sv, "cluster_alert", lambda db: {})
    monkeypatch.setattr(sv, "_refresh_target_stats", lambda db, ids: 0)
    monkeypatch.setattr(sv, "maybe_feedback", lambda db, post: False)

    sv.sweep(_DB(), limit=10, st=SimpleNamespace())
    assert seen == [200, 300], f"#3 的帖必须照探，#5 剩余帖跳过；实际 {seen}"


# ---------------------------------------------------------------- 单帖单接口
def test_zhihu_probe_hits_only_voters():
    """探测器只许打 voters 一个端点（comments 已删）。"""
    from app.adapters import zhihu as zh

    hits: list[str] = []

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"paging": {"totals": 7}}

    def _request_via(ctx, method, url, **kw):
        hits.append(url)
        return _Resp()

    import app.infra.http as http_mod

    orig = http_mod.request_via
    http_mod.request_via = _request_via
    try:
        ad = zh.ZhihuAdapter()
        ad.ctx = lambda account, **kw: object()
        acc = SimpleNamespace(id=5, platform="zhihu")
        alive, reason, metrics = ad.probe(
            "https://www.zhihu.com/question/1/answer/123", "cookie=1", acc)
    finally:
        http_mod.request_via = orig
    assert alive is True and reason == ""
    assert metrics == {"likes": 7}
    assert len(hits) == 1 and hits[0].endswith("/voters"), hits


# ── 协议路限流不罚号（2026-11-30）────────────────────────────
def test_proto_fail_rate_limited_keeps_draft_hint():
    """协议限流 → needs_human + 文案含"频率过高"（AccountHub 据此判 rate_limited），
    且草稿 id 出现在错误串里供 --publish 原地恢复。"""
    from app.adapters.zhihu import ZhihuAdapter

    r = ZhihuAdapter()._proto_fail(
        {"reason": "rate_limited", "error": "publish HTTP 403: 频率过高",
         "draft_id": "2104999", "needs_human": True}, "文章")
    assert r.ok is False and r.needs_human is True
    assert "频率过高" in (r.error or "") and "2104999" in (r.error or "")
