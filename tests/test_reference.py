"""跨平台同行参考: 相关性、取数、渲染、标题撞车。"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings  # noqa: E402
from pipeline import reference as ref  # noqa: E402
from sources import reference as src  # noqa: E402


# ---------------------------------------------------------------- 相关性
def test_relevant_rejects_shared_year_only():
    assert not src.relevant("2026工作计划Excel模板", "2026央视国庆晚会节目单")


def test_relevant_accepts_same_resource():
    assert src.relevant("身高差模拟器", "你们要的身高差模拟器教程来了")
    assert src.relevant("高性价比人生指南", "《高性价比人生指南》原文100页")


# ---------------------------------------------------------------- 取数
def _ts(days_ago: float) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _make_db(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE douyin_leads(
      id INTEGER PRIMARY KEY, title TEXT, author TEXT, share_count INTEGER,
      url TEXT, keyword TEXT, found_at TEXT, publish_at TEXT);
    CREATE TABLE hot_source_items(
      id INTEGER PRIMARY KEY, source TEXT, rank INTEGER, title TEXT, url TEXT,
      extra TEXT, published_at TEXT, captured_at TEXT);
    CREATE TABLE weibo_hot_items(
      id INTEGER PRIMARY KEY, title TEXT, heat REAL, rank INTEGER, captured_at TEXT);
    """)
    c.execute("INSERT INTO douyin_leads VALUES (1,?,?,?,?,?,?,?)",
              ("咐置身高差模拟叩苓｜身高差模拟器教程 #身高差 #模拟器",
               "作者A", 2115, "https://douyin.example/1", "咐置",
               _ts(1), _ts(2)))
    c.execute("INSERT INTO hot_source_items VALUES (1,?,?,?,?,?,?,?)",
              ("bili-pan", 1, "身高差模拟器网页版教程", "https://bili.example/1",
               "日常 · 播放12000", _ts(2), _ts(1)))
    # 微博: 30 天前 —— 走 stale 兜底
    c.execute("INSERT INTO hot_source_items VALUES (2,?,?,?,?,?,?,?)",
              ("weibo", 5, "身高差模拟器突然火了", "", "", _ts(30), _ts(30)))
    c.commit()
    c.close()


def test_list_reference_reads_and_marks_stale(tmp_path, monkeypatch):
    db = tmp_path / "platform.db"
    _make_db(db)
    monkeypatch.setattr(settings, "redian_db", str(db))
    monkeypatch.setattr(settings, "reference_enabled", True)

    r = src.list_reference(query="身高差模拟器", days=14, limit=8,
                           platforms=["douyin", "bilibili", "weibo"],
                           stale_days=60)
    assert r.by_platform.get("douyin") == 1
    assert r.by_platform.get("bilibili") == 1
    assert r.by_platform.get("weibo") == 1
    assert "weibo" in r.stale

    dy = next(p for p in r.posts if p.platform == "douyin")
    assert "咐置" not in dy.title and "#" not in dy.title
    assert dy.heat == 2115
    assert "转发" in dy.heat_label

    wb = next(p for p in r.posts if p.platform == "weibo")
    assert wb.stale is True


def test_reference_disabled_returns_empty(monkeypatch):
    monkeypatch.setattr(settings, "reference_enabled", False)
    r = src.list_reference(query="任意", days=14)
    assert r.posts == [] and r.by_platform == {}


# ---------------------------------------------------------------- 渲染
def test_render_masks_and_marks_stale():
    p = ref.RefProfile(
        posts=[
            src.RefPost(platform="douyin", title="《高性价比人生指南》原文100页",
                        heat=23000, heat_label="转发 2.3 万"),
            src.RefPost(platform="weibo", title="某条热搜", heat=10,
                        heat_label="热搜 #3", stale=True),
        ],
        by_platform={"douyin": 1, "weibo": 1},
        latest={"douyin": "2026-10-22", "weibo": "2026-10-01"},
        stale={"weibo"},
        days=14,
        query="高性价比人生指南 338页",
    )
    note = ref.render(p)
    assert "【跨平台同行参考】" in note
    assert "抖音" in note and "微博" in note
    assert "资源名" in note, "示例标题必须脱敏"
    assert "高性价比人生指南》原文" not in note, "共有片段必须被替换"
    assert "数据较旧" in note
    assert "http" not in note


def test_title_clash_detects_long_overlap():
    p = ref.RefProfile(posts=[
        src.RefPost(platform="douyin", title="2026工作计划Excel模板大全可编辑"),
    ])
    seg, n = ref.title_clash("2026工作计划Excel模板大全，直接改", p)
    assert n >= ref.CLASH_CHARS and seg


def test_title_clash_ignores_short_overlap():
    p = ref.RefProfile(posts=[src.RefPost(platform="douyin", title="完全不同的一条标题")])
    seg, n = ref.title_clash("2026工作计划模板", p)
    assert n < ref.CLASH_CHARS


# ---------------------------------------------------------------- prompt
def test_prompt_contains_cross_platform_note():
    from prompts.rewrite import build_user_prompt

    note = "【跨平台同行参考】抖音 2 条"
    p = build_user_prompt("expand", "标题", "原文", {}, image_count=0,
                          min_images=0, ref_note=note)
    assert note in p

    p2 = build_user_prompt("expand", "标题", "原文", {}, image_count=0,
                           min_images=0, skeleton_brief="【要点】x", ref_note=note)
    assert note in p2


def test_title_clash_can_ignore_the_resource_name():
    p = ref.RefProfile(posts=[
        src.RefPost(platform="douyin", title="演唱会座位模拟器 实拍视角查看"),
    ])
    new = "演唱会座位模拟器：各场馆实拍视角一键查（入口）"
    _, raw = ref.title_clash(new, p)
    assert raw >= ref.CLASH_CHARS
    _, n = ref.title_clash(new, p, ignore="演唱会座位模拟器")
    assert n < ref.CLASH_CHARS
