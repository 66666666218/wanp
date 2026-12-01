"""养号稿每日单发调度器测试（全离线：不建草稿、不发表、不碰后台）。

覆盖：
  1. 双开关闸门（`NURTURE_PUBLISH_ENABLED` + `WX_ALLOW_FREEPUBLISH`）；
  2. 到点前跳过；
  3. 每天每号最多一条（按 due_at 本地日查重）；
  4. 只挑 `status='drafted'` 且 `pushed_accounts` 带草稿 id 的养号稿；
  5. 只碰「全自动发表」标签号；
  6. 拦截（blocked）时不重试、`clicked_at=0`。
"""
from __future__ import annotations

import time

import pytest

from config.settings import settings
from core import db
from publishers import mp_publish, mp_store
from publishers.mp_publish import PublishResult
from publishers.mp_session import MPAccount


@pytest.fixture()
def np_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setattr(settings, "egress_guard", "off")
    monkeypatch.setattr(settings, "burst_alert_webhook", "")
    monkeypatch.setattr(settings, "publish_auto_tag", "全自动发表")
    monkeypatch.setattr(settings, "nurture_publish_enabled", True)
    monkeypatch.setattr(settings, "nurture_publish_at", "00:00")
    return tmp_path


def _seed_account(account_id: int, *, tags: str = "全自动发表",
                  enabled: bool = True) -> MPAccount:
    acct = MPAccount(id=account_id, name=f"号{account_id}", bizuin=f"b{account_id}",
                     tags=tags, enabled=enabled)
    mp_store.save(acct)
    return acct


def _seed_nurture(account_id: int, task_id: int, appmsgid: str, *,
                  status: str = "drafted", bare: bool = False,
                  drafted_at: float | None = None) -> int:
    pushed = str(account_id) if bare else f"{account_id}:{appmsgid}"
    ts = drafted_at if drafted_at is not None else time.time()
    with db.session() as c:
        c.execute(
            "INSERT INTO rewrite_tasks (id, article_id, variant_no, new_title, "
            "src_title, html_path, status, pushed_accounts, drafted_at, "
            "kind, account_id, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(task_id), -int(task_id), 1, f"养号稿{task_id}", "立意",
             f"outputs/{task_id}/v1.html", status, pushed, ts,
             "nurture", int(account_id), ts, ts),
        )
    return int(task_id)


def test_disabled_never_touches_publish(np_db, monkeypatch):
    from server import nurture_publish_scheduler as nps

    monkeypatch.setattr(settings, "nurture_publish_enabled", False)
    monkeypatch.setattr(mp_publish, "publish", lambda *a, **k: pytest.fail("不该发表"))
    res = nps.scheduler.run_once()
    assert res["skipped"] == "disabled" and res["results"] == []


def test_needs_allow_freepublish(np_db, monkeypatch):
    from server import nurture_publish_scheduler as nps

    monkeypatch.setattr(settings, "wx_allow_freepublish", False)
    monkeypatch.setattr(mp_publish, "publish", lambda *a, **k: pytest.fail("不该发表"))
    res = nps.scheduler.run_once()
    assert res["skipped"] == "disabled"


def test_not_yet_skips(np_db, monkeypatch):
    from server import nurture_publish_scheduler as nps

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(nps, "_today_at", lambda hhmm: time.time() + 3600)
    _seed_account(1)
    _seed_nurture(1, 101, "2001")
    called = []
    monkeypatch.setattr(mp_publish, "publish", lambda *a, **k: called.append(k) or PublishResult(verdict="sent"))
    res = nps.scheduler.run_once()
    assert res["skipped"] == "not_yet" and called == []


