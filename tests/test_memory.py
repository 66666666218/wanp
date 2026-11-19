"""数据记忆系统 —— 特征、重建、打分、导入（全离线）。"""
from __future__ import annotations

import sqlite3
import time

import pytest

from pipeline import memory


def _redian(tmp_path, monkeypatch):
    p = tmp_path / "redian.db"
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE wechat_articles(
      id INTEGER PRIMARY KEY, title TEXT, read_num INTEGER, publish_at TEXT,
      pan_urls TEXT, created_at REAL)""")
    now = time.time()
    rows = []
    for i in range(20):
        rows.append((100 + i, f"剪辑软件安装包{i}", 5000 + i, "", "https://pan.quark.cn/s/a", now))
    for i in range(20):
        rows.append((200 + i, f"高清壁纸图集{i}", 5, "", "https://pan.quark.cn/s/b", now))
    c.executemany("INSERT INTO wechat_articles VALUES (?,?,?,?,?,?)", rows)
    c.commit()
    c.close()
    import sources.redian_source as rs
    monkeypatch.setattr(rs, "connect_redian", lambda: sqlite3.connect(p))
    monkeypatch.setattr(memory, "memory_path", lambda: tmp_path / "memory.db")
    return p


def test_features_category_and_media():
    f = memory.features("2026考研英语网课入口【免费】")
    assert f["category"] == "课程教程"
    assert f["title_year"] == "1"
    assert f["title_entry"] == "1"
    assert memory.features("高清壁纸图集")["resource_type"] == "图片"
    assert memory.features("剪辑软件安装包")["resource_type"] == "软件"


def test_rebuild_and_score_separates_high_low(tmp_path, monkeypatch):
    _redian(tmp_path, monkeypatch)
    res = memory.rebuild(days=180)
    assert res["ok"] and res["samples"] == 40
    hi, note, conf = memory.score("剪辑软件安装包")
    lo, _, _ = memory.score("高清壁纸图集")
    assert conf > 0
    assert hi > lo, (hi, lo, note)
    s = memory.summary()
    assert s["features"] > 0 and s["baseline"] > 0


def test_score_without_memory_returns_neutral(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "memory_path", lambda: tmp_path / "empty.db")
    sc, note, conf = memory.score("任意标题")
    assert sc == 50.0 and conf == 0.0
    assert "无记忆" in note


def test_import_outcomes(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "memory_path", lambda: tmp_path / "memory.db")
    p = tmp_path / "read.csv"
    p.write_text("task_id,account_id,title,read_num\n1,2,测试标题,1234\n2,2,另一个标题,56\n",
                 encoding="utf-8")
    assert memory.import_outcomes(str(p)) == 2
    s = memory.summary()
    assert s["outcomes"] == 2


def test_decider_memory_factor(monkeypatch):
    from pipeline import decider
    from sources.redian_source import Candidate

    monkeypatch.setattr(memory, "score", lambda t, p=None, **k: (70.0, "test", 0.5))
    cd = Candidate(article_id=1, title="标题", url="", author="", content="",
                   publish_at="", pan_urls=[], my_pan_urls=[])
    sc, note, conf = decider._f_memory(cd)
    assert sc == 70.0 and conf == 0.5 and note == "test"


def test_own_outcomes_blend_into_score(tmp_path, monkeypatch):
    """本号真实阅读数据要参与打分（own_ 特征，权重 0.6）。"""
    monkeypatch.setattr(memory, "memory_path", lambda: tmp_path / "memory.db")
    p = tmp_path / "own.csv"
    lines = ["task_id,account_id,title,read_num"]
    for i in range(12):
        lines.append(f"{i+1},1,剪辑软件安装包{i},5000")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert memory.import_outcomes(str(p)) == 12
    sc, note, conf = memory.score("剪辑软件安装包")
    assert conf > 0
    assert "own" in note, note


def test_read_snapshots_gets_friend_column_on_legacy_db(tmp_path, monkeypatch):
    """老库没有 total_friend_cnt 时要自动补列，否则新 INSERT 直接报错。"""
    p = tmp_path / "memory.db"
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE read_snapshots(
      snap_date TEXT NOT NULL, account_id INTEGER NOT NULL,
      msg_id INTEGER NOT NULL, item_idx INTEGER NOT NULL,
      title TEXT, ref_date TEXT, total_reads INTEGER, channels TEXT, ts REAL,
      PRIMARY KEY(snap_date, account_id, msg_id, item_idx))""")
    c.commit()
    c.close()
    monkeypatch.setattr(memory, "memory_path", lambda: p)
    with memory._conn() as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(read_snapshots)")]
        assert "total_friend_cnt" in cols
        conn.execute(
            "INSERT INTO read_snapshots"
            "(snap_date,account_id,msg_id,item_idx,title,ref_date,"
            "total_reads,channels,total_friend_cnt,ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("2026-11-19", 1, 2247483682, 1, "七宗罪VS七美德测试", "", 1303, "{}", 3, 0.0))
        conn.commit()
        row = conn.execute("SELECT total_friend_cnt FROM read_snapshots").fetchone()
        assert row[0] == 3


def test_topic_key_strips_generic_words():
    assert memory.topic_key("身高差模拟器 附链接 【自取】") == "身高差模拟器"
    assert memory.topic_key("刺绣打字机直达链接入口") == "刺绣打字机"
    t = memory.topic_key("亲测！苹果ios共享id，测试可用 10月1最新免费入口")
    assert "苹果ios共享id" in t
