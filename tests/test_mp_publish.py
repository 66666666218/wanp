"""定时发表测试（全离线：不开浏览器、不发任何真实请求）。

覆盖四类最要紧的事：
  1. 开关关着时**根本不进浏览器**（能力默认不存在）
  2. 草稿核对/标题快照不一致必须拦下
  3. 三态判定表 + "点过就不重试"的幂等保证
  4. 老库升级后定时表存在
  5. 全稿逐篇审查、授权及点击顺序（假浏览器）
"""
from __future__ import annotations

import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from sqlite3 import OperationalError
from threading import Event
from types import SimpleNamespace

import pytest

from config.settings import settings
from core import db
from publishers import mp_publish
from publishers.mp_draft import DraftResult
from publishers.mp_editor_snapshot import EditorItem, EditorSnapshot, SnapshotError
from publishers.mp_publish import PublishResult
from publishers.mp_publish_links import item_binding, task_source
from publishers.mp_session import MPAccount


@pytest.fixture()
def pub_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    monkeypatch.setattr(settings, "egress_guard", "off")
    monkeypatch.setattr(settings, "burst_alert_webhook", "")
    return tmp_path


@pytest.fixture()
def acct():
    return MPAccount(id=1, name="号A", token="tk", bizuin="111")


@pytest.fixture()
def no_browser(monkeypatch):
    """任何进入浏览器的调用都直接让测试失败。"""
    monkeypatch.setattr(mp_publish, "_run_browser",
                        lambda *a, **k: pytest.fail("不该进浏览器"))
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **k: None)
    monkeypatch.setattr(mp_publish, "_http_precheck",
                        lambda *a, **k: (True, ""))


# ---------------- 1. 开关闸门 ----------------
def test_disabled_by_default_blocks_without_browser(monkeypatch, acct, no_browser):
    monkeypatch.setattr(settings, "wx_allow_freepublish", False)
    r = mp_publish.publish(acct, "100", "publish", expected_title="标题")
    assert r.verdict == "blocked" and r.step == "开关"
    assert r.clicked is False and r.retryable is False


def test_mass_needs_second_key(monkeypatch, acct, no_browser):
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_allow_mass", False)
    r = mp_publish.publish(acct, "100", "mass", expected_title="标题")
    assert r.verdict == "blocked" and "群发" in r.error
    assert "PUBLISH_ALLOW_MASS" in r.error


def test_mass_needs_confirmation_before_browser(monkeypatch, acct, no_browser):
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    r = mp_publish.publish(acct, "100", "mass")
    assert r.verdict == "blocked" and r.step == "群发确认"


def test_publish_allowed_still_needs_draft_check(monkeypatch, acct, no_browser):
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "egress_guard", "off")
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **k: PublishResult(
        verdict="blocked", step="草稿核对", error="草稿不在箱"))
    r = mp_publish.publish(acct, "100", expected_title="标题", dry_run=True)
    assert r.verdict == "blocked" and r.step == "草稿核对"


# ---------------- 2. 草稿核对 ----------------
def test_verify_draft_missing(monkeypatch, acct):
    monkeypatch.setattr(mp_publish.mp_draft, "get_draft_item",
                        lambda a, m: None)
    r = mp_publish.verify_draft(acct, "100", expected_title="标题")
    assert r is not None and r.verdict == "blocked" and "不在草稿箱" in r.error


def test_verify_draft_title_changed(monkeypatch, acct):
    monkeypatch.setattr(mp_publish.mp_draft, "get_draft_item",
                        lambda a, m: {"title": "被改过的标题"})
    r = mp_publish.verify_draft(acct, "100", expected_title="原标题")
    assert r is not None and r.verdict == "blocked"
    assert "标题已被改动" in r.error


def test_verify_draft_ok(monkeypatch, acct):
    monkeypatch.setattr(mp_publish.mp_draft, "get_draft_item",
                        lambda a, m: {"title": "原标题"})
    assert mp_publish.verify_draft(acct, "100", expected_title="原标题") is None


def test_precheck_failure_is_retryable(monkeypatch, acct, no_browser):
    """预检没过 = 一定没点过提交 → 可重试。"""
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "egress_guard", "off")
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **k: None)
    monkeypatch.setattr(mp_publish, "_http_precheck",
                        lambda *a, **k: (False, "预检未通过"))
    r = mp_publish.publish(acct, "100", "publish", expected_title="标题")
    assert r.verdict == "failed" and r.step == "预检"
    assert r.retryable is True and r.clicked is False


def test_precheck_67010_is_declare(monkeypatch, acct):
    """67010 = 创作来源待声明（2026-11-27 实测）→ 预检放行，
    发表时自动点「无需声明并发表」，不算失败。"""
    class _Resp:
        status_code = 200
        text = '{"base_resp":{"ret":67010,"err_msg":"need declare"}}'

    class _Sess:
        def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(mp_publish, "session_from", lambda a: _Sess())
    ok, why = mp_publish._http_precheck(acct, "100")
    assert ok is True, why
    assert "无需声明" in why


@pytest.mark.parametrize("body", ["{\"base_resp\":{\"ret\":\"private\"}}", "<html>private</html>"])
def test_precheck_does_not_echo_raw_response(monkeypatch, acct, body: str):
    def post(*args, **kwargs):
        assert kwargs["params"]["for_check"] == "1"
        assert kwargs["allow_redirects"] is False
        return SimpleNamespace(status_code=200, text=body)

    monkeypatch.setattr(mp_publish, "session_from", lambda a: SimpleNamespace(post=post))
    ok, why = mp_publish._http_precheck(acct, "100")
    assert not ok and "private" not in why


def test_publish_selectors_carry_new_button():
    """新版编辑器的「发表」按钮 (#js_send button.mass_send) 必须在候选里。"""
    assert "#js_send button.mass_send" in mp_publish.PUBLISH_SELECTORS
    assert mp_publish.PUBLISH_SELECTORS[0] == mp_publish.SEL_PUBLISH


def test_decline_js_targets_declare_dialog_only():
    """_DECLINE_JS 只点「创作来源」弹窗里的「无需声明并发表」，别的一律不点。"""
    src = mp_publish._DECLINE_JS
    assert "创作来源" in src
    assert "无需声明并发表" in src


def test_result_query_response_is_not_evidence():
    """masssendpage?f=json&preview_appmsgid= 是结果查询页，ret=0 ≠ 已发表
    （2026-11-27 误判教训：发表记录 28 次没变却被判 sent）。"""
    assert mp_publish._is_result_query(
        "https://mp.weixin.qq.com/cgi-bin/masssendpage?f=json&preview_appmsgid=100")
    assert not mp_publish._is_result_query(
        "https://mp.weixin.qq.com/cgi-bin/appmsgpublish?sub=submit")


def test_scan_js_only_recognizes_wechat_verify():
    """_SCAN_JS 只识别「微信验证」扫码窗，不点任何东西。"""
    src = mp_publish._SCAN_JS
    assert "微信验证" in src
    assert "管理员" in src
    assert "need_scan" in src


