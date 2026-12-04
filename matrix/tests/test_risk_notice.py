# -*- coding: utf-8 -*-
"""养号/发帖风险提醒接口测试。

★ 核心约束:判词必须与告警/供给/风控同源 —— 接口只做汇总,不另立尺度。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.api import views
from app.platform import create_app


def test_risk_notice_shape_and_same_source(monkeypatch):
    """结构完整;日限文本来自 publisher 常量,动态风险来自 active_alerts。"""
    fake_alerts = [
        type("A", (), {"kind": "supply_low", "level": "warning", "count": 1,
                       "message": "考研资料只剩 6 条"})(),
        type("A", (), {"kind": "account_unhuman", "level": "critical", "count": 2,
                       "message": "知乎读侧受限,写侧正常"})(),
        type("A", (), {"kind": "supply_low", "level": "warning", "count": 1,
                       "message": "贴吧素材偏紧"})(),
    ]
    monkeypatch.setattr(views, "session", lambda: None)
    monkeypatch.setattr("app.services.alerting.active_alerts", lambda db: fake_alerts)
    monkeypatch.setattr("app.services.supply.status",
                        lambda db: {"overall": "tight", "overall_cn": "偏紧",
                                    "note": "补料线同源"})

    client = TestClient(create_app())
    r = client.get("/api/risk-notice")
    assert r.status_code == 200
    d = r.json()

    # 总等级取最严重的那条(critical 压 warning)
    assert d["level"] == "critical"
    assert d["active_count"] == 3
    # 同类合并:两条 supply_low 合成一组,count=2
    by_kind = {x["kind"]: x for x in d["live"]}
    assert by_kind["supply_low"]["count"] == 2
    assert by_kind["account_unhuman"]["level"] == "critical"
    assert by_kind["supply_low"]["message"] == "考研资料只剩 6 条"
    assert d["supply_note"].startswith("供给水位")

    # 静态红线:养号/发帖两组都在,且日限口径来自 publisher 的 1/1
    post_txt = " ".join(x["detail"] for x in d["redlines"]["post"])
    assert "贴吧 1" in post_txt and "知乎 1" in post_txt and "微博 5" in post_txt
    assert "冻结" in post_txt
    assert len(d["redlines"]["warm"]) >= 2


def test_risk_notice_no_alerts_is_ok(monkeypatch):
    """没有告警时等级应为 ok,live 为空 —— 不许造一条假风险。"""
    monkeypatch.setattr(views, "session", lambda: None)
    monkeypatch.setattr("app.services.alerting.active_alerts", lambda db: [])
    monkeypatch.setattr("app.services.supply.status",
                        lambda db: {"overall": "ok", "overall_cn": "充足", "note": ""})
    d = TestClient(create_app()).get("/api/risk-notice").json()
    assert d["level"] == "ok"
    assert d["live"] == []
    assert d["active_count"] == 0
    assert not d["supply_note"]
