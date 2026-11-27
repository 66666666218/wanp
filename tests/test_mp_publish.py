"""定时发表测试（全离线：不开浏览器、不发任何真实请求）。

覆盖四类最要紧的事：
  1. 开关关着时**根本不进浏览器**（能力默认不存在）
  2. 草稿核对/标题快照不一致必须拦下
  3. 三态判定表 + "点过就不重试"的幂等保证
  4. 老库迁移到 v2 后新表存在
"""
from __future__ import annotations

import time

import pytest

from config.settings import settings
from core import db
from publishers import mp_publish
from publishers.mp_draft import DraftResult
from publishers.mp_publish import PublishResult
from publishers.mp_session import MPAccount


@pytest.fixture()
def pub_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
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
                        lambda *a, **k: (True, "", ""))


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


def test_publish_allowed_still_needs_draft_check(monkeypatch, acct, no_browser):
    """总开关开了也不能跳过草稿核对。"""
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **k: None)
    monkeypatch.setattr(mp_publish, "_http_precheck",
                        lambda *a, **k: (True, "", ""))
    monkeypatch.setattr(mp_publish, "_run_browser",
                        lambda *a, **k: PublishResult(verdict="dry_run", step="dry_run"))
    r = mp_publish.publish(acct, "100", "publish", expected_title="标题", dry_run=True)
    assert r.verdict == "dry_run"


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
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **k: None)
    monkeypatch.setattr(mp_publish, "_http_precheck",
                        lambda *a, **k: (False, "预检未通过: ret=-8", "{}"))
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
    ok, why, _raw = mp_publish._http_precheck(acct, "100")
    assert ok is True, why
    assert "无需声明" in why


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


def test_claim_due_is_exclusive(pub_db):
    db.create_schedule(account_id=1, appmsgid="100", due_at=time.time() - 1)
    first = db.claim_due(limit=5)
    second = db.claim_due(limit=5)
    assert len(first) == 1 and second == []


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
    db.claim_due(limit=5)
    db.mark_schedule(sid, status="pending", next_try_at=time.time() + 300)
    assert db.claim_due(limit=5) == [], "退避期内不该被抢到"
    db.mark_schedule(sid, next_try_at=time.time() - 1)
    assert len(db.claim_due(limit=5)) == 1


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