# ---------------- 3. 三态判定表 ----------------
@pytest.mark.parametrize("ret,clicked,mode,verdict,retry", [
    (0, True, "publish", "sent", False),
    (0, True, "mass", "sent", False),
    (-6, True, "publish", "failed", True),      # 明确错误码, 发表可重试
    (-6, True, "mass", "unknown", False),       # 群发整页跳转, 一律不确定
    (200003, True, "publish", "failed", True),
    (99999999, True, "publish", "unknown", False),  # 不认识的码 = 看不懂
    (None, True, "publish", "unknown", False),
    ("abc", True, "publish", "unknown", False),
])
def test_verdict_table(ret, clicked, mode, verdict, retry):
    v, r = mp_publish._verdict_from_response(ret, clicked=clicked, mode=mode)
    assert (v, r) == (verdict, retry), f"ret={ret} clicked={clicked} mode={mode}"


def test_verdict_unclicked_failure_is_retryable():
    assert mp_publish._verdict_from_response(None, clicked=False) == ("failed", True)


def test_for_check_response_not_treated_as_send():
    """预检 ret=0 只代表"可以发"，不能当成"已发"。"""
    assert mp_publish._is_for_check(
        "https://mp.weixin.qq.com/cgi-bin/masssend?t=ajax-response&for_check=1")
    assert not mp_publish._is_for_check(
        "https://mp.weixin.qq.com/cgi-bin/masssend?t=ajax-response")


def test_ret_of_parses_shapes():
    assert mp_publish._ret_of('{"base_resp":{"ret":0}}') == 0
    assert mp_publish._ret_of('{"ret":-6}') == -6
    assert mp_publish._ret_of('{"errcode":0}') == 0
    assert mp_publish._ret_of("<html>不是 json</html>") is None


def test_mass_send_evidence_is_only_the_real_submit_endpoint():
    """2026-12-01 号10 实测：只有 POST masssend?is_release_publish_page=1 算提交证据。

    预检（for_check）、检查类（check_*/get_*）、结果查询页都不算 —— 它们
    的 ret=0 曾分别被误判成 sent（号2/号7 教训）。
    """
    ok = mp_publish._is_submit_evidence
    mass = "https://mp.weixin.qq.com/cgi-bin/masssend?t=ajax-response&is_release_publish_page=1"
    assert ok(mass)
    assert not ok(mass + "&for_check=1")                       # 预检
    assert not ok(mp_publish.MP + "/cgi-bin/masssend?action=check_music&is_release_publish_page=1")
    assert not ok(mp_publish.MP + "/cgi-bin/masssendpage?f=json&preview_appmsgid=1")
    assert ok(mp_publish.MP + "/cgi-bin/appmsgpublish?sub=submit")   # publish 真提交
    assert ok(mp_publish.MP + "/cgi-bin/freepublish/submit")
    assert not ok(mp_publish.MP + "/cgi-bin/masssendpage?t=mass/send&type=10")


def test_url_redirect_verdict():
    """跳转 ≠ 已发：群发整页跳到 masssendpage，最终提交结果看不见。"""
    mass_url = "https://mp.weixin.qq.com/cgi-bin/masssendpage?t=mass/send&type=10&appmsgid=100"
    # mass 一律 unknown，否则会误报"已推给全部粉丝"
    assert mp_publish._verdict_from_url(mass_url, mode="mass") == "unknown"
    # publish 跳到发表结果是可信的成功证据
    assert mp_publish._verdict_from_url(
        "https://mp.weixin.qq.com/cgi-bin/appmsgpublish?sub=list", mode="publish") == "sent"
    # 不相关的页面不给结论
    assert mp_publish._verdict_from_url(
        "https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit", mode="publish") is None


# ---------------- 4. 幂等 / 迁移 ----------------
def test_schema_v2_creates_table(pub_db):
    c = db.connect()
    # v2 引入 publish_schedules；v3 又加了 merge_batches 与 notify/source_task_ids
    assert int(c.execute("PRAGMA user_version").fetchone()[0]) >= 2
    assert c.execute("SELECT name FROM sqlite_master WHERE name='publish_schedules'"
                     ).fetchone() is not None
    idx = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND tbl_name='publish_schedules'")}
    c.close()
    assert {"ix_publish_due", "ux_publish_active"} <= idx


def test_same_draft_only_one_active(pub_db):
    a = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1)
    b = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() + 60)
    assert a and b == 0, "同一草稿不能有两条在途"
    # 换一个号可以
    assert db.create_schedule(account_id=2, appmsgid="100", due_at=time.time() + 60)


def _merge_batch_with_binding(account_id: int, sid: int, *, status: str = "scheduled") -> None:
    """登记一条与排程一致的合并批次（补发条件需要 item_binding 非空）。"""
    with db.session() as c:
        c.execute(
            "INSERT INTO merge_batches (account_id, merge_date, item_count, "
            "source_task_ids, source_appmsgids, merged_appmsgid, item_binding, "
            "schedule_id, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,0,0)",
            (account_id, "2026-12-01", 2, "1,2", "101,102", "100",
             '{"version":1}', sid, status))


def test_mass_same_day_still_rejected_for_normal_creation(pub_db):
    """没有补发入口，同号同日第二条群发依旧被拒（原有保护不回归）。"""
    first = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time(),
                               mode="mass", confirm_mass=True)
    second = db.create_schedule(account_id=1, appmsgid="200", due_at=time.time() + 60,
                                mode="mass", confirm_mass=True)
    assert first and second == 0
    # publish 模式不受群发频率限制
    assert db.create_schedule(account_id=1, appmsgid="200", due_at=time.time() + 60)


def test_resend_requires_uncertain_clicked_mass(pub_db):
    """未点过提交、非 mass、非 unknown 的任务都不能补发。"""
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time(),
                             mode="mass", confirm_mass=True)
    _merge_batch_with_binding(1, sid)
    assert db.create_resend_schedule(account_id=1, appmsgid="100",
                                     due_at=time.time() + 60,
                                     previous_schedule_id=sid) == 0
    # 已点提交但状态不是 unknown（例如 sent）也不能补发
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET status='sent', clicked_at=? WHERE id=?",
                  (time.time(), sid))
    assert db.create_resend_schedule(account_id=1, appmsgid="100",
                                     due_at=time.time() + 60,
                                     previous_schedule_id=sid) == 0


def test_resend_blocked_when_account_has_real_sent_mass_today(pub_db):
    """今天真发出去过群发，就绝不再补发。"""
    sent = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time(),
                              mode="mass", confirm_mass=True)
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET status='sent', sent_at=? WHERE id=?",
                  (time.time(), sent))
    prev = db.create_schedule(account_id=1, appmsgid="200", due_at=time.time(),
                              mode="mass", confirm_mass=True)
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET status='unknown', clicked_at=? WHERE id=?",
                  (time.time(), prev))
    _merge_batch_with_binding(1, prev)
    assert db.create_resend_schedule(account_id=1, appmsgid="200",
                                     due_at=time.time() + 60,
                                     previous_schedule_id=prev) == 0


