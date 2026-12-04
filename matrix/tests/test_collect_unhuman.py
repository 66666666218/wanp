# -*- coding: utf-8 -*-
"""知乎采集稳定性回归（2026-11-20）。

这一组锁的是**四条规则**，不是实现细节：

1. unhuman（读侧降权）必须与"登录态失效"分开归因。以前 403 一律
   `login_expired`，于是采集报"登录态失效或被限流"、运维去换 cookie ——
   换一百次也没用，该做的是停探测 + 人工过验证。
2. 退避窗口内的号**不许拿去做采集**。被固定在 unhuman 通道的号，每采一次
   就是一次负面互动，等于替它把限制续期（探针那边 20 帖×2 请求/20 分的账，
   采集这边每 2 小时一轮同样在续）。
3. 采集成功要**顺手清账**（撤 unhuman 告警 + 退避计数归零）。不然会出现
   "人已经能正常读了、看板上红色还挂着"的假告警。
4. 采集必须走 `request_via`（curl_cffi 指纹），不许 vendor 裸 `requests`
   —— UA 写得再像 Chrome，JA3 也不像，403 有一部分就是这么来的。
"""
from __future__ import annotations

import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, AccountEvent, Base  # noqa: E402
from app.services import scheduler as sched  # noqa: E402
from app.services.account_hub import AccountHub  # noqa: E402
from vendor.zhihu_search import ZhihuSearchError, search  # noqa: E402


