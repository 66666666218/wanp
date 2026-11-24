"""mp 会话续期（switchacct）的离线测试。

关键口径（来自号续运行日志 + 本项目实测）：
  - 服务端只按 `last_login_time` 算 4 天有效期，浏览后台不延长；
  - permit=1 时每天 switch 一次可以长期免扫码；
  - permit=0 时服务端返回 201501，且不能破坏现有会话。
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from publishers import mp_renew
from publishers.mp_session import MPAccount


class Resp:
    status_code = 200

    def __init__(self, data=None):
        self.text = json.dumps(data or {}, ensure_ascii=False)


class FakeSession:
    def __init__(self, list_data=None, switch_data=None):
        self.list_data = list_data or {}
        self.switch_data = switch_data or {}
        self.posts: list[dict] = []
        self.gets: list[dict] = []
        self.cookies: list = []

    def get(self, url, params=None, timeout=None, **kw):
        self.gets.append({"url": url, "params": params})
        return Resp(self.list_data)

    def post(self, url, params=None, data=None, timeout=None, **kw):
        self.posts.append({"url": url, "params": params, "data": data})
        return Resp(self.switch_data)


def _list_body(permit=1, last_login_ts=None, username="gh_abc", bizuin="111"):
    return {
        "base_resp": {"ret": 0, "err_msg": "ok"},
        "scan_login_ctx": {"account_switch_permit": 1 if permit else 0},
        "biz_list": {"list": [{
            "bizuin": int(bizuin), "username": username, "nickname": "测试号",
            "is_admin": 1, "last_login_time": int(last_login_ts or 0),
        }]},
    }


@pytest.fixture()
def acct():
    return MPAccount(id=1, name="号T", bizuin="111", token="tok",
                     fingerprint="fp-test",
                     cookies={"slave_sid": "s", "data_ticket": "d"})


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """默认把真正发请求的两个入口都换掉；单个用例再按需覆盖。"""
    monkeypatch.setattr(mp_renew.mp_session, "refresh_token",
                        lambda a, s=None: ("tok", False))
    monkeypatch.setattr(mp_renew.mp_session, "keepalive",
                        lambda a, **kw: (True, "有效, 写可用, 会话剩余 4.0 天", False))


# ------------------------------------------------------------------ 信息解析

def test_acct_info_reads_permit_username_and_login_age(acct, monkeypatch):
    now = time.time()
    s = FakeSession(list_data=_list_body(permit=True, last_login_ts=now - 30 * 3600))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    info = mp_renew.acct_info(acct, token="tok")
    assert info.ret == 0
    assert info.permit is True
    assert info.username == "gh_abc"
    assert info.is_admin is True
    assert 29 < info.last_login_age_h < 31


def test_acct_info_parses_all_visible_accounts(acct, monkeypatch):
    """一次登录能看到几个公众号，决定"只扫一次"最多能接管几个号。"""
    body = _list_body(permit=True, last_login_ts=time.time())
    body["biz_list"]["list"].append({
        "bizuin": 222, "username": "gh_def", "nickname": "二号",
        "is_admin": 0, "last_login_time": int(time.time()) - 3600,
    })
    s = FakeSession(list_data=body)
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    info = mp_renew.acct_info(acct, token="tok")
    assert len(info.accounts) == 2
    assert info.accounts[1]["username"] == "gh_def"
    assert info.accounts[1]["bizuin"] == "222"


def test_adopt_visible_accounts_dry_run(acct, monkeypatch):
    body = _list_body(permit=True, last_login_ts=time.time())
    body["biz_list"]["list"].append({
        "bizuin": 222, "username": "gh_def", "nickname": "二号",
        "is_admin": 0, "last_login_time": int(time.time()),
    })
    s = FakeSession(list_data=body)
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    ok, rows, err = mp_renew.adopt_visible_accounts(acct, dry_run=True)
    assert ok and not err
    assert len(rows) == 2 and all(r.ok for r in rows)
    assert s.posts == []                     # dry-run 不许 switch


def test_adopt_visible_accounts_requires_permit(acct, monkeypatch):
    s = FakeSession(list_data=_list_body(permit=False))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    ok, rows, err = mp_renew.adopt_visible_accounts(acct, dry_run=True)
    assert ok is False and not rows
    assert "permit=0" in err


def test_adopt_visible_accounts_apply_saves_each(acct, monkeypatch):
    info = mp_renew.AcctInfo(ret=0, permit=True, username="gh_abc",
                             accounts=[
                                 {"username": "gh_abc", "nickname": "一号",
                                  "bizuin": "111", "is_admin": True,
                                  "last_login_ts": time.time()},
                                 {"username": "gh_def", "nickname": "二号",
                                  "bizuin": "222", "is_admin": False,
                                  "last_login_ts": time.time()},
                             ])
    calls = {"n": 0}

    def fake_info(a, **k):
        calls["n"] += 1
        return info if calls["n"] == 1 else mp_renew.AcctInfo(ret=0, permit=True)

    saved: list = []
    monkeypatch.setattr(mp_renew, "session_from", lambda a: FakeSession())
    monkeypatch.setattr(mp_renew, "acct_info", fake_info)
    monkeypatch.setattr(mp_renew, "_post_switch", lambda *a, **k: (0, "ok"))
    monkeypatch.setattr(mp_renew.mp_store, "by_bizuin", lambda b: None)
    monkeypatch.setattr(mp_renew.mp_store, "save",
                        lambda a: saved.append(a) or len(saved))
    ok, rows, err = mp_renew.adopt_visible_accounts(acct, dry_run=False)
    assert ok and len(saved) == 2 and all(r.ok for r in rows)
    assert {x.bizuin for x in saved} == {"111", "222"}


def test_acct_info_permit_zero(acct, monkeypatch):
    s = FakeSession(list_data=_list_body(permit=False))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    assert mp_renew.acct_info(acct, token="tok").permit is False


def test_acct_info_dead_session_does_not_raise(acct, monkeypatch):
    s = FakeSession(list_data={"base_resp": {"ret": 200003,
                                             "err_msg": "invalid session"}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    info = mp_renew.acct_info(acct, token="tok")
    assert info.ret == 200003
    assert info.permit is False


# ------------------------------------------------------------------ switch

def test_switch_success_updates_cookies(acct, monkeypatch):
    s = FakeSession(switch_data={"base_resp": {"ret": 0, "err_msg": "ok"}})
    s.cookies = [SimpleNamespace(name="slave_sid", value="new"),
                 SimpleNamespace(name="data_ticket", value="new2")]
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    info = mp_renew.AcctInfo(username="gh_abc")
    ok, msg = mp_renew.switch_account(acct, info, token="tok")
    assert ok and "switch" in msg
    assert acct.cookies == {"slave_sid": "new", "data_ticket": "new2"}
    # 表单字段必须和号续一致（f/username/fingerprint/token/lang/ajax）
    form = s.posts[0]["data"]
    assert set(form) == {"f", "username", "fingerprint", "token", "lang", "ajax"}
    assert s.posts[0]["params"] == {"action": "switch"}


def test_switch_without_permit_is_handled(acct, monkeypatch):
    s = FakeSession(switch_data={"base_resp": {"ret": 201501, "err_msg": "default"}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    ok, msg = mp_renew.switch_account(acct, mp_renew.AcctInfo(username="gh_abc"),
                                      token="tok")
    assert ok is False and "201501" in msg


# ------------------------------------------------------------------ renew

def test_renew_switches_when_permit_and_due(acct, monkeypatch):
    s = FakeSession(list_data=_list_body(permit=True,
                                         last_login_ts=time.time() - 30 * 3600),
                    switch_data={"base_resp": {"ret": 0, "err_msg": "ok"}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    monkeypatch.setattr(mp_renew.mp_session, "keepalive",
                        lambda a, **kw: (True, "有效, 写可用, 服务端下发了新 cookie(已收下), "
                                         "会话剩余 4.0 天", True))
    res = mp_renew.renew(acct, check_hours=20)
    assert res.ok and res.permit and res.switched and res.write_ok
    assert len(s.posts) == 1
    assert res.changed is True


def test_renew_skips_switch_before_due(acct, monkeypatch):
    s = FakeSession(list_data=_list_body(permit=True,
                                         last_login_ts=time.time() - 2 * 3600),
                    switch_data={"base_resp": {"ret": 0}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    res = mp_renew.renew(acct, check_hours=20)
    assert res.ok and res.permit and not res.switched
    assert s.posts == []


def test_renew_permit_zero_never_posts(acct, monkeypatch):
    s = FakeSession(list_data=_list_body(permit=False,
                                         last_login_ts=time.time() - 80 * 3600))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    res = mp_renew.renew(acct, check_hours=20)
    assert res.ok and not res.permit and not res.switched
    assert s.posts == []
    assert any("permit=0" in n for n in res.notes)
    assert res.last_login_age_h >= 79


def test_renew_dead_when_list_and_keepalive_fail(acct, monkeypatch):
    s = FakeSession(list_data={"base_resp": {"ret": 200003,
                                             "err_msg": "invalid session"}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    monkeypatch.setattr(mp_renew.mp_session, "keepalive",
                        lambda a, **kw: (False, "登录态已失效", False))
    res = mp_renew.renew(acct)
    assert res.ok is False


def test_renew_falls_back_to_keepalive_when_list_errors(acct, monkeypatch):
    """列表接口网络错误时不要直接判死，交给保活做最终判定。"""
    s = FakeSession(list_data={"base_resp": {"ret": -1, "err_msg": "boom"}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    res = mp_renew.renew(acct)
    assert res.ok is True
    assert res.notes and "账号列表读取失败" in res.notes[0]


def test_save_if_changed_only_when_changed(acct, monkeypatch):
    saved = []
    monkeypatch.setattr(mp_renew.mp_store, "save", lambda a: saved.append(a) or 1)
    assert mp_renew.save_if_changed(acct, mp_renew.RenewResult(ok=True, text="")) is False
    assert saved == []
    assert mp_renew.save_if_changed(
        acct, mp_renew.RenewResult(ok=True, text="", changed=True)) is True
    assert saved == [acct]


# ------------------------------------------------------------------ CLI 文案

def test_describe_permit_says_switchable(acct, monkeypatch):
    s = FakeSession(list_data=_list_body(permit=True))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    monkeypatch.setattr(mp_renew.mp_session, "fetch_root_token", lambda s: "tok")
    assert "permit=1" in mp_renew.describe_permit(acct)


def test_describe_permit_permit_zero_points_to_qr(acct, monkeypatch):
    """permit=0 不再宣称“cookie 滚动续签”，必须说明只能扫码续期。"""
    s = FakeSession(list_data=_list_body(permit=False))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    monkeypatch.setattr(mp_renew.mp_session, "fetch_root_token", lambda s: "tok")
    text = mp_renew.describe_permit(acct)
    assert "permit=0" in text
    assert "弹二维码" in text or "扫码" in text


def test_renew_dead_message_mentions_invalid_session(acct, monkeypatch):
    s = FakeSession(list_data={"base_resp": {"ret": 200003,
                                             "err_msg": "invalid session"}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    res = mp_renew.renew(acct)
    assert res.ok is False and "会话已失效" in res.text


def test_describe_permit_dead_session(acct, monkeypatch):
    s = FakeSession(list_data={"base_resp": {"ret": 200003,
                                             "err_msg": "invalid session"}})
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    monkeypatch.setattr(mp_renew.mp_session, "fetch_root_token", lambda s: "tok")
    text = mp_renew.describe_permit(acct)
    assert "会话已失效" in text and "重扫" in text


# ------------------------------------------------------------------ 续期看门狗

def test_state_roundtrip(tmp_path, monkeypatch, acct):
    p = tmp_path / "mp_renew_state.json"
    monkeypatch.setattr(mp_renew, "state_path", lambda: p)
    mp_renew.mark_renew_ok(acct, write_ok=True, msg="ok")
    assert p.exists()
    age = mp_renew.last_ok_age_h(acct)
    assert age is not None and age < 0.01
    st = mp_renew.load_state()
    assert st["1"]["write_ok"] is True


def test_state_missing_means_never_renewed(tmp_path, monkeypatch, acct):
    monkeypatch.setattr(mp_renew, "state_path", lambda: tmp_path / "nope.json")
    assert mp_renew.last_ok_age_h(acct) is None
    assert mp_renew.load_state() == {}


def test_state_corrupt_file_is_ignored(tmp_path, monkeypatch, acct):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(mp_renew, "state_path", lambda: p)
    assert mp_renew.load_state() == {}


# ------------------------------------------------------------------ 真续期判定 / 扫码

def test_login_days_left_uses_server_login_time_not_cookie_expiry(acct, monkeypatch):
    """keepalive 显示“会话剩余 4.0 天”是客户端 cookie；真实到期看 last_login_time。"""
    s = FakeSession(list_data=_list_body(permit=False,
                                         last_login_ts=time.time() - 80 * 3600))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    # 这个用例只验证“按服务端登录时间算”，把寿命固定成理论上限 4 天。
    monkeypatch.setattr(mp_renew, "learned_session_days", lambda *a, **k: 4.0)
    res = mp_renew.renew(acct)
    assert res.ok
    assert res.days_left == 4.0                 # 客户端 jar 的 Expires
    assert res.login_days_left < 1.0            # 服务端真实剩余（4 天 - 80h）
    assert res.login_days_left > 0.5
    assert res.theory_days_left == pytest.approx(res.login_days_left, abs=1e-3)


def test_learned_session_days_uses_floor_without_samples(monkeypatch):
    """没有死亡样本时按观测下限（2.25 天）算，而不是乐观的 4 天。"""
    from config.settings import settings

    monkeypatch.setattr(mp_renew, "observed_lifetimes_h", lambda *a, **k: [])
    assert mp_renew.learned_session_days() == pytest.approx(
        min(settings.mp_session_days, settings.mp_session_floor_days))


def test_learned_session_days_uses_min_observed(monkeypatch):
    """实测更短时下调；实测更长时不会放松回 4 天。"""
    monkeypatch.setattr(mp_renew, "observed_lifetimes_h",
                        lambda *a, **k: [54.0, 97.2])
    assert mp_renew.learned_session_days() == pytest.approx(2.25)
    monkeypatch.setattr(mp_renew, "observed_lifetimes_h",
                        lambda *a, **k: [40.0, 97.2])
    assert mp_renew.learned_session_days() == pytest.approx(40.0 / 24.0)


def test_renew_writes_attempt_ledger(acct, monkeypatch, tmp_path):
    """每次续期都要落一条流水，用来算成功率/寿命。"""
    from config.settings import settings
    from core import db

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setenv("GZH_RENEW_LOG", "1")
    monkeypatch.setattr(mp_renew, "learned_session_days", lambda *a, **k: 4.0)
    s = FakeSession(list_data=_list_body(permit=False,
                                         last_login_ts=time.time() - 80 * 3600))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    mp_renew.renew(acct)
    rows = db.renew_attempts(days=1)
    assert len(rows) == 1
    assert rows[0]["account_id"] == 1
    assert rows[0]["action"] == "renew"
    assert rows[0]["ok"] == 1
    assert rows[0]["last_login_ts"] > 0


def test_renew_stats_and_next_action(monkeypatch, acct):
    """流水统计能给出观测寿命与下一步建议。"""
    now = time.time()
    rows = [
        {"account_id": 1, "account_label": "号T", "action": "renew", "ok": 1,
         "permit": 0, "ret": 0, "last_login_ts": now - 3 * 86400,
         "age_h": 72.0, "days_left": 0.5, "switched": 0, "qr_attempts": 0,
         "qr_ok": 0, "created_at": now - 60},
        {"account_id": 1, "account_label": "号T", "action": "renew", "ok": 0,
         "permit": 0, "ret": 200003, "last_login_ts": now - 4 * 86400,
         "age_h": 96.0, "days_left": -1.0, "switched": 0, "qr_attempts": 0,
         "qr_ok": 0, "created_at": now},
    ]

    class R(dict):
        def __getitem__(self, k):
            return dict.__getitem__(self, k)

    from core import db

    monkeypatch.setattr(db, "renew_attempts", lambda **k: [R(x) for x in rows])
    monkeypatch.setattr(mp_renew, "observed_lifetimes_h",
                        lambda *a, **k: [96.0])
    stats = mp_renew.renew_stats(days=14)
    assert stats["total"] == 2 and stats["deaths"] == 1
    st = stats["accounts"][1]
    assert st["consecutive_fail"] == 1
    assert "失效" in mp_renew.next_action(st)


def test_backoff_rows_not_counted_as_failed_probe(monkeypatch):
    """退避行不是一次真实尝试，不能让"连续失败"和 UI 的探测状态失真。

    2026-11-24 实测：13 个号全部显示 `permit=0 / 写不可用`，实际只是
    网络失败后的退避中（`_log_attempt` 照样留痕，但没发任何请求，
    `permit/write_ok` 全是默认 False）。
    """
    now = time.time()
    rows = [
        # 真实探测失败
        {"account_id": 1, "account_label": "号T", "action": "renew", "ok": 0,
         "permit": 0, "write_ok": 0, "reason": "network", "ret": -1,
         "note": "ProxyError 127.0.0.1:22787 拒绝连接",
         "last_login_ts": 0, "age_h": None, "days_left": None,
         "switched": 0, "created_at": now - 600},
        # 之后每小时写一条退避行（没发请求）
        {"account_id": 1, "account_label": "号T", "action": "renew", "ok": 0,
         "permit": 0, "write_ok": 0, "reason": "backoff", "ret": 0,
         "note": "退避中：下次自动重试不早于 11-24 10:00",
         "last_login_ts": 0, "age_h": None, "days_left": None,
         "switched": 0, "created_at": now - 300},
        {"account_id": 1, "account_label": "号T", "action": "renew", "ok": 0,
         "permit": 0, "write_ok": 0, "reason": "backoff", "ret": 0,
         "note": "退避中", "last_login_ts": 0, "age_h": None,
         "days_left": None, "switched": 0, "created_at": now},
    ]

    from core import db

    monkeypatch.setattr(db, "renew_attempts", lambda **k: rows)
    st = mp_renew.renew_stats(days=14)["accounts"][1]
    assert st["attempts"] == 1, "退避行不该算进尝试次数"
    assert st["consecutive_fail"] == 1, "连续失败应为 1，不是 3"
    # last 仍是最新一行（含退避原因），last_probe 才是真正的探测结果
    assert st["last"]["reason"] == "backoff"
    assert st["last_probe"]["reason"] == "network"
    assert "22787" in st["last_probe"]["note"]
    # 建议必须同时说明"在退避"和"上次真实失败原因"，不能只说在退避
    act = mp_renew.next_action(st)
    assert "退避" in act and "network" in act


def test_needs_qr_renew_decisions(monkeypatch):
    from config.settings import settings

    # .env 里现在默认关掉了自动弹码；这个用例只测判定逻辑，显式打开
    monkeypatch.setattr(settings, "mp_renew_qr_enabled", True)
    assert mp_renew.needs_qr_renew(mp_renew.RenewResult(ok=False, text="dead"))
    assert mp_renew.needs_qr_renew(
        mp_renew.RenewResult(ok=True, login_days_left=0.5))
    assert not mp_renew.needs_qr_renew(
        mp_renew.RenewResult(ok=True, login_days_left=2.0))
    assert not mp_renew.needs_qr_renew(
        mp_renew.RenewResult(ok=True, switched=True, login_days_left=0.1))


def test_needs_qr_renew_can_be_disabled(monkeypatch):
    from config.settings import settings

    monkeypatch.setattr(settings, "mp_renew_qr_enabled", False)
    assert not mp_renew.needs_qr_renew(
        mp_renew.RenewResult(ok=True, login_days_left=0.1))


def test_qr_due_respects_cooldown(acct, monkeypatch):
    monkeypatch.setattr(mp_renew, "load_state", lambda: {})
    assert mp_renew.qr_due(acct)
    now = time.time()
    monkeypatch.setattr(mp_renew, "load_state",
                        lambda: {"qr_1": {"last_try": now}})
    assert not mp_renew.qr_due(acct)
    monkeypatch.setattr(mp_renew, "load_state",
                        lambda: {"qr_1": {"last_try": now - 7 * 3600}})
    assert mp_renew.qr_due(acct)


def test_qr_renew_saves_and_preserves_account(acct, monkeypatch):
    from config.settings import settings

    monkeypatch.setattr(settings, "mp_renew_qr_popup", False)
    monkeypatch.setattr(mp_renew, "mark_qr_attempt", lambda *a, **k: None)
    monkeypatch.setattr(mp_renew, "mark_renew_ok", lambda *a, **k: None)
    monkeypatch.setattr(mp_renew, "_qr_notify", lambda *a, **k: None)
    new = MPAccount(id=0, name="扫码新号", bizuin="111", token="newtok",
                    cookies={"slave_sid": "n"}, note="browser")
    monkeypatch.setattr(mp_renew.mp_session, "scan_login_browser",
                        lambda *a, **k: new)
    saved = {}

    def fake_save(a):
        saved["acct"] = a
        return 1

    monkeypatch.setattr(mp_renew.mp_store, "save", fake_save)
    monkeypatch.setattr(mp_renew, "acct_info",
                        lambda a, **k: mp_renew.AcctInfo(
                            username="gh_abc", permit=True,
                            last_login_ts=time.time()))
    res = mp_renew.qr_renew(acct, timeout=1)
    assert res.ok and res.permit and res.changed
    assert saved["acct"].id == 1
    assert saved["acct"].name == "号T"          # 保留原别名
    assert saved["acct"].token == "newtok"
    assert res.notes and any("permit=1" in n for n in res.notes)


def test_qr_renew_rejects_wrong_account(acct, monkeypatch):
    from config.settings import settings

    monkeypatch.setattr(settings, "mp_renew_qr_popup", False)
    monkeypatch.setattr(mp_renew, "mark_qr_attempt", lambda *a, **k: None)
    monkeypatch.setattr(mp_renew, "mark_renew_ok", lambda *a, **k: None)
    monkeypatch.setattr(mp_renew, "_qr_notify", lambda *a, **k: None)
    new = MPAccount(name="别的号", bizuin="999", token="t")
    monkeypatch.setattr(mp_renew.mp_session, "scan_login_browser",
                        lambda *a, **k: new)
    called = {"save": 0}
    monkeypatch.setattr(mp_renew.mp_store, "save",
                        lambda a: called.__setitem__("save", 1))
    res = mp_renew.qr_renew(acct, timeout=1)
    assert res.ok is False and "不一致" in res.text
    assert called["save"] == 0


def test_qr_renew_can_open_a_visible_browser(acct, monkeypatch):
    """多账号微信需要在浏览器窗口里点选目标号，--qr-visible 必须透传 headless=False。"""
    from config.settings import settings

    monkeypatch.setattr(settings, "mp_renew_qr_popup", False)
    monkeypatch.setattr(mp_renew, "mark_qr_attempt", lambda *a, **k: None)
    monkeypatch.setattr(mp_renew, "mark_renew_ok", lambda *a, **k: None)
    monkeypatch.setattr(mp_renew, "_qr_notify", lambda *a, **k: None)
    seen = {}
    new = MPAccount(name="号T", bizuin="111", token="t")
    monkeypatch.setattr(mp_renew.mp_session, "scan_login_browser",
                        lambda *a, **k: (seen.update(k), new)[1])
    monkeypatch.setattr(mp_renew.mp_store, "save", lambda a: 1)
    monkeypatch.setattr(mp_renew, "acct_info",
                        lambda a, **k: mp_renew.AcctInfo(permit=True,
                                                         last_login_ts=time.time()))
    res = mp_renew.qr_renew(acct, timeout=1, headless=False)
    assert res.ok
    assert seen.get("headless") is False


def test_renew_refuses_switch_without_fingerprint(acct, monkeypatch):
    """没有登录指纹时不硬 switch（号续的 no_fingerprint 口径）。"""
    acct.fingerprint = ""
    s = FakeSession(list_data=_list_body(permit=True,
                                         last_login_ts=time.time() - 30 * 3600))
    monkeypatch.setattr(mp_renew, "session_from", lambda a: s)
    res = mp_renew.renew(acct, check_hours=20)
    assert res.ok is False and res.reason == "no_fingerprint"
    assert s.posts == []


def test_failure_backoff_and_clear(tmp_path, monkeypatch, acct):
    monkeypatch.setenv("GZH_RENEW_BACKOFF", "1")
    monkeypatch.setattr(mp_renew, "state_path", lambda: tmp_path / "s.json")
    mp_renew.note_failure(acct, "network")
    due, nt = mp_renew.retry_due(acct)
    assert not due and nt > time.time()
    mp_renew.note_success(acct)
    assert mp_renew.retry_due(acct)[0] is True
    mp_renew.note_failure(acct, "dead")
    due, nt = mp_renew.retry_due(acct)
    assert not due and nt > time.time() + 20 * 3600