def test_resend_requires_unique_scheduled_batch(pub_db):
    """没有批次、批次状态不是 scheduled、或批次没绑定该排程都不能补发。"""
    prev = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time(),
                              mode="mass", confirm_mass=True)
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET status='unknown', clicked_at=? WHERE id=?",
                  (time.time(), prev))
    # 完全没有批次
    assert db.create_resend_schedule(account_id=1, appmsgid="100",
                                     due_at=time.time() + 60,
                                     previous_schedule_id=prev) == 0
    _merge_batch_with_binding(1, prev)
    with db.session() as c:
        c.execute("UPDATE merge_batches SET status='sent' WHERE account_id=1")
    assert db.create_resend_schedule(account_id=1, appmsgid="100",
                                     due_at=time.time() + 60,
                                     previous_schedule_id=prev) == 0


def test_resend_relinks_batch_and_keeps_old_row(pub_db):
    """满足全部条件才建新任务；批次改指新排程，旧 unknown 行原样保留。"""
    prev = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time(),
                              mode="mass", confirm_mass=True,
                              source_task_ids="1,2", task_id=1)
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET status='unknown', clicked_at=? WHERE id=?",
                  (time.time(), prev))
    _merge_batch_with_binding(1, prev)
    sid = db.create_resend_schedule(account_id=1, appmsgid="100",
                                    due_at=time.time() + 60,
                                    previous_schedule_id=prev)
    assert sid and sid != prev
    row = db.get_schedule(sid)
    assert (row["mode"], row["status"], row["confirm_mass"], row["clicked_at"]) == (
        "mass", "pending", 1, 0.0)
    assert row["source_task_ids"] == "1,2" and row["title"] == ""
    old = db.get_schedule(prev)
    assert old["status"] == "unknown" and float(old["clicked_at"]) > 0
    batch, = db.merge_batches_for_draft(1, "100")
    assert int(batch["schedule_id"]) == sid and batch["status"] == "scheduled"
    # 再补一次就被 ux_publish_active 拦住（新任务仍在途）
    # 再补一次：批次此刻已改指新排程，与旧排程不再一致，同样被拒
    assert db.create_resend_schedule(account_id=1, appmsgid="100",
                                     due_at=time.time() + 120,
                                     previous_schedule_id=prev) == 0


def test_resend_accepts_followed_unknown_batch(pub_db):
    """`finish_schedule` 会把结果未知的合并批次跟随成 unknown；补发要照旧认它。"""
    prev = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time(),
                              mode="mass", confirm_mass=True,
                              source_task_ids="1,2", task_id=1,
                              created_by="merge_scheduler")
    _merge_batch_with_binding(1, prev)
    claim = db.claim_schedule_now(prev)
    assert claim is not None
    assert db.record_schedule_click(claim)
    assert db.finish_schedule(claim, verdict="unknown", clicked=True)
    batch, = db.merge_batches_for_draft(1, "100")
    assert batch["status"] == "unknown" and int(batch["schedule_id"]) == prev
    sid = db.create_resend_schedule(account_id=1, appmsgid="100",
                                    due_at=time.time() + 60,
                                    previous_schedule_id=prev)
    assert sid and sid != prev
    batch, = db.merge_batches_for_draft(1, "100")
    assert int(batch["schedule_id"]) == sid and batch["status"] == "unknown"


def test_claim_due_is_exclusive(pub_db):
    db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1)
    first = db.claim_due(limit=5)
    second = db.claim_due(limit=5)
    assert len(first) == 1 and second == []


def test_finish_schedule_follows_merge_batch_status(pub_db):
    """2026-12-02 实测缺口：批次建好后一直停在 scheduled。

    结果必须跟随到批次，但只能改「正指向本条排程、同号同稿」的批次；
    普通任务不建批次，可重试的失败也不能把批次提前改掉。
    """
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1,
                             mode="mass", confirm_mass=True, source_task_ids="1,2",
                             task_id=1, created_by="merge_scheduler")
    _merge_batch_with_binding(1, sid)
    claim, = db.claim_due()
    assert db.finish_schedule(claim, verdict="sent", clicked=True)
    batch, = db.merge_batches_for_draft(1, "100")
    assert batch["status"] == "sent"
    assert db.get_schedule(sid)["status"] == "sent"
    stats = db.merge_stats("2026-12-01")  # 批次日期由 `_merge_batch_with_binding` 固定
    assert stats["sent"] == 1 and stats["scheduled"] == 0

    # 可重试的失败仍保持 scheduled —— 排程自己退避重跑，批次不能先落 failed。
    # 先重置第一条（建新排程会被 ux_publish_active 拦住）。
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET status='pending', clicked_at=0, "
                  "lease_until=0, attempts=0, next_try_at=0 WHERE id=?", (sid,))
        c.execute("UPDATE merge_batches SET status='scheduled' "
                  "WHERE account_id=1 AND schedule_id=?", (sid,))
    retry = db.claim_schedule_now(sid)
    assert retry is not None
    assert db.finish_schedule(retry, verdict="failed", retry_at=time.time() + 300)
    batch, = db.merge_batches_for_draft(1, "100")
    assert batch["status"] == "scheduled" and db.get_schedule(sid)["status"] == "pending"


def test_follow_skips_foreign_or_unbound_batches(pub_db):
    """跟随只认同号同稿且正指向本条排程的合并批次。"""
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1,
                             source_task_ids="1,2", task_id=1,
                             created_by="merge_scheduler")
    with db.session() as c:
        c.execute(
            "INSERT INTO merge_batches (account_id, merge_date, item_count, "
            "source_task_ids, source_appmsgids, merged_appmsgid, item_binding, "
            "schedule_id, status, created_at, updated_at) "
            "VALUES (2, '2026-12-01', 2, '1,2', '100,101', '100', '{}', ?, "
            "'scheduled', 0, 0)", (sid,))
    claim, = db.claim_due()
    assert db.finish_schedule(claim, verdict="sent", clicked=True)
    # 别的号引用同一排程：不是它的批次，不能跟着改
    batch, = db.merge_batches_for_draft(2, "100")
    assert batch["status"] == "scheduled"
    # 普通任务（非合并建）没有批次
    sid2 = db.create_schedule(account_id=1, appmsgid="101", due_at=time.time() - 1)
    assert db.finish_schedule(db.claim_schedule_now(sid2), verdict="sent", clicked=True)
    assert db.merge_batches_for_draft(1, "101") == []


def test_backfill_follows_only_terminal_schedules(pub_db):
    """老库批次停在 scheduled：只按已终态的排程补正，在途/未取消的不动。"""
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1,
                             source_task_ids="1,2", task_id=1,
                             created_by="merge_scheduler")
    with db.session() as c:
        c.execute(
            "INSERT INTO merge_batches (account_id, merge_date, item_count, "
            "source_task_ids, source_appmsgids, merged_appmsgid, item_binding, "
            "schedule_id, status, created_at, updated_at) "
            "VALUES (1, '2026-12-01', 2, '1,2', '100,101', '100', '{}', ?, "
            "'scheduled', 0, 0)", (sid,))
        c.execute("UPDATE publish_schedules SET status='sent' WHERE id=?", (sid,))
    assert db.backfill_merge_batch_status() == 1
    batch, = db.merge_batches_for_draft(1, "100")
    assert batch["status"] == "sent"
    # 再跑一次是幂等的，不会把已终态批次改回去
    assert db.backfill_merge_batch_status() == 0

    sid2 = db.create_schedule(account_id=2, appmsgid="200", due_at=time.time() - 1,
                              source_task_ids="3", created_by="merge_scheduler")
    with db.session() as c:
        c.execute(
            "INSERT INTO merge_batches (account_id, merge_date, item_count, "
            "source_task_ids, source_appmsgids, merged_appmsgid, item_binding, "
            "schedule_id, status, created_at, updated_at) "
            "VALUES (2, '2026-12-01', 1, '3', '200', '200', '{}', ?, "
            "'scheduled', 0, 0)", (sid2,))
        # 排程仍在途：批次保持 scheduled，等 finish_schedule 正常跟随
        c.execute("UPDATE publish_schedules SET status='running' WHERE id=?", (sid2,))
    assert db.backfill_merge_batch_status() == 0
    batch, = db.merge_batches_for_draft(2, "200")
    assert batch["status"] == "scheduled"