class _Resp:
    def __init__(self, status: int, payload=None, text: str = ""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


# ---------------------------------------------------------- 归因（vendor 层）
def test_403_unhuman_is_not_login_expired() -> None:
    """★ 核心：unhuman 要单独归因，否则处置方向全错。"""
    r = _Resp(403, {"error": {"redirect": "https://www.zhihu.com/account/unhuman"}})
    with pytest.raises(ZhihuSearchError) as ei:
        search(["kw"], cookie="z_c0=x", fetch=lambda *a, **k: r)
    assert ei.value.kind == "unhuman"


def test_403_unhuman_by_app_code() -> None:
    r = _Resp(403, {"error": {"code": 40352}})
    with pytest.raises(ZhihuSearchError) as ei:
        search(["kw"], cookie="z_c0=x", fetch=lambda *a, **k: r)
    assert ei.value.kind == "unhuman"


def test_plain_403_stays_login_expired() -> None:
    """普通 403（签名/限流/权限）不许被误判成 unhuman。"""
    r = _Resp(403, {"error": {"code": 10003, "message": "请求参数异常"}})
    with pytest.raises(ZhihuSearchError) as ei:
        search(["kw"], cookie="z_c0=x", fetch=lambda *a, **k: r)
    assert ei.value.kind == "login_expired"


def test_429_is_risk_not_unhuman() -> None:
    r = _Resp(429, {"error": {"code": 429}})
    with pytest.raises(ZhihuSearchError) as ei:
        search(["kw"], cookie="z_c0=x", fetch=lambda *a, **k: r)
    assert ei.value.kind == "risk"


def test_network_error_is_network() -> None:
    def boom(*a, **k):
        raise ConnectionError("reset")

    with pytest.raises(ZhihuSearchError) as ei:
        search(["kw"], cookie="z_c0=x", fetch=boom)
    assert ei.value.kind == "network"


# ---------------------------------------------------------- 请求走注入的会话
def test_fetch_injection_is_used() -> None:
    """采集必须用注入的 fetch（=request_via/curl_cffi），不许自己摸 requests。"""
    seen = []

    def fetch(method, url, **kw):
        seen.append((method, url, kw))
        return _Resp(200, {"data": []})

    search(["考研"], cookie="z_c0=x", fetch=fetch)
    assert seen, "注入的 fetch 没被调用"
    method, url, kw = seen[0]
    assert method == "GET" and url.endswith("/api/v4/search_v3")
    assert kw["params"]["q"] == "考研"
    assert kw["headers"]["Cookie"] == "z_c0=x"


def test_no_cookie_fails_fast() -> None:
    with pytest.raises(ZhihuSearchError) as ei:
        search(["kw"], cookie="")
    assert ei.value.kind == "login_expired"


# ---------------------------------------------------------- 清账语义
def _seed_acc(db: Session) -> Account:
    acc = Account(platform="zhihu", nickname="小满上岸笔记", enabled=True,
                  state="healthy")
    db.add(acc)
    db.commit()
    return acc


def test_has_open_unhuman_tracks_clear_boundary() -> None:
    db = _db()
    acc = _seed_acc(db)
    hub = AccountHub(db)
    assert hub.has_open_unhuman(acc.id) is False

    db.add(AccountEvent(account_id=acc.id, kind="unhuman",
                        until=datetime.now() + timedelta(hours=6)))
    db.commit()
    assert hub.has_open_unhuman(acc.id) is True

    hub.clear_unhuman(acc)
    assert hub.has_open_unhuman(acc.id) is False


def test_unhuman_until_expires() -> None:
    """窗口过期后 unhuman_until 返回 None —— 采集能自己恢复，不需要人点。"""
    db = _db()
    acc = _seed_acc(db)
    hub = AccountHub(db)
    db.add(AccountEvent(account_id=acc.id, kind="unhuman",
                        until=datetime.now() - timedelta(minutes=1)))
    db.commit()
    assert hub.unhuman_until(acc.id) is None


# ---------------------------------------------------------- clear 幂等 / 退避递增
def _count(db: Session, kind: str) -> int:
    from sqlalchemy import func, select

    return int(db.scalar(select(func.count()).select_from(AccountEvent).where(
        AccountEvent.kind == kind)) or 0)


def test_clear_is_idempotent_when_nothing_to_clear() -> None:
    """★ 真根因（2026-11-20）：探针每成功一次就无条件写一条 clear。

    实测 783 条账号事件里 **673 条是 `unhuman_clear`**，真正的 `unhuman`
    只有 6 次 —— 有意义的转折点被"什么都没发生"的记录埋掉了。
    """
    db = _db()
    acc = _seed_acc(db)
    hub = AccountHub(db)
    for _ in range(5):
        hub.clear_unhuman(acc)
    assert _count(db, "unhuman_clear") == 0


def test_clear_writes_exactly_once_per_incident() -> None:
    db = _db()
    acc = _seed_acc(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    hub.clear_unhuman(acc)
    hub.clear_unhuman(acc)      # 第二次没有账，不该再写
    assert _count(db, "unhuman_clear") == 1


def test_backoff_really_grows_on_repeat() -> None:
    """★ 指数退避必须真的递增。

    以前 clear 噪音每一轮都把 strikes 归零（last_clear 永远比上次 unhuman
    新），于是第 n 次永远是 6h —— #5 被"准点"打了 4 次、间隔正好 6 小时，
    根因就是这里。现在只有"真的恢复"才清账，连续 unhuman 才能 6→12→24h。
    """
    db = _db()
    acc = _seed_acc(db)
    hub = AccountHub(db)

    def _expire_latest() -> None:
        """把最新那条 unhuman 的窗口改成已过期，模拟"到点了再撞一次"。"""
        from sqlalchemy import select

        ev = db.scalars(select(AccountEvent).where(
            AccountEvent.kind == "unhuman").order_by(
            AccountEvent.id.desc()).limit(1)).first()
        ev.until = datetime.now() - timedelta(seconds=1)
        db.commit()

    def _hours_of_latest() -> float:
        from sqlalchemy import select

        ev = db.scalars(select(AccountEvent).where(
            AccountEvent.kind == "unhuman").order_by(
            AccountEvent.id.desc()).limit(1)).first()
        return (ev.until - datetime.now()).total_seconds() / 3600

    hub.mark_unhuman(acc)
    assert 5.5 <= _hours_of_latest() <= 6.5
    _expire_latest()

    hub.mark_unhuman(acc)
    assert 11.5 <= _hours_of_latest() <= 12.5
    _expire_latest()

    hub.mark_unhuman(acc)
    assert 23.5 <= _hours_of_latest() <= 24.5


# ---------------------------------------------------------- 采集调度行为
@contextmanager
def _session_of(db):
    yield db


def test_collect_skips_account_in_backoff(monkeypatch):
    """★ 退避中的号一个请求都不许发，直接换下一个候选。"""
    db = _db()
    resting = _seed_acc(db)
    resting.nickname = "退避号"
    ready = Account(platform="zhihu", nickname="正常号", enabled=True,
                    state="healthy")
    db.add_all([resting, ready])
    db.commit()

    calls = []

    class FakeHub:
        def __init__(self, _db):
            pass

        def pick(self, platform=None, n=5):
            return [resting, ready] if platform == "zhihu" else []

        def unhuman_until(self, aid):
            return datetime.now() + timedelta(hours=6) if aid == resting.id else None

        def mark_unhuman(self, acc, note=""):
            calls.append(("mark", acc.nickname))
            return datetime.now() + timedelta(hours=6)

        def has_open_unhuman(self, aid):
            return False

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        calls.append((platform, getattr(account, "nickname", None)))
        return {"rows": 1, "new_posts": 1, "new_links": 0}

    monkeypatch.setattr("app.services.account_hub.AccountHub", FakeHub)
    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)
    monkeypatch.setattr("app.services.tracks.collect_keywords",
                        lambda _db, _st: ["考研资料"])
    monkeypatch.setattr(sched, "get_session_factory",
                        lambda: (lambda: _session_of(db)))
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda acc, kind: "z_c0=fake")

    sched._run_collect()

    zhihu_calls = [c for c in calls if c[0] == "zhihu"]
    assert zhihu_calls, "知乎采集没跑"
    assert zhihu_calls[0][1] == "正常号", f"用了退避中的号: {zhihu_calls}"
    assert not any(c[1] == "退避号" for c in calls), "退避号被拿去采集了"


