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
        is_deleted INTEGER, ip_proxy TEXT, fingerprint_profile TEXT)""")
    c.executemany(
        "INSERT INTO accounts(id,name,wxid,cookie,token,fingerprint,switch_on,status,"
        "login_time,last_renew_time,is_deleted) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    c.commit()
    c.close()


def test_parse_proxy_and_profile():
    proxy = haoxu.parse_proxy(
        '{"label":"上海·电信","host":"tx01.example.com","port":47890,'
        '"type":"SOCKS5","username":"u","password":"p@ss","exitIp":"1.2.3.4"}')
    assert proxy["url"] == "socks5h://u:p%40ss@tx01.example.com:47890"
    assert proxy["label"] == "上海·电信"
    assert proxy["exit_ip"] == "1.2.3.4"

    ua, viewport = haoxu.parse_profile(
        '{"resolved":{"userAgent":"UA-TEST","screen":{"width":1400,"height":1050}}}')
    assert ua == "UA-TEST"
    assert viewport == {"width": 1400, "height": 1050}

    assert haoxu.parse_proxy("") == {}
    assert haoxu.parse_profile("not-json") == ("", None)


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


def test_list_reads_proxy_and_profile(tmp_path, monkeypatch):
    p = tmp_path / "haoxu.db"
    _make_db(p, [])
    c = sqlite3.connect(p)
    proxy_json = (
        '{"label":"广州·电信","host":"h","port":1080,"type":"SOCKS5",'
        '"username":"u","password":"p","exitIp":"9.9.9.9"}')
    profile_json = (
        '{"resolved":{"userAgent":"UA-H","screen":{"width":1400,"height":1050}}}')
    c.execute(
        ("INSERT INTO accounts(id,name,wxid,cookie,token,fingerprint,switch_on,status,"
         "login_time,last_renew_time,is_deleted,ip_proxy,fingerprint_profile) "
         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"),
        ("id-3", "号H", "gh_h", "bizuin=123; slave_sid=s; token=t", "tok", "fpH",
         1, 1, 0, 0, 0, proxy_json, profile_json))
    c.commit()
    c.close()
    monkeypatch.setenv("HAOXU_DB", str(p))
    x = haoxu.list_accounts()[0]
    assert x.proxy_url == "socks5h://u:p@h:1080"
    assert x.proxy_label == "广州·电信"
    assert x.exit_ip == "9.9.9.9"
    assert x.ua == "UA-H"
    assert x.viewport == {"width": 1400, "height": 1050}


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


def test_list_excludes_deleted_and_disabled(tmp_path, monkeypatch):
    """号续里删掉的号永不再返回；include_disabled 只放行停用号。"""
    p = tmp_path / "haoxu.db"
    _make_db(p, [
        ("a", "在用", "gh_a", "bizuin=1; slave_sid=a", "", "", 1, 1, 0, 0, 0),
        ("b", "停用", "gh_b", "bizuin=2; slave_sid=b", "", "", 1, 0, 0, 0, 0),
        ("c", "已删", "gh_c", "bizuin=3; slave_sid=c", "", "", 1, 1, 0, 0, 1),
    ])
    monkeypatch.setenv("HAOXU_DB", str(p))
    assert [x.name for x in haoxu.list_accounts()] == ["在用"]
    assert [x.name for x in haoxu.list_accounts(include_disabled=True)] == ["在用", "停用"]


def test_sync_targets_skip_self_owned():
    """手动 --sync 不能覆盖已由本项目接管续期的号(2026-11-10 实际事故)。"""
    hx = MPAccount(name="号H", bizuin="1", renew_owner="haoxu")
    us = MPAccount(name="号S", bizuin="2", renew_owner="self")
    legacy = MPAccount(name="号L", bizuin="3")
    assert haoxu.owned_by_us(hx) is False
    assert haoxu.owned_by_us(us) is True
    assert haoxu.owned_by_us(legacy) is True
    assert [a.bizuin for a in haoxu.sync_targets([hx, us, legacy])] == ["1"]