def test_recover_stale_lands_unknown_not_pending(pub_db):
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1)
    db.claim_due(limit=5)
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET lease_until=? WHERE id=?",
                  (time.time() - 10, sid))
    assert db.recover_stale() == 1
    row = db.get_schedule(sid)
    assert row["status"] == "unknown", "崩溃遗留必须是 unknown, 绝不能重排"
    assert db.claim_due(limit=5) == [], "unknown 不能再被调度到"


def test_backoff_not_immediately_retried(pub_db):
    """next_try_at 必须是独立判断, 不能回落到已经过去的 due_at。"""
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 100)
    claim, = db.claim_due(limit=5)
    assert db.finish_schedule(claim, verdict="failed", retry_at=time.time() + 300)
    assert db.claim_due(limit=5) == [], "退避期内不该被定时任务抢到"
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET next_try_at=? WHERE id=?", (time.time() - 1, sid))
    assert len(db.claim_due(limit=5)) == 1


def test_old_claim_cannot_modify_new_attempt_with_same_lease(pub_db, monkeypatch):
    now = time.time()
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: now))
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=now - 1)
    first, = db.claim_due()
    assert db.finish_schedule(first, verdict="failed", retry_at=now + 300)
    second = db.claim_schedule_now(sid)  # 立即执行可跳过退避
    assert second["lease_until"] == first["lease_until"] and second["attempts"] == 2
    assert not db.record_schedule_click(first)
    assert not db.finish_schedule(first, verdict="sent", clicked=True)
    assert db.record_schedule_click(second)
    marker = db.get_schedule(sid)["clicked_at"]
    assert marker > 0 and not db.record_schedule_click(second)
    assert db.finish_schedule(second, verdict="failed", retry_at=now + 300)
    row = db.get_schedule(sid)
    assert (row["status"], row["next_try_at"], row["clicked_at"]) == ("failed", 0, marker)
    assert db.claim_schedule_now(sid) is None
    assert db.claim_due() == []


def test_clicked_pending_legacy_row_does_not_consume_due_limit(pub_db):
    now = time.time()
    marked = db.create_schedule(account_id=1, appmsgid="100", due_at=now - 60)
    clean = db.create_schedule(account_id=1, appmsgid="101", due_at=now - 1)
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET clicked_at=? WHERE id=?", (now, marked))
    assert [row["id"] for row in db.claim_due(limit=1)] == [clean]
    assert db.claim_schedule_now(marked) is None


def test_cancel_only_pending(pub_db):
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() + 60)
    assert db.cancel_schedule(sid) is True
    assert db.cancel_schedule(sid) is False


def test_task_by_id_roundtrip(pub_db):
    with db.session() as c:
        c.execute("INSERT INTO rewrite_tasks (article_id, variant_no, new_title, "
                  "html_path, status) VALUES (?,?,?,?,?)",
                  (9, 1, "某标题", "outputs/x/v1.html", "rewritten"))
        tid = int(c.execute("SELECT id FROM rewrite_tasks WHERE article_id=9"
                            ).fetchone()[0])
    t = db.task_by_id(tid)
    assert t is not None and t["new_title"] == "某标题"


# ---------------- 5. 调度器 ----------------
def test_scheduler_disabled_by_default(monkeypatch, pub_db):
    from server import publish_scheduler

    monkeypatch.setattr(settings, "wx_allow_freepublish", False)
    before = mp_publish.publish
    res = publish_scheduler.scheduler.run_once()
    assert res["skipped"] == "disabled"
    assert mp_publish.publish is before, "关闭时不该碰发表实现"


def test_scheduler_never_retries_clicked_failure(monkeypatch, pub_db):
    """点过提交的失败：落 failed, 且不再回到 pending。"""
    from publishers import mp_store
    from server import publish_scheduler

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    sid = db.create_schedule(account_id=1, appmsgid="100",
                             due_at=time.time() - 1, title="标题")
    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=1, name="号A"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(
                            verdict="unknown", step="结果判定", clicked=True,
                            error="超时", retryable=False))
    monkeypatch.setattr(publish_scheduler, "_notify", lambda *a, **k: None)
    res = publish_scheduler.scheduler.run_once()
    assert res["results"][0]["verdict"] == "unknown"
    row = db.get_schedule(sid)
    assert row["status"] == "unknown" and row["clicked_at"] > 0
    assert db.claim_due(limit=5) == []


def test_scheduler_retries_unclicked_failure(monkeypatch, pub_db):
    from publishers import mp_store
    from server import publish_scheduler

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_max_attempts", 3)
    sid = db.create_schedule(account_id=1, appmsgid="100",
                             due_at=time.time() - 1, title="标题")
    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=1, name="号A"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(
                            verdict="failed", step="预检", clicked=False,
                            error="预检没过", retryable=True))
    monkeypatch.setattr(publish_scheduler, "_notify", lambda *a, **k: None)
    publish_scheduler.scheduler.run_once()
    row = db.get_schedule(sid)
    assert row["status"] == "pending" and row["next_try_at"] > time.time()
    assert row["clicked_at"] == 0


def test_scheduler_gives_up_after_max_attempts(monkeypatch, pub_db):
    from publishers import mp_store
    from server import publish_scheduler

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_max_attempts", 1)
    sid = db.create_schedule(account_id=1, appmsgid="100",
                             due_at=time.time() - 1, title="标题")
    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=1, name="号A"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(
                            verdict="failed", step="预检", clicked=False,
                            error="预检没过", retryable=True))
    monkeypatch.setattr(publish_scheduler, "_notify", lambda *a, **k: None)
    publish_scheduler.scheduler.run_once()
    assert db.get_schedule(sid)["status"] == "failed"


def test_scheduler_sent_marks_sent(monkeypatch, pub_db):
    from publishers import mp_store
    from server import publish_scheduler

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    sid = db.create_schedule(account_id=1, appmsgid="100",
                             due_at=time.time() - 1, title="标题")
    monkeypatch.setattr(mp_store, "get", lambda i: MPAccount(id=1, name="号A"))
    monkeypatch.setattr(mp_publish, "publish",
                        lambda *a, **k: PublishResult(
                            verdict="sent", step="结果判定", clicked=True, raw="ret=0"))
    monkeypatch.setattr(publish_scheduler, "_notify", lambda *a, **k: None)
    publish_scheduler.scheduler.run_once()
    row = db.get_schedule(sid)
    assert row["status"] == "sent" and row["sent_at"] > 0