def test_collect_all_in_backoff_warns_without_request(monkeypatch):
    """全部在退避 → 一条请求都不发，报 warning（不是 critical）。"""
    db = _db()
    a = _seed_acc(db)

    calls = []

    class FakeHub:
        def __init__(self, _db):
            pass

        def pick(self, platform=None, n=5):
            return [a] if platform == "zhihu" else []

        def unhuman_until(self, aid):
            return datetime.now() + timedelta(hours=6)

        def mark_unhuman(self, acc, note=""):
            raise AssertionError("退避中不该再 mark 一次")

        def has_open_unhuman(self, aid):
            return False

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        calls.append(platform)
        return {"rows": 1}

    monkeypatch.setattr("app.services.account_hub.AccountHub", FakeHub)
    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)
    monkeypatch.setattr("app.services.tracks.collect_keywords",
                        lambda _db, _st: ["考研资料"])
    monkeypatch.setattr(sched, "get_session_factory",
                        lambda: (lambda: _session_of(db)))
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda acc, kind: "z_c0=fake")

    sched._run_collect()
    assert "zhihu" not in calls, "退避期间仍然发了采集请求"


def test_collect_unhuman_failure_records_backoff(monkeypatch):
    """采集真撞上 unhuman → 开退避 + 报 warning，不报 critical。"""
    db = _db()
    a = _seed_acc(db)
    marked = []
    warns = []
    fails = []

    class FakeHub:
        def __init__(self, _db):
            pass

        def pick(self, platform=None, n=5):
            return [a] if platform == "zhihu" else []

        def unhuman_until(self, aid):
            return None

        def mark_unhuman(self, acc, note=""):
            marked.append(acc.id)
            return datetime.now() + timedelta(hours=6)

        def has_open_unhuman(self, aid):
            return False

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        if platform == "zhihu":
            raise ZhihuSearchError("HTTP 403 —— unhuman", kind="unhuman")
        return {"rows": 1}

    monkeypatch.setattr("app.services.account_hub.AccountHub", FakeHub)
    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)
    monkeypatch.setattr("app.services.tracks.collect_keywords",
                        lambda _db, _st: ["考研资料"])
    monkeypatch.setattr(sched, "get_session_factory",
                        lambda: (lambda: _session_of(db)))
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda acc, kind: "z_c0=fake")
    monkeypatch.setattr(sched, "_job_warn", lambda k, m: warns.append((k, m)))
    monkeypatch.setattr(sched, "_job_fail", lambda k, m: fails.append((k, m)))
    monkeypatch.setattr(sched, "_job_ok", lambda k: None)
    monkeypatch.setattr(sched, "_check_yield", lambda *a: None)

    sched._run_collect()

    assert marked == [a.id], "unhuman 没开退避窗口"
    assert not fails, f"unhuman 不该报 critical（告警疲劳）: {fails}"
    assert any(k == "collect:zhihu" for k, _ in warns)


