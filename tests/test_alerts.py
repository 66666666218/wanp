"""告警中心：派生、幂等同步、确认/解决/静默。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from config.settings import settings
from core import alerts, db
from publishers.mp_session import MPAccount
from server.main import create_app


def issue(level="warn", kind="proxy", key="k1", title="t", **kw) -> dict:
    return {"dedupe_key": key, "level": level, "kind": kind, "title": title,
            "detail": "", "account_id": 0, "proxy_id": 0, **kw}


def test_collect_identity_and_proxy_issues():
    a = MPAccount(id=1, name="A", bizuin="1", enabled=True, fingerprint="", proxy="")
    res = alerts.collect_issues(accounts=[a], proxies=[], latest={})
    keys = {x["dedupe_key"] for x in res}
    assert "acct:1:no_fingerprint" in keys
    assert "acct:1:no_proxy" in keys
    assert "pool:empty" in keys


def test_collect_renew_and_expiring():
    a = MPAccount(id=1, name="A", bizuin="1", enabled=True, fingerprint="fp",
                  proxy="socks5://u:p@1.1.1.1:1")
    latest = {1: {"last": {"reason": "dead", "days_left": 0.5}}}
    res = alerts.collect_issues(accounts=[a], proxies=[], latest=latest)
    keys = {x["dedupe_key"] for x in res}
    assert "acct:1:renew:dead" in keys
    assert "acct:1:expiring" in keys


def test_collect_proxy_failed_and_expired():
    past = (date.today() - timedelta(days=1)).isoformat()
    rows = [
        {"id": 1, "label": "P1", "status": "failed", "latency_ms": 0, "expires_on": ""},
        {"id": 2, "label": "P2", "status": "healthy", "latency_ms": 10, "expires_on": past},
        {"id": 3, "label": "P3", "status": "slow", "latency_ms": 900, "expires_on": ""},
    ]
    res = alerts.collect_issues(accounts=[], proxies=rows, latest={})
    keys = {x["dedupe_key"] for x in res}
    assert keys == {"proxy:1:failed", "proxy:2:expired", "proxy:3:slow"}


@pytest.fixture()
def alert_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    return tmp_path


def test_sync_is_idempotent_and_resolves(alert_db):
    one = issue(key="acct:1:no_proxy", title="A 使用本机 IP", account_id=1)
    r1 = alerts.sync([one])
    assert r1["created"] == 1
    r2 = alerts.sync([one])
    assert r2["created"] == 0 and r2["updated"] == 1
    items = alerts.list_alerts("active")["items"]
    assert len(items) == 1

    r3 = alerts.sync([])
    assert r3["resolved"] == 1
    assert alerts.list_alerts("resolved")["count"] == 1

    # 条件再次出现 → 新建一条 open，而不是复活旧的
    r4 = alerts.sync([one])
    assert r4["created"] == 1
    assert alerts.list_alerts("active")["count"] == 1


def test_ack_survives_resync(alert_db):
    alerts.sync([issue(key="k")])
    aid = alerts.list_alerts("open")["items"][0]["id"]
    assert alerts.ack(aid, "admin")
    assert alerts.get(aid)["status"] == "acked"
    alerts.sync([issue(key="k")])
    assert alerts.get(aid)["status"] == "acked"
    assert alerts.summary()["acked"] >= 1


def test_manual_resolve_suppresses_until_condition_disappears(alert_db):
    one = issue(key="k-manual")
    alerts.sync([one])
    aid = alerts.list_alerts("open")["items"][0]["id"]
    assert alerts.resolve(aid)

    # 条件还在：不新建、不重开
    r = alerts.sync([one])
    assert r["created"] == 0 and r["suppressed"] == 1
    assert alerts.get(aid)["status"] == "resolved"

    # 条件消失一轮
    alerts.sync([])
    assert alerts.get(aid)["last_seen"] == 0

    # 再次出现 → 新开一条
    r = alerts.sync([one])
    assert r["created"] == 1
    assert alerts.list_alerts("open")["count"] == 1


def test_resolve_and_mute(alert_db):
    alerts.sync([issue(key="k")])
    aid = alerts.list_alerts("open")["items"][0]["id"]
    assert alerts.mute(aid, 12)
    assert alerts.list_alerts("active")["count"] == 0
    assert alerts.list_alerts("active", include_muted=True)["count"] == 1
    assert alerts.list_alerts("open", include_muted=True)["count"] == 1
    assert alerts.resolve(aid)
    assert alerts.get(aid)["status"] == "resolved"


def test_api_flow(alert_db):
    c = TestClient(create_app())
    # 造一个失败代理，让同步能派生出告警
    pid = db.add_proxy("坏代理", "socks5://u:p@1.1.1.1:1")
    db.update_proxy_check(pid, "failed")

    r = c.get("/api/alerts")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"]["err"] >= 1
    aid = next(x["id"] for x in body["items"] if x["level"] == "err")

    assert c.post(f"/api/alerts/{aid}/ack").status_code == 200
    assert c.post(f"/api/alerts/{aid}/mute", json={"hours": 1}).status_code == 200
    assert c.post("/api/alerts/sync").status_code == 200


def test_prune_old_resolved(alert_db):
    alerts.sync([issue(key="old")])
    aid = alerts.list_alerts("open")["items"][0]["id"]
    alerts.resolve(aid)
    with db.session() as c:
        c.execute("UPDATE alerts SET updated_at=? WHERE id=?",
                  (__import__("time").time() - 400 * 86400, aid))
    assert alerts.prune(90) == 1
    assert alerts.get(aid) is None