# ---------------- 6. 护栏与接口 ----------------
@pytest.fixture()
def publish_client(monkeypatch, pub_db):
    from fastapi.testclient import TestClient

    from core import cloud_license
    from server.main import create_app

    monkeypatch.setattr(settings, "api_token", "offline-test")
    monkeypatch.setattr(cloud_license, "status", lambda **kw: SimpleNamespace(valid=True))
    # 不进 lifespan，不启动后台线程；并发由测试显式控制。
    return TestClient(create_app(), headers={"Authorization": "Bearer offline-test"})


@pytest.mark.parametrize("status", ["running", "unknown", "sent", "canceled", "failed", "pending"])
def test_now_refuses_uncertain_terminal_or_marked_task(publish_client, monkeypatch, status):
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(mp_publish, "publish", lambda *a, **kw: pytest.fail("不应进入发表流程"))
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1)
    marker = time.time() if status in ("pending", "failed") else 0
    with db.session() as c:
        c.execute("UPDATE publish_schedules SET status=?, clicked_at=? WHERE id=?", (status, marker, sid))
    response = publish_client.post(f"/api/publish/schedules/{sid}/now")
    assert response.status_code == 409
    expected = "已标记提交" if marker else status
    assert expected in response.json()["detail"]
    row = db.get_schedule(sid)
    assert (row["status"], row["attempts"], row["clicked_at"]) == (status, 0, marker)


def test_now_missing_and_other_active_schedule(publish_client, monkeypatch):
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(mp_publish, "publish", lambda *a, **kw: pytest.fail("不应进入发表流程"))
    assert publish_client.post("/api/publish/schedules/999/now").status_code == 404
    args = dict(account_id=1, appmsgid="100", due_at=time.time() + 300)
    failed = db.create_schedule(**args)
    claim = db.claim_schedule_now(failed)
    assert claim is not None and db.finish_schedule(claim, verdict="failed")
    pending = db.create_schedule(**args)
    assert pending
    response = publish_client.post(f"/api/publish/schedules/{failed}/now")
    assert response.status_code == 409 and "同号同稿" in response.json()["detail"]
    assert db.get_schedule(pending)["status"] == "pending"
    assert db.get_schedule(failed)["status"] == "failed"


def test_now_storage_failure_is_reported_without_running(publish_client, monkeypatch):
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(mp_publish, "publish", lambda *a, **kw: pytest.fail("不应进入发表流程"))

    def busy(sid: int) -> None:
        raise OperationalError("offline DB diagnostic")

    monkeypatch.setattr(db, "claim_schedule_now", busy)
    response = publish_client.post("/api/publish/schedules/1/now")
    assert response.status_code == 503 and response.json() == {"detail": "无法领取定时发表任务"}


def _cli_now_args(sid: int) -> SimpleNamespace:
    return SimpleNamespace(merge_status=False, merge=False, list=False, status=False, run=False, now=sid)


@pytest.mark.parametrize("winner", ["http", "scheduler"])
def test_now_and_scheduler_share_one_claim(publish_client, monkeypatch, acct, winner):
    from main import cmd_publish
    from publishers import mp_store
    from server import publish_scheduler

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_max_attempts", 3)
    monkeypatch.setattr(mp_store, "get", lambda i: acct)
    monkeypatch.setattr(publish_scheduler, "_notify", lambda *a, **kw: None)
    enter, release = Event(), Event()
    calls: list[str] = []

    def fake_publish(*args, on_before_click, **kwargs) -> PublishResult:
        calls.append("publish")
        if enter.is_set():
            pytest.fail("另一入口不能再次进入发表")
        enter.set()
        assert release.wait(10), "并发测试未释放已领取的执行方"
        on_before_click(())
        # 即使浏览器在标记后返回一个可重试的错误，也不能信旧 Row 重排。
        return PublishResult(verdict="failed", step="模拟", error="提交结果不明确", retryable=True)

    monkeypatch.setattr(mp_publish, "publish", fake_publish)
    sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1)
    path = f"/api/publish/schedules/{sid}/now"
    scheduler = publish_scheduler.PublishScheduler()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = (pool.submit(publish_client.post, path) if winner == "http" else
                  pool.submit(scheduler.run_once))
        try:
            assert enter.wait(10), "首个执行方未领取任务"
            if winner == "http":
                assert scheduler.run_once()["results"] == []
            else:
                response = publish_client.post(path)
                assert response.status_code == 409 and "running" in response.json()["detail"]
            assert cmd_publish(_cli_now_args(sid)) == 1
        finally:
            release.set()
        result = future.result(timeout=10)
    if winner == "http":
        assert result.status_code == 200 and result.json()["verdict"] == "failed"
    else:
        assert result["results"][0]["verdict"] == "failed"
    row = db.get_schedule(sid)
    assert row["status"] == "failed" and row["attempts"] == 1 and row["clicked_at"] > 0
    assert row["next_try_at"] == 0
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: row["updated_at"] + 1800))
    assert scheduler.run_once()["results"] == []
    assert publish_client.post(path).status_code == 409 and calls == ["publish"]


def test_mp_draft_still_has_no_publish_endpoint():
    """旧护栏继续有效：新能力没有渗进 mp_draft.py。"""
    src = open("publishers/mp_draft.py", encoding="utf-8").read().lower()
    for bad in ("freepublish", "masssend", "sendall"):
        assert bad not in src


def test_publish_status_disabled_by_default(monkeypatch):
    from fastapi.testclient import TestClient

    from server.main import create_app

    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(settings, "wx_allow_freepublish", False)
    c = TestClient(create_app())
    d = c.get("/api/publish/status").json()
    assert d["enabled"] is False and d["allow_mass"] is False
    assert d["thread_alive"] is False


def test_create_schedule_rejected_when_disabled(monkeypatch, pub_db):
    from fastapi.testclient import TestClient

    from server.main import create_app

    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(settings, "wx_allow_freepublish", False)
    c = TestClient(create_app())
    r = c.post("/api/publish/schedules",
               json={"appmsgid": "100", "mode": "publish"})
    assert r.status_code == 409


def test_mass_create_needs_confirm(monkeypatch, pub_db):
    from fastapi.testclient import TestClient

    from server.main import create_app

    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    c = TestClient(create_app())
    r = c.post("/api/publish/schedules",
               json={"appmsgid": "100", "mode": "mass", "confirm_mass": False})
    assert r.status_code == 400 and "confirm_mass" in r.json()["detail"]


def test_bad_time_format_rejected(monkeypatch, pub_db):
    from server.routers.publish import _parse_at

    with pytest.raises(Exception):
        _parse_at("明天下午")


def test_publish_result_bool():
    assert bool(PublishResult(ok=True)) is True
    assert bool(PublishResult(ok=False)) is False
    # DraftResult 的既有语义没变
    assert bool(DraftResult(ok=True)) is True


SHARE_A = "https://pan.quark.cn/s/DemoA"
SHARE_B = "https://pan.quark.cn/s/DemoB"


def _source_task(task_id: int, pushed: str, share: str) -> None:
    with db.session() as c:
        c.execute(
            "INSERT INTO rewrite_tasks (id, article_id, variant_no, pushed_accounts, "
            "draft_media_id, my_links) VALUES (?,?,1,?,'100',?)",
            (task_id, 50 + task_id, pushed, share),
        )


