"""云端候选池：只给已换链候选、按资源去重、支持排除已处理。"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from server.cloud_data import candidates


def _db(tmp_path, monkeypatch):
    p = tmp_path / "redian.db"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(p) as c:
        c.executescript("""
        CREATE TABLE wechat_articles(
          id INTEGER PRIMARY KEY, title TEXT, url TEXT, author TEXT, content TEXT,
          publish_at TEXT, pan_urls TEXT, my_pan_urls TEXT, read_num INTEGER,
          trend_flag TEXT, quality INTEGER, created_at TEXT, benchmark_id INTEGER,
          pushed_at TEXT);
        CREATE TABLE wechat_pan_links(article_id INTEGER, pan_url TEXT);
        """)
        rows = [
            (1, "资源A课程", "http://x/1", "a", "正文" * 200, now,
             "https://pan.baidu.com/s/aaa", "https://pan.baidu.com/s/mine1",
             100, "苗头", 2, now, 0, ""),
            (2, "资源A课程副标题", "http://x/2", "b", "正文" * 200, now,
             "https://pan.baidu.com/s/aaa", "https://pan.baidu.com/s/mine2",
             0, "", 1, now, 0, ""),
            (3, "资源B模板", "http://x/3", "c", "正文" * 200, now,
             "https://pan.baidu.com/s/bbb", "https://pan.baidu.com/s/mine3",
             0, "", 1, now, 0, ""),
            (4, "未换链", "http://x/4", "d", "正文" * 200, now,
             "https://pan.baidu.com/s/ccc", "", 0, "", 1, now, 0, ""),
        ]
        c.executemany("INSERT INTO wechat_articles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        c.executemany("INSERT INTO wechat_pan_links VALUES(?,?)", [
            (1, "https://pan.baidu.com/s/aaa"),
            (2, "https://pan.baidu.com/s/aaa"),
            (3, "https://pan.baidu.com/s/bbb"),
            (4, "https://pan.baidu.com/s/ccc"),
        ])
    monkeypatch.setenv("REDIAN_DB", str(p))
    candidates.reload()
    return p


def test_candidates_only_swapped_and_dedup(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    items = candidates.list_candidates(days=7, limit=10)
    assert [x["article_id"] for x in items] == [1, 3]
    assert items[0]["res_key"] == "aaa"
    assert items[0]["res_repost"] == 2
    assert items[0]["repost"] == 1
    assert all(x["my_pan_urls"] for x in items)


def test_candidates_exclude_and_keyword(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    assert candidates.list_candidates(days=7, limit=10, exclude_ids={1, 2})[0]["article_id"] == 3
    only = candidates.list_candidates(days=7, limit=10, keyword="模板")
    assert [x["article_id"] for x in only] == [3]


def test_redian_list_candidates_uses_cloud(monkeypatch):
    from config.settings import settings
    from core import cloud_license
    from sources.redian_source import list_candidates

    monkeypatch.setattr(settings, "cloud_candidates", True)
    monkeypatch.setattr(cloud_license, "candidates", lambda **kw: [{
        "article_id": 99, "title": "云端候选", "url": "http://x/99",
        "author": "a", "content": "正文", "publish_at": "", "pan_urls": ["p"],
        "my_pan_urls": ["m"], "read_num": 3, "trend_flag": "", "quality": 1,
        "created_at": "", "benchmark_id": 0, "pushed_at": "", "repost": 2,
        "res_key": "rk", "res_repost": 4, "peer_read": 88, "score": 5.5,
        "origin": "redian",
    }])
    cs = list_candidates(days=7, limit=10)
    assert len(cs) == 1
    assert cs[0].article_id == 99 and cs[0].res_key == "rk"
    assert cs[0].swapped is True and cs[0].peer_read == 88
