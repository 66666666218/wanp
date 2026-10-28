"""号续 cookie 导入（只读本地库）测试。"""
from __future__ import annotations

import sqlite3

from publishers import haoxu
from publishers.mp_session import MPAccount


def _make_db(path, rows):
    c = sqlite3.connect(path)
    c.execute("""CREATE TABLE accounts(
        id TEXT, name TEXT, wxid TEXT, cookie TEXT, token TEXT, fingerprint TEXT,
        switch_on INTEGER, status INTEGER, login_time REAL, last_renew_time REAL,
        is_deleted INTEGER)""")
    c.executemany("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    c.commit()
    c.close()


def test_parse_cookie_and_match_by_bizuin(tmp_path, monkeypatch):
    p = tmp_path / "haoxu.db"
    _make_db(p, [
        ("id-1", "老牛LY051", "gh_abc", "bizuin=3694481997; slave_sid=x; token=t",
         "tok", "fp123", 1, 1, 0, 0, 0),
    ])
    monkeypatch.setenv("HAOXU_DB", str(p))
    items = haoxu.list_accounts()
    assert len(items) == 1
    x = items[0]
    assert x.bizuin == "3694481997"
    assert x.cookie["slave_sid"] == "x"
    assert x.fingerprint == "fp123"
    assert x.switch_on is True

    acct = MPAccount(id=1, name="号A", bizuin="3694481997")
    assert haoxu.find_for(acct, items) is x


def test_find_by_name_when_bizuin_missing(tmp_path, monkeypatch):
    p = tmp_path / "haoxu.db"
    _make_db(p, [("id-2", "有梦的男孩", "gh_x", "slave_sid=y", "", "", 1, 1, 0, 0, 0)])
    monkeypatch.setenv("HAOXU_DB", str(p))
    acct = MPAccount(id=6, name="有梦的男孩", bizuin="999")
    assert haoxu.find_for(acct).name == "有梦的男孩"


def test_missing_db_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("HAOXU_DB", str(tmp_path / "nope.db"))
    assert haoxu.available() is False
    assert haoxu.list_accounts() == []


def test_renew_owner_roundtrip(tmp_path, monkeypatch):
    """号续负责续期的号要能持久化 renew_owner，mpkeepalive 据此跳过 switch。"""
    from config.settings import settings
    from publishers import mp_store

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    a = MPAccount(name="号X", bizuin="123456", cookies={"slave_sid": "s"},
                  token="tok", fingerprint="fp", renew_owner="haoxu",
                  ua="UA-TEST", proxy="socks5://u:p@1.2.3.4:1080",
                  proxy_group="G1",
                  browser_profile='{"viewport":{"width":1280,"height":1024}}')
    aid = mp_store.save(a)
    got = mp_store.get(aid)
    assert got is not None and got.renew_owner == "haoxu"
    assert got.ua == "UA-TEST"
    assert got.proxy == "socks5://u:p@1.2.3.4:1080"
    assert got.proxy_group == "G1"
    assert "1280" in got.browser_profile
    got.renew_owner = "self"
    mp_store.save(got)
    assert mp_store.get(aid).renew_owner == "self"