def _item(title: str, share: str = "") -> EditorItem:
    body = f'<p><a href="{share}">资料</a></p>' if share else "<p>正文</p>"
    return EditorItem(title, "摘要", body)


def _snapshot(*items: EditorItem, draft: str = "100", account: int = 1) -> EditorSnapshot:
    head = items[0]
    return EditorSnapshot(account, draft, "rev1", items, 0, head.content, head.title)


def _bound_schedule(snapshot: EditorSnapshot, *, legacy: bool = False) -> int:
    _source_task(1, "1:101", SHARE_A)
    _source_task(2, "1:102", SHARE_B)
    if legacy:
        sid = db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1,
                                 task_id=1, source_task_ids="1,2", created_by="merge_scheduler")
        db.create_merge_batch(account_id=1, merge_date="2026-11-26", item_count=2,
                              source_task_ids="1,2", source_appmsgids="101,102",
                              merged_appmsgid="100", schedule_id=sid, status="scheduled")
        return sid
    sources = [task_source(1, draft, i) for i, draft in enumerate(("101", "102"), 1)]
    return db.create_bound_merge_schedule(
        account_id=1, merge_date="2026-11-26", appmsgid="100", due_at=time.time() - 1,
        title=snapshot.items[0].title, notify=False, sources=sources,
        item_binding=item_binding(snapshot, sources),
    )


class _FakeEditor:
    def __init__(self) -> None:
        self.events: list = []
        self.snapshot = _snapshot(_item("首篇", SHARE_A))
        self.reread: EditorSnapshot | None = None
        self.read_error: SnapshotError | None = None
        self.scan = False
        self.url = ""
        # 2026-12-01 实测：点发表后「路线指南」引导先盖住确认窗。
        # guides_after_click=N 表示点提交后还会连续冒出 N 道引导，每关一次递减。
        self.guides = 0
        self.confirm_after_guides = False
        # 确认链（2026-12-01 号10 实测）：点主按钮后要等数秒才渲染。
        self.confirm_dialogs = 0        # 还剩几道确认窗要点
        self.confirm_buttons = ()       # 每道窗的白名单按钮文案
        self.confirm_visible_after = 0  # 前 N 次探测返回"还没出现"
        self._probes = 0
        self.responses: list = []       # 最后一道窗点下去后回放的提交响应
        self._handlers: dict = {}

    def on(self, event: str, handler) -> None:
        self._handlers[event] = handler

    def load(self, *args) -> tuple[EditorSnapshot, Callable[[], None]]:
        self.events.append("load")
        if self.read_error:
            raise self.read_error
        return self.snapshot, self.release

    def release(self) -> None:
        self.events.append("release")

    def read(self, *args) -> EditorSnapshot:
        self.events.append("reread")
        return self.reread or self.snapshot

    def query_selector(self, sel: str):
        assert sel in mp_publish.PUBLISH_SELECTORS
        self.events.append("button")
        return self

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def click(self) -> None:
        assert self.events[-1] == "release"
        self.events.append("click")
        self.url = mp_publish.MP + "/cgi-bin/appmsgpublish?sub=list"

    def evaluate(self, script: str, *args) -> dict:
        if script == mp_publish._GUIDE_CLOSE_JS:
            if "click" in self.events and self.guides > 0:
                self.guides -= 1
                self.events.append("guide")
                return {"closed": True, "text": "路线指南"}
            return {"closed": False}
        assert "click" in self.events
        if script == mp_publish._DECLINE_JS:
            return {"clicked": False}
        if script == mp_publish._CLICK_CONFIRM_JS:
            if self.guides and self.confirm_after_guides:
                return {"found": True, "clicked": False, "reason": "no-confirm",
                        "text": "路线指南", "dialogs": ["路线指南"]}
            self._probes += 1
            if self._probes <= self.confirm_visible_after:
                return {"found": False}
            if self.confirm_dialogs > 0:
                i = len(self.confirm_buttons) - self.confirm_dialogs
                self.confirm_dialogs -= 1
                if self.confirm_dialogs == 0 and self.responses:
                    # 最后一道窗点下去 = 真提交，把响应回放给抓包回调
                    for resp in self.responses:
                        self.events.append("submit")
                        self._handlers["response"](resp)
                return {"found": True, "clicked": True, "text": "发表",
                        "button": self.confirm_buttons[i], "dialogs": ["发表"]}
            return {"found": False}
        if script == mp_publish._SCAN_JS:
            return {"need_scan": self.scan}
        if script.startswith("() => (document.body"):
            return ""
        pytest.fail("不应执行其它页面操作")

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def close(self) -> None:
        self.events.append("close")


@pytest.fixture()
def editor(monkeypatch, pub_db, acct):
    from core import cloud_license
    from pipeline import filters
    from publishers import mp_store

    fake = _FakeEditor()
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "license_enforce", True)
    monkeypatch.setattr(mp_store, "get", lambda i: acct if i == acct.id else None)
    monkeypatch.setattr(filters, "blocked_reason", lambda title: "")
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **kw: None)
    monkeypatch.setattr(mp_publish, "_http_precheck", lambda *a, **kw: (True, ""))
    monkeypatch.setattr(mp_publish, "open_editor_page", lambda *a: (fake, object(), fake))
    monkeypatch.setattr(mp_publish, "load_readonly_editor", fake.load)
    monkeypatch.setattr(mp_publish, "read_snapshot", fake.read)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(sync_playwright=nullcontext))

    def authorize(title: str, body: str, **kw) -> str:
        fake.events.append(("authorize", title, body, kw))
        return "offline-token"

    monkeypatch.setattr(cloud_license, "publish_authorize", authorize)
    return fake


def _expect_blocked(result: PublishResult, editor: _FakeEditor, reason: str) -> None:
    assert result.verdict == "blocked" and reason in result.error
    assert not result.clicked and not result.retryable
    assert editor.events == ["load", "close"]


def test_live_single_passes_only_its_exact_source(acct, editor):
    _source_task(1, "1:100,2:200", SHARE_A)
    result = mp_publish.publish(acct, "100", task_id=1, screenshots=False,
                                on_before_click=lambda _sources: editor.events.append("mark"))
    item = editor.snapshot.items[0]
    assert result.ok and result.clicked and result.verdict == "sent"
    assert editor.events == ["load", "button", ("authorize", item.title, item.content, {
        "account_id": 1, "article_id": 51, "action": "publish",
    }), "reread", "mark", "release", "click", "close"]


@pytest.mark.parametrize("pushed", ["1", "2:100", "1:999", "1:999,1:100"])
def test_live_draft_rejects_wrong_or_ambiguous_account_binding(acct, editor, pushed: str):
    _source_task(1, pushed, SHARE_A)
    result = mp_publish.publish(acct, "100", task_id=1)
    _expect_blocked(result, editor, "第 1 篇：来源任务未绑定")


