"""云端只读数据层：redian 需求/热度快照 + memory 特征表。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from server import factor_rules
from server.cloud_data import demand, heat, memory


@pytest.fixture()
def cloud_dbs(tmp_path, monkeypatch):
    redian = tmp_path / "redian.db"
    mem = tmp_path / "memory.db"
    now = datetime.now()
    fmt = "%Y-%m-%d %H:%M:%S"
    with sqlite3.connect(redian) as c:
        c.executescript("""
        CREATE TABLE wechat_articles(
          id INTEGER PRIMARY KEY, pan_url TEXT, publish_at TEXT,
          author TEXT, created_at TEXT);
        CREATE TABLE wechat_pan_links(article_id INTEGER, pan_url TEXT);
        CREATE TABLE xianyu_items(title TEXT, price TEXT, created_at TEXT);
        CREATE TABLE xunlei_group_shares(title TEXT, msg_time TEXT);
        CREATE TABLE hot_source_items(title TEXT, captured_at TEXT);
        """)
        # 需求池：目标标题里的稀有 4-gram 在闲鱼命中
        c.execute("INSERT INTO xianyu_items VALUES(?,?,?)",
                  ("蓝色鲸鱼刺绣打字机素材包", "¥9.9", now.strftime(fmt)))
        for i in range(200):
            c.execute("INSERT INTO xianyu_items VALUES(?,?,?)",
                      (f"普通模板{i}", "", now.strftime(fmt)))
        # 热度：目标资源 3 篇，近 48h 全库有足够样本
        rows = [(900, "https://pan.baidu.com/s/target", "a")]
        rows.append((901, "https://pan.baidu.com/s/target", "b"))
        rows.append((902, "https://pan.baidu.com/s/target", "c"))
        for i in range(30):
            rows.append((1000 + i, f"https://pan.baidu.com/s/x{i}", f"u{i}"))
        for aid, pan, author in rows:
            ts = (now - timedelta(hours=1 + (aid % 12))).strftime(fmt)
            c.execute("INSERT INTO wechat_articles VALUES(?,?,?,?,?)",
                      (aid, pan, ts, author, ts))
            c.execute("INSERT INTO wechat_pan_links VALUES(?,?)", (aid, pan))
    with sqlite3.connect(mem) as c:
        c.executescript("""
        CREATE TABLE feature_stats(
          dim TEXT, value TEXT, n INTEGER, read_med REAL,
          score REAL, conf REAL, updated_at REAL);
        """)
        for dim, val in (("category", "模板素材"), ("resource_type", "模板"),
                         ("topic", "工作计划excel模板"), ("title_len", "15-20"),
                         ("title_number", "1")):
            c.execute("INSERT INTO feature_stats VALUES(?,?,?,?,?,?,?)",
                      (dim, val, 20, 800, 82.0, 1.0, 0))
    monkeypatch.setenv("REDIAN_DB", str(redian))
    monkeypatch.setenv("GZH_MEMORY_DB", str(mem))
    monkeypatch.setenv("CLOUD_DATA", "1")
    heat.clear_cache()
    demand._INDEX = None
    memory._STATS_CACHE = ((None, 0), 0.0, {})
    return redian, mem


def test_cloud_demand_index(cloud_dbs):
    d = demand.demand_score("蓝色鲸鱼刺绣打字机素材包", days=14)
    assert d["corpus_size"] == 201
    assert d["score"] > 0
    assert any("鲸鱼" in e["term"] for e in d["evidences"])


def test_cloud_heat_measure(cloud_dbs):
    h = heat.measure("target", xianyu=3)
    assert h
    assert h.posts == 3
    assert h.authors == 3
    assert h.data_ok is True
    assert h.conf == 1.0
    assert 0 <= h.score <= 100


def test_cloud_memory_score(cloud_dbs):
    sc, note, conf = memory.score("2026工作计划Excel模板")
    assert sc > 50
    assert conf > 0
    assert "模板" in note or "category" in note


def test_factor_rules_prefers_cloud_data(cloud_dbs):
    raw = {
        "title": "蓝色鲸鱼刺绣打字机素材包",
        "content": "正文" * 200,
        "res_repost": 3, "repost": 2, "read_num": 0, "peer_read": 1200,
        "my_pan_urls": ["https://pan.baidu.com/s/mine"],
        "pan_urls": ["https://pan.baidu.com/s/target"],
        "res_key": "target",
        "publish_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "history_titles": [],
        # 客户端信号故意给 0；有云端数据时必须被覆盖
        "signals": {"demand": {"score": 0, "conf": 1, "note": "旧信号"},
                    "memory": {"score": 0, "conf": 1, "note": "旧信号"}},
    }
    factors, hard = factor_rules.factors_from_raw(
        raw, lambda t, c: ("allow", []))
    by = {f["key"]: f for f in factors}
    assert not hard
    assert by["demand"]["score"] > 0
    assert "云端" in by["demand"]["note"] or "redian" in by["demand"]["note"]
    assert by["memory"]["conf"] > 0
    assert by["heat"]["score"] >= 0


def test_cloud_demand_respects_xianyu_switch(cloud_dbs):
    d = demand.demand_score("蓝色鲸鱼刺绣打字机素材包", days=14, xianyu=False)
    assert d["corpus_size"] == 0
    assert d["score"] == 0


def test_cloud_paid_evidence_reaches_money_and_heat(cloud_dbs):
    """云端 paid_n 必须传给 money/heat，不能被 demand 因子吃掉。"""
    raw = {
        "title": "蓝色鲸鱼刺绣打字机素材包",
        "content": "正文" * 200,
        "res_repost": 3, "repost": 2, "read_num": 0, "peer_read": 1200,
        "my_pan_urls": ["https://pan.baidu.com/s/mine"],
        "pan_urls": ["https://pan.baidu.com/s/target"],
        "res_key": "target",
        "publish_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "history_titles": [],
        "demand_xianyu": True,
        "signals": {},
    }
    factors, _ = factor_rules.factors_from_raw(raw, lambda t, c: ("allow", []))
    by = {f["key"]: f for f in factors}
    assert "闲鱼有人在卖" in by["money"]["note"]
    assert by["money"]["score"] == 84.0
    assert "闲鱼 1 条" in by["heat"]["note"]