def test_one_per_account_per_day_and_drafted_only(np_db, monkeypatch):
    from server import nurture_publish_scheduler as nps
    from server import publish_scheduler as ps

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    _seed_account(1)
    # 两篇 drafted（只该发最早的一篇）+ 一篇 rewritten（不该进候选）+ 一篇裸号（没有草稿 id）
    _seed_nurture(1, 101, "2001", drafted_at=time.time() - 7200)
    _seed_nurture(1, 102, "2002", drafted_at=time.time() - 3600)
    _seed_nurture(1, 103, "2003", status="rewritten")
    _seed_nurture(1, 104, "2004", bare=True)

    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=1, name="号A"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(verdict="sent", step="结果判定",
                                                      clicked=True, raw="ret=0"))
    monkeypatch.setattr(ps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_audit", lambda *a, **k: None)

    res = nps.scheduler.run_once()
    assert [r["appmsgid"] for r in res["results"]] == ["2001"]
    rows = db.list_schedules(account_id=1)
    assert len(rows) == 1 and rows[0]["created_by"] == "nurture_scheduler"
    assert rows[0]["mode"] == "publish" and rows[0]["status"] == "sent"
    assert rows[0]["task_id"] == 101

    # 同一轮再跑：当天已排过 → 不再建任务
    res2 = nps.scheduler.run_once()
    assert res2["results"] == [] and len(db.list_schedules(account_id=1)) == 1


def test_only_tagged_accounts(np_db, monkeypatch):
    from server import nurture_publish_scheduler as nps
    from server import publish_scheduler as ps

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    _seed_account(1, tags="全自动发表")
    _seed_account(2, tags="需扫码")
    _seed_nurture(1, 101, "2001")
    _seed_nurture(2, 102, "2002")

    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=i, name=f"号{i}"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(verdict="sent", clicked=True, raw="ret=0"))
    monkeypatch.setattr(ps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_audit", lambda *a, **k: None)

    res = nps.scheduler.run_once()
    assert [r["account_id"] for r in res["results"]] == [1]
    assert {r["account_id"] for r in db.list_schedules()} == {1}


def test_status_lists_untagged_accounts(np_db, monkeypatch):
    """启用了但没打「全自动发表」的号必须在状态里点出来（养号单发会跳过它们）。"""
    from server import nurture_publish_scheduler as nps

    _seed_account(1, tags="全自动发表")
    _seed_account(2, tags="需扫码")
    _seed_account(3, tags="", enabled=False)   # 停用的号不算

    st = nps.scheduler.status()
    assert [a["id"] for a in st["untagged_accounts"]] == [2]
    assert st["untagged_accounts"][0]["tags"] == "需扫码"


def test_status_untagged_empty_when_tag_filter_off(np_db, monkeypatch):
    from server import nurture_publish_scheduler as nps

    monkeypatch.setattr(settings, "publish_auto_tag", "")
    _seed_account(1, tags="")
    assert nps.scheduler.status()["untagged_accounts"] == []


def test_blocked_does_not_retry_or_click(np_db, monkeypatch):
    from server import nurture_publish_scheduler as nps
    from server import publish_scheduler as ps

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_max_attempts", 3)
    _seed_account(1)
    _seed_nurture(1, 101, "2001")

    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=1, name="号A"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(
                            verdict="blocked", step="逐篇链接校验", clicked=False,
                            error="第 1 篇：发现他人链接", retryable=False))
    monkeypatch.setattr(ps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_audit", lambda *a, **k: None)

    res = nps.scheduler.run_once()
    assert res["results"][0]["verdict"] == "blocked"
    row = db.get_schedule(res["results"][0]["schedule_id"])
    assert row["status"] == "failed" and row["clicked_at"] == 0
    assert row["next_try_at"] == 0
    assert db.claim_due(limit=5) == []

    # 次日重来：今天这条已终结，不再排；换一天（模拟）后仍排同一篇
    assert db.nurture_scheduled_today(1) is True


def test_blocked_article_not_repeated_next_day(np_db, monkeypatch):
    """被拦下的那篇转人工，次日换下一篇 —— 否则 limit=1 永远卡在同一篇。"""
    from server import nurture_publish_scheduler as nps
    from server import publish_scheduler as ps

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    _seed_account(1)
    _seed_nurture(1, 101, "2001", drafted_at=time.time() - 7200)
    _seed_nurture(1, 102, "2002", drafted_at=time.time() - 3600)

    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=1, name="号A"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(
                            verdict="blocked", step="逐篇链接校验", clicked=False,
                            error="第 1 篇：发现他人链接", retryable=False))
    monkeypatch.setattr(ps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(nps, "_audit", lambda *a, **k: None)

    nps.scheduler.run_once()
    # 101 已经有过一次不取消的养号发表任务 → 次日候选只剩 102
    assert [r["id"] for r in db.nurture_drafted(1, limit=5)] == [102]