@pytest.mark.parametrize("other_claim", ["1:100", "01: 100 ,1:999"])
def test_live_draft_blocks_both_tasks_with_conflicting_claims(acct, editor, other_claim: str):
    _source_task(1, "1:100", SHARE_A)
    _source_task(2, other_claim, SHARE_B)
    for tid, share in [(1, SHARE_A), (2, SHARE_B)]:
        editor.events.clear()
        editor.snapshot = _snapshot(_item("首篇", share))
        _expect_blocked(mp_publish.publish(acct, "100", task_id=tid), editor, "草稿归属不唯一")


def test_live_draft_id_is_scoped_to_account_and_matches_full_id(acct, editor):
    _source_task(1, "1:100", SHARE_A)
    _source_task(2, "2:100,1:1000", SHARE_B)
    result = mp_publish.publish(acct, "100", task_id=1, screenshots=False)
    assert result.ok and result.clicked


def test_linked_draft_without_source_is_blocked(acct, editor):
    _expect_blocked(mp_publish.publish(acct, "100"), editor, "第 1 篇：正文：跳转地址")


def test_mass_checks_links_before_any_publish_action(acct, editor, monkeypatch):
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    _source_task(1, "1:100", SHARE_B)
    result = mp_publish.publish(acct, "100", "mass", task_id=1, confirm_mass=True)
    _expect_blocked(result, editor, "第 1 篇：正文：跳转地址")


def test_dry_run_only_reads_and_audits_draft(acct, editor, monkeypatch):
    monkeypatch.setattr(mp_publish, "_http_precheck", lambda *a: pytest.fail("预演不能发起发表预检"))
    editor.snapshot = _snapshot(_item("无外链"))
    result = mp_publish.publish(acct, "100", dry_run=True)
    assert result.verdict == "dry_run" and not result.clicked
    assert editor.events == ["load", "close"]


def test_live_read_failure_is_blocked(acct, editor):
    editor.read_error = SnapshotError("无法确认完整篇数")
    result = mp_publish.publish(acct, "100")
    _expect_blocked(result, editor, "无法确认完整篇数")
    assert result.step == "编辑器快照"


def test_click_confirmation_closes_guide_that_appears_after_click(acct, editor):
    """2026-12-01 实测：点「发表」后「路线指南」引导盖住确认窗。

    以前 `_close_guides()` 只在点击前关一次，引导是点完才渲染的，确认循环
    每轮都只看到引导（no-confirm），180s 后落 unknown —— 7 个号的群发全卡死。
    每轮先关引导、再找确认窗后才应正常点掉确认。
    """
    _source_task(1, "1:100", SHARE_A)
    editor.guides = 1
    editor.confirm_after_guides = True
    result = mp_publish.publish(acct, "100", task_id=1, screenshots=False)
    assert result.ok and result.clicked and result.verdict == "sent"
    assert "guide" in editor.events


def test_click_confirmation_does_not_close_publish_dialog_as_guide(acct, editor):
    """确认窗本身含「发表」二字，绝不能被引导关闭逻辑误关。"""
    src = mp_publish._GUIDE_CLOSE_JS
    assert "群发|发表通知" in src      # 黑名单仍在脚本里
    assert "console" not in src


def test_mass_confirms_chain_and_waits_for_slow_dialog(acct, editor, monkeypatch):
    """2026-12-01 号10 实测链路：确认窗数秒后才渲染 →「继续发表」→ 真提交 sent。

    旧实现：确认循环总共只等 ~3.5s（3 轮 ×1.5s），且认为点完「发表」就结束；
    实测第二道「继续发表」窗点下去才 POST masssend?is_release_publish_page=1。
    """
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    _source_task(1, "1:100", SHARE_A)
    editor.confirm_dialogs = 2
    editor.confirm_buttons = ("发表", "继续发表")
    editor.confirm_visible_after = 5       # 模拟数轮探测都看不到窗
    editor.responses = [SimpleNamespace(
        status=200,
        url=mp_publish.MP + "/cgi-bin/masssend?t=ajax-response&is_release_publish_page=1",
        text=lambda: '{"base_resp":{"ret":0},"msgid":1}')]
    result = mp_publish.publish(acct, "100", "mass", task_id=1,
                                confirm_mass=True, screenshots=False,
                                timeout=20)
    assert result.ok and result.verdict == "sent", (result.verdict, result.error)
    assert "submit" in editor.events


def test_mass_without_submit_response_stays_unknown(acct, editor, monkeypatch):
    """确认链走完却拿不到提交响应 —— 仍落 unknown, 绝不臆造 sent。"""
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    _source_task(1, "1:100", SHARE_A)
    editor.confirm_dialogs = 2
    editor.confirm_buttons = ("发表", "继续发表")
    editor.confirm_visible_after = 5
    result = mp_publish.publish(acct, "100", "mass", task_id=1,
                                confirm_mass=True, screenshots=False, timeout=15)
    assert result.verdict == "unknown" and not result.retryable
    assert result.clicked


def test_live_merge_authorizes_each_actual_piece_after_audit(acct, editor):
    editor.snapshot = _snapshot(_item("首篇", SHARE_A), _item("次篇", SHARE_B))
    sid = _bound_schedule(editor.snapshot)
    result = mp_publish.publish(acct, "100", task_id=1, schedule_id=sid, screenshots=False)
    assert result.ok and result.clicked
    assert editor.events[2:4] == [("authorize", item.title, item.content, {
        "account_id": 1, "article_id": 51 + i, "action": "publish",
    }) for i, item in enumerate(editor.snapshot.items)]


@pytest.mark.parametrize(("kind", "reason"), [
    ("borrow", "第 2 篇：正文：跳转地址：不在本篇我方链接白名单"),
    ("redline", "第 2 篇：标题触发内容红线"),
    ("legacy", "合并批次缺少已验证的逐篇绑定"),
    ("unbound", "找不到该合并稿的可信逐篇来源"),
    ("count", "合并稿的篇数、顺序或来源不一致"),
    ("order", "合并稿已改动或顺序有变"),
    ("changed", "合并稿已改动或顺序有变"),
    ("schedule", "定时任务的账号或草稿关联不符"),
])
def test_merge_cannot_use_unverified_pieces(acct, editor, monkeypatch, kind: str, reason: str):
    from pipeline import filters

    a, b = _item("首篇"), _item("次篇")
    editor.snapshot = _snapshot(a, b)
    sid = 0 if kind == "unbound" else _bound_schedule(editor.snapshot, legacy=kind == "legacy")
    if kind == "borrow":
        editor.snapshot = _snapshot(a, _item("次篇", SHARE_A))
    elif kind == "redline":
        monkeypatch.setattr(filters, "blocked_reason", lambda title: "禁用" if title == "次篇" else "")
    elif kind == "count":
        editor.snapshot = _snapshot(a)
    elif kind == "order":
        editor.snapshot = _snapshot(b, a)
    elif kind == "changed":
        editor.snapshot = _snapshot(a, replace(b, digest="改了摘要"))
    elif kind == "schedule":
        with db.session() as c:
            c.execute("UPDATE publish_schedules SET account_id=2 WHERE id=?", (sid,))
    _expect_blocked(mp_publish.publish(acct, "100", task_id=1, schedule_id=sid), editor, reason)


