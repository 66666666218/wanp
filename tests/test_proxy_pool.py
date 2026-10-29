"""代理批量导入与到期排除。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from config.settings import settings
from core import db, proxy_pool


@pytest.fixture()
def proxy_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    return tmp_path


def test_parse_plain_and_csv():
    items, errors = proxy_pool.parse(
        "socks5://u:p@1.2.3.4:1080\n"
        "上海,socks5://u:p@5.6.7.8:1080,项目A,2026-12-31\n"
        "# 注释\n"
        "bad-line\n"
    )
    assert len(items) == 2
    assert items[0]["url"].startswith("socks5://")
    assert items[1]["label"] == "上海"
    assert items[1]["group"] == "项目A"
    assert items[1]["expires_on"] == "2026-12-31"
    assert len(errors) == 1


def test_parse_url_first():
    items, errors = proxy_pool.parse("http://1.2.3.4:8080,北京,项目B")
    assert not errors
    assert items[0]["url"] == "http://1.2.3.4:8080"
    assert items[0]["label"] == "北京"
    assert items[0]["group"] == "项目B"


def test_parse_json_and_duplicates():
    text = '[{"label":"A","url":"socks5://1.1.1.1:1"},{"url":"socks5://1.1.1.1:1"}]'
    items, errors = proxy_pool.parse(text)
    assert len(items) == 1
    assert any("重复" in e for e in errors)


def test_parse_rejects_bad_expiry():
    items, errors = proxy_pool.parse("A,socks5://u:p@1.1.1.1:1,项目A,2026-13-99")
    assert items == []
    assert any("到期日" in e for e in errors)


def test_import_creates_then_updates(proxy_db):
    r1 = proxy_pool.import_text("socks5://u:p@1.1.1.1:1080")
    assert r1.created == 1
    r2 = proxy_pool.import_text("新标签,socks5://u:p@1.1.1.1:1080,组B")
    assert r2.updated == 1
    rows = db.list_proxies()
    assert len(rows) == 1
    assert rows[0]["label"] == "新标签"
    assert rows[0]["group_name"] == "组B"


def test_expired_proxy_never_picked(proxy_db):
    past = (date.today() - timedelta(days=1)).isoformat()
    future = (date.today() + timedelta(days=30)).isoformat()
    db.add_proxy("过期", "socks5://u:p@1.1.1.1:1", expires_on=past)
    db.add_proxy("有效", "socks5://u:p@2.2.2.2:2", expires_on=future)
    for i in range(30):
        assert db.pick_proxy(str(i)) == "socks5://u:p@2.2.2.2:2"


def test_all_expired_returns_empty(proxy_db):
    past = (date.today() - timedelta(days=1)).isoformat()
    db.add_proxy("过期", "socks5://u:p@1.1.1.1:1", expires_on=past)
    assert db.pick_proxy("x") == ""


def test_days_left():
    assert proxy_pool.days_left("") is None
    assert proxy_pool.days_left("not-a-date") is None
    assert proxy_pool.days_left(date.today().isoformat()) == 0
    assert proxy_pool.days_left((date.today() + timedelta(days=3)).isoformat()) == 3


def test_update_proxy_meta(proxy_db):
    pid = db.add_proxy("A", "socks5://u:p@1.1.1.1:1")
    assert db.update_proxy_meta(pid, expires_on="2027-01-01", extract_url="https://x/t?k=1")
    row = db.list_proxies()[0]
    assert row["expires_on"] == "2027-01-01"
    assert row["extract_url"] == "https://x/t?k=1"


def test_cli_import_file(proxy_db, tmp_path, capsys):
    import argparse

    from main import cmd_mpproxy

    f = tmp_path / "proxies.txt"
    f.write_text("A,socks5://u:p@1.1.1.1:1080,组A\nhttp://2.2.2.2:8080\n", encoding="utf-8")
    rc = cmd_mpproxy(argparse.Namespace(action="import", file=str(f), group=""))
    assert rc == 0
    out = capsys.readouterr().out
    assert "新增 2" in out
    assert len(db.list_proxies()) == 2


def test_proxy_url_is_encrypted_at_rest(proxy_db):
    db.add_proxy("A", "socks5://user:SECRET@1.1.1.1:1080")
    assert "SECRET" in db.list_proxies()[0]["url"]  # 读取时解密
    with db.session() as c:
        raw = c.execute("SELECT url FROM mp_proxies").fetchone()[0]
    assert raw.startswith("enc:")
    assert "SECRET" not in raw


def test_encrypted_proxy_dedupes_on_reimport(proxy_db):
    db.add_proxy("A", "socks5://user:pass@1.1.1.1:1080")
    db.add_proxy("B", "socks5://user:pass@1.1.1.1:1080")
    rows = db.list_proxies()
    assert len(rows) == 1
    assert rows[0]["label"] == "B"
