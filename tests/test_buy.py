# -*- coding: utf-8 -*-
"""购买/续费接口测试（2026-11-20）。

只测**决策**，不测真网络：`_call` 一律 monkeypatch 掉。要覆盖的是三类
容易出错的语义：

1. 授权服务器连不上时，面板要能显示价格（fallback）但**不能**显示成
   "可以下单" —— 否则用户点了没反应，以为软件坏了；
2. 订单号/套餐代码来自前端，会被拼进 URL 路径，必须挡掉非法形状；
3. 已支付但自动激活失败 —— 钱已经付了，这个状态必须如实回给前端，
   不许当成查询失败吞掉。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api import buy
from app.infra import license as lic


@pytest.fixture()
def no_net(monkeypatch):
    """默认断网：任何 _call 都抛 503，用来验证兜底路径。"""

    def _boom(*a, **k):
        raise HTTPException(503, "连不上授权服务器")
    monkeypatch.setattr(buy, "_call", _boom)


def test_plans_remote_ok(monkeypatch):
    monkeypatch.setattr(buy, "_call", lambda *a, **k: (200, {
        "product": "matrix", "pay_ready": True,
        "plans": [{"plan": "monthly", "name": "月卡",
                   "money": "9.90", "days": 30, "tokens": 1000000}],
    }))
    r = buy.buy_plans()
    assert r["source"] == "remote"
    assert r["pay_ready"] is True
    assert r["plans"][0]["money"] == "9.90"


def test_plans_fallback_when_offline(no_net):
    """连不上也要有价格可看，但 pay_ready 必须是 False。"""
    r = buy.buy_plans()
    assert r["source"] == "fallback"
    assert r["pay_ready"] is False
    assert [p["plan"] for p in r["plans"]] == ["monthly", "quarterly", "yearly"]


def test_plans_fallback_when_empty(monkeypatch):
    """服务器活着但套餐表空了 —— 同样回落，而不是给个空面板。"""
    monkeypatch.setattr(buy, "_call", lambda *a, **k: (200, {"plans": []}))
    assert buy.buy_plans()["source"] == "fallback"


@pytest.mark.parametrize("bad", ["../etc", "a", "", "有中文", "mon th",
                                 "monthly;drop", "12"])
def test_order_rejects_bad_plan(bad):
    with pytest.raises(HTTPException) as ei:
        buy.buy_order(buy.BuyIn(plan=bad))
    assert ei.value.status_code == 400


def test_order_normalizes_uppercase(monkeypatch):
    """`MONTHLY` 要能被接受并归一成小写 —— 手输/旧前端别因大小写下单失败。"""
    seen = {}
    monkeypatch.setattr(buy, "_call", lambda path, payload=None, timeout=15:
                        (seen.update(payload), (200, {
                            "order_no": "GZ1", "pay_url": "https://x/c",
                            "money": "9.90", "name": "月卡"}))[1])
    buy.buy_order(buy.BuyIn(plan="MONTHLY"))
    assert seen["plan"] == "monthly"


def test_order_sends_machine_code_and_product(monkeypatch):
    """下单必须带本机机器码 + product=matrix，否则会按 gzhzdfw 的价下单。"""
    seen = {}

    def _fake(path, payload=None, timeout=15):
        seen["path"] = path
        seen["payload"] = payload
        return 200, {"order_no": "GZ1", "pay_url": "https://x/cashier",
                     "money": "9.90", "name": "月卡"}
    monkeypatch.setattr(buy, "_call", _fake)
    monkeypatch.setattr(lic, "machine_code", lambda: "MACHINE123")

    r = buy.buy_order(buy.BuyIn(plan="monthly"))
    assert seen["path"] == "/pay/order"
    assert seen["payload"]["machine_code"] == "MACHINE123"
    assert seen["payload"]["product"]
    assert r["order_no"] == "GZ1"


def test_order_rejects_non_http_pay_url(monkeypatch):
    monkeypatch.setattr(buy, "_call", lambda *a, **k: (200, {
        "order_no": "GZ1", "pay_url": "javascript:alert(1)"}))
    with pytest.raises(HTTPException) as ei:
        buy.buy_order(buy.BuyIn(plan="monthly"))
    assert ei.value.status_code == 502


@pytest.mark.parametrize("bad", ["abc", "../../etc/passwd", "", "G" * 40,
                                 "GZ 123", "GZ-123"])
def test_status_rejects_bad_order_no(bad):
    with pytest.raises(HTTPException) as ei:
        buy.buy_status(bad)
    assert ei.value.status_code == 400


def test_status_pending_does_not_activate(monkeypatch):
    monkeypatch.setattr(buy, "_call", lambda *a, **k: (200, {
        "order_no": "GZ1", "status": "pending", "money": "9.90"}))
    r = buy.buy_status("GZ261120000000000001")
    assert r["status"] == "pending"
    assert r["activated"] is False


def test_status_paid_already_active(monkeypatch):
    """本机就是这张卡时不许再调 /activate —— 否则每刷新一次刷一条激活记录。"""
    monkeypatch.setattr(buy, "_call", lambda *a, **k: (200, {
        "order_no": "GZ1", "status": "paid", "card_key": "CARDAAA"}))
    monkeypatch.setattr(lic, "cached_card", lambda: "CARDAAA")

    def _must_not_call(_):
        raise AssertionError("重复激活不该发生")
    monkeypatch.setattr(lic, "activate", _must_not_call)

    r = buy.buy_status("GZ261120000000000001")
    assert r["activated"] is True


def test_status_paid_activates(monkeypatch):
    monkeypatch.setattr(buy, "_call", lambda *a, **k: (200, {
        "order_no": "GZ1", "status": "paid", "card_key": "CARDBBB"}))
    monkeypatch.setattr(lic, "cached_card", lambda: "")
    monkeypatch.setattr(lic, "activate",
                        lambda k: {"expires_at": "2027-01-01 00:00:00"})
    r = buy.buy_status("GZ261120000000000001")
    assert r["activated"] is True
    assert r["expires_at"] == "2027-01-01 00:00:00"


def test_status_paid_but_activate_failed(monkeypatch):
    """已付费、激活失败：如实回报，并带上卡密让人能手工激活。"""
    monkeypatch.setattr(buy, "_call", lambda *a, **k: (200, {
        "order_no": "GZ1", "status": "paid", "card_key": "CARDCCC"}))
    monkeypatch.setattr(lic, "cached_card", lambda: "")
    monkeypatch.setattr(lic, "activate",
                        lambda k: (_ for _ in ()).throw(ValueError("机器码不匹配")))
    r = buy.buy_status("GZ261120000000000001")
    assert r["activated"] is False
    assert "CARDCCC" in r["note"]
    assert "机器码不匹配" in r["note"]