# ---------------------------------------------------------- /harvest 自己取凭据
def test_harvest_api_loads_credential_from_account(monkeypatch) -> None:
    """★ 只传 account_id 时服务端要自己取凭据（2026-11-20）。

    注释写着"服务端解密凭据，明文不过前端"，但代码只把 account_id 传下去、
    cookie 还是前端那个空串 —— 知乎/微博必抛 `没有登录态` → 500。
    控制台点一次采集就是一次 500，看着像"采集整个坏了"。
    """
    from app.api import pipeline as pl

    db = _db()
    acc = _seed_acc(db)
    seen = {}

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        seen["cookie"] = ck
        seen["account"] = account
        return {"rows": 0}

    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda a, kind: f"{kind}:from-db")

    pl.harvest(pl.HarvestIn(platform="zhihu", keywords=["kw"], limit=5,
                            account_id=acc.id), db)
    assert seen["cookie"] == "cookie:from-db"
    assert seen["account"].id == acc.id


def test_harvest_api_keeps_explicit_cookie(monkeypatch) -> None:
    """前端显式传了 cookie 就用它的（贴吧匿名采集走这条）。"""
    from app.api import pipeline as pl

    db = _db()
    acc = _seed_acc(db)
    seen = {}

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        seen["cookie"] = ck
        return {"rows": 0}

    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda a, kind: "should-not-be-used")

    pl.harvest(pl.HarvestIn(platform="zhihu", keywords=["kw"], cookie="z_c0=ui",
                            account_id=acc.id), db)
    assert seen["cookie"] == "z_c0=ui"


def test_network_failure_retries_once(monkeypatch) -> None:
    """网络抖动（ConnectionReset 之类）重试一次，成功就不报 critical。

    ★ 为什么只重试 network：采集一轮要打十几次请求，任何一次被中途掐断都算
      整轮失败、然后等 2 小时。而 unhuman/403 是**确定性**的，重试只是替它续期。
    """
    import time as _time

    db = _db()
    acc = _seed_acc(db)
    state = {"n": 0}
    warns, fails = [], []

    class FakeHub:
        def __init__(self, _db):
            pass

        def pick(self, platform=None, n=5):
            return [acc] if platform == "zhihu" else []

        def unhuman_until(self, aid):
            return None

        def mark_unhuman(self, acc, note=""):
            raise AssertionError("网络抖动不该记成 unhuman")

        def has_open_unhuman(self, aid):
            return False

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        if platform != "zhihu":
            return {"rows": 1}
        state["n"] += 1
        if state["n"] == 1:
            raise ZhihuSearchError("请求异常:Connection aborted", kind="network")
        return {"rows": 2}

    monkeypatch.setattr("app.services.account_hub.AccountHub", FakeHub)
    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)
    monkeypatch.setattr("app.services.tracks.collect_keywords",
                        lambda _db, _st: ["考研资料"])
    monkeypatch.setattr(sched, "get_session_factory",
                        lambda: (lambda: _session_of(db)))
    monkeypatch.setattr("app.infra.credentials.credential_of",
                        lambda a, kind: "z_c0=fake")
    monkeypatch.setattr(_time, "sleep", lambda *_: None)
    monkeypatch.setattr(sched, "_job_warn", lambda k, m: warns.append((k, m)))
    monkeypatch.setattr(sched, "_job_fail", lambda k, m: fails.append((k, m)))
    monkeypatch.setattr(sched, "_job_ok", lambda k: None)
    monkeypatch.setattr(sched, "_check_yield", lambda *a: None)

    sched._run_collect()

    assert state["n"] == 2, "网络失败没有重试"
    assert not fails, f"重试后成功还报了 critical: {fails}"
