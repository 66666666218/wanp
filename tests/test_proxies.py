"""代理池：分组、失败排除、稳定分配。"""
from __future__ import annotations

from config.settings import settings
from core import db


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))


def test_pick_proxy_stable_and_grouped(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    a = db.add_proxy("A1", "socks5://a1:1", group_name="A")
    b = db.add_proxy("B1", "socks5://b1:1", group_name="B")
    # 同 seed 稳定
    assert db.pick_proxy("seed-1", "A") == db.pick_proxy("seed-1", "A")
    assert db.pick_proxy("seed-1", "A") == "socks5://a1:1"
    assert db.pick_proxy("seed-1", "B") == "socks5://b1:1"
    # 不跨组
    assert db.pick_proxy("seed-1", "C") == ""


def test_failed_proxy_never_picked(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    a = db.add_proxy("A1", "socks5://a1:1", group_name="A")
    db.add_proxy("A2", "socks5://a2:1", group_name="A")
    db.update_proxy_check(a, "failed", 0, "")
    picked = db.pick_proxy("seed-x", "A")
    assert picked == "socks5://a2:1"
    # 全部失败 → 空（宁可用本机 IP，也不打坏代理）
    for r in db.list_proxies(group_name="A"):
        db.update_proxy_check(int(r["id"]), "failed", 0, "")
    assert db.pick_proxy("seed-x", "A") == ""


def test_proxy_list_group_filter(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    db.add_proxy("A1", "socks5://a1:1", group_name="A")
    db.add_proxy("B1", "socks5://b1:1", group_name="B")
    rows = db.list_proxies(enabled_only=True, group_name="B")
    assert len(rows) == 1 and rows[0]["url"] == "socks5://b1:1"