def test_changed_after_authorization_never_marks_or_clicks(acct, editor):
    _source_task(1, "1:100", SHARE_A)
    editor.reread = _snapshot(_item("首篇", SHARE_B))
    result = mp_publish.publish(acct, "100", task_id=1,
                                on_before_click=lambda _sources: pytest.fail("不能标为已点击"))
    assert result.verdict == "blocked" and result.step == "编辑器复核"
    assert not result.clicked and not result.retryable
    assert editor.events[-2:] == ["reread", "close"]
    assert "release" not in editor.events


@pytest.mark.parametrize("change", ["duplicate", "article", "white_list"])
def test_source_changed_during_authorization_never_marks_or_clicks(acct, editor, monkeypatch, change):
    from core import cloud_license

    _source_task(1, "1:100", SHARE_A)

    def authorize(*args, **kwargs) -> str:
        if change == "duplicate":
            _source_task(2, "1:100", SHARE_B)
        else:
            with db.session() as c:
                if change == "article":
                    c.execute("UPDATE rewrite_tasks SET article_id=99 WHERE id=1")
                else:
                    # 链接仍符合新白名单，但授权时核对的是不同来源快照。
                    c.execute("UPDATE rewrite_tasks SET my_links=? WHERE id=1", (f"{SHARE_A}\n{SHARE_B}",))
        return "offline-token"

    monkeypatch.setattr(cloud_license, "publish_authorize", authorize)
    res = mp_publish.publish(acct, "100", task_id=1,
                             on_before_click=lambda _sources: pytest.fail("来源变更后不能标记提交"))
    assert res.verdict == "blocked" and res.step == "逐篇链接校验" and not res.clicked
    assert SHARE_A not in res.error and SHARE_B not in res.error
    assert editor.events == ["load", "button", "reread", "close"]


def test_source_change_between_audit_and_marker_never_clicks(editor, monkeypatch):
    from server import publish_scheduler

    _source_task(1, "1:100", SHARE_A)
    sid = db.create_schedule(account_id=1, appmsgid="100", task_id=1, due_at=time.time() - 1)
    monkeypatch.setattr(publish_scheduler, "_notify", lambda *a, **k: None)
    real_mark = db.record_schedule_click

    def rebind_before_marker(claim, *, sources=()):
        # 最终逐篇核对已返回；另一条连接在写标记前改掉本篇白名单。
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET my_links=? WHERE id=1", (SHARE_B,))
        return real_mark(claim, sources=sources)

    monkeypatch.setattr(db, "record_schedule_click", rebind_before_marker)
    (res,) = publish_scheduler.scheduler.run_once()["results"]
    row = db.get_schedule(sid)
    assert res["verdict"] == "blocked" and "无法记录提交标记" in res["error"]
    assert row["status"] == "failed" and row["clicked_at"] == 0 and row["next_try_at"] == 0
    assert "release" not in editor.events and "click" not in editor.events


def test_stale_claim_cannot_click_or_overwrite_recovery(editor, monkeypatch):
    from core import cloud_license
    from server import publish_scheduler

    _source_task(1, "1:100", SHARE_A)
    sid = db.create_schedule(account_id=1, appmsgid="100", task_id=1, due_at=time.time() - 1)
    monkeypatch.setattr(publish_scheduler, "_notify", lambda *a, **k: None)

    def recover_after_authorization(*args, **kwargs) -> str:
        row = db.get_schedule(sid)
        assert row["status"] == "running" and row["clicked_at"] == 0
        # 只移动 DB 层时钟；没有 sleep 或实际浏览器。
        monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: row["lease_until"] + 1))
        assert db.recover_stale() == 1
        return "offline-token"

    monkeypatch.setattr(cloud_license, "publish_authorize", recover_after_authorization)
    (res,) = publish_scheduler.scheduler.run_once()["results"]
    row = db.get_schedule(sid)
    assert res["verdict"] == "unknown" and row["status"] == "unknown"
    assert row["clicked_at"] == 0 and row["result"] == "stale-recovered"
    assert editor.events == ["load", "button", "reread", "close"]
    assert db.claim_due() == [] and db.claim_schedule_now(sid) is None


def test_failed_click_marker_leaves_editor_readonly(acct, editor):
    _source_task(1, "1:100", SHARE_A)

    def mark(_sources) -> None:
        raise OSError("private")

    result = mp_publish.publish(acct, "100", task_id=1, on_before_click=mark)
    assert result.verdict == "blocked" and "无法记录提交标记" in result.error
    assert "private" not in result.error and not result.clicked
    assert "release" not in editor.events and "click" not in editor.events


def test_failed_readonly_release_after_marker_does_not_click_or_retry(acct, editor, monkeypatch):
    _source_task(1, "1:100", SHARE_A)

    def fail_release() -> None:
        raise RuntimeError("private")

    monkeypatch.setattr(editor, "release", fail_release)
    result = mp_publish.publish(acct, "100", task_id=1,
                                on_before_click=lambda _sources: editor.events.append("mark"))
    assert result.verdict == "blocked" and "未点击提交" in result.error
    assert not result.clicked and not result.retryable
    assert editor.events[-2:] == ["mark", "close"]


def test_scan_is_still_a_postclick_block(acct, editor):
    _source_task(1, "1:100", SHARE_A)
    editor.scan = True
    result = mp_publish.publish(acct, "100", task_id=1, screenshots=False)
    assert result.verdict == "blocked" and result.step == "扫码验证"
    assert result.clicked and not result.retryable


@pytest.mark.parametrize("entrypoint", ["scheduler", "http", "cli"])
def test_all_schedule_entrypoints_block_without_marking_or_retrying(editor, monkeypatch, entrypoint):
    from server import publish_scheduler

    editor.snapshot = _snapshot(_item("首篇", SHARE_A), _item("次篇", SHARE_B))
    sid = _bound_schedule(editor.snapshot)
    editor.snapshot = _snapshot(editor.snapshot.items[0], _item("次篇", SHARE_A))
    alerts: list[str] = []
    monkeypatch.setattr(publish_scheduler, "_notify", lambda title, detail, **kw: alerts.append(detail))
    expected = "第 2 篇：正文：跳转地址：不在本篇我方链接白名单"
    if entrypoint == "scheduler":
        r = publish_scheduler.scheduler.run_once()["results"][0]
        assert r["verdict"] == "blocked" and r["error"] == expected
    elif entrypoint == "http":
        from fastapi.testclient import TestClient

        from core import cloud_license
        from server.main import create_app

        monkeypatch.setattr(settings, "api_token", "offline-test")
        monkeypatch.setattr(cloud_license, "status", lambda **kw: SimpleNamespace(valid=True))
        response = TestClient(create_app()).post(
            f"/api/publish/schedules/{sid}/now", headers={"Authorization": "Bearer offline-test"})
        assert response.status_code == 200
        assert response.json()["verdict"] == "blocked" and response.json()["error"] == expected
    else:
        from main import cmd_publish

        args = SimpleNamespace(merge_status=False, merge=False, list=False, status=False, run=False, now=sid)
        assert cmd_publish(args) == 1
    row = db.get_schedule(sid)
    assert row["status"] == "failed" and row["clicked_at"] == 0 and row["next_try_at"] == 0
    assert expected in row["last_error"] and expected in alerts[0]
    assert SHARE_A not in row["last_error"] and db.claim_due() == []
    assert editor.events == ["load", "close"]
