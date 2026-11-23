"""同资源旁证 (`read_maps`) —— 聚合盘链必须剔除, 真·同资源多标题必须保留。

★ 2026-11-23 踩坑复盘:
  对标号把当天多篇互不相关的文章塞进**同一个网盘链接**。实测 `045ea3668d67`
  一个 share id 下挂着黄仁勋 / 「最难考的双非top5」/ 韦东奕 / 丁薛祥 等 9 个题材,
  其中黄仁勋那篇阅读 1951。旧实现按 share id 取 max, 于是后面每一篇引用该链接
  的稿都拿到 1951 的旁证 → 满足 `BURST_READ(1000)` → 拿到爆款豁免
  → 14 天同资源冷却被整体作废。实测近 14 天有 15 条稿是**仅凭**聚合链过关的,
  它们同标题自己一篇都没跑起来。

这里钉住三件事:
  1. 挂 >=3 个不同标题的 share id 不进 `by_res`;
  2. 只挂 1-2 个标题的真·同资源多标题链**保留**(实测「刺绣打字机」两个标题、阅读 1863);
  3. 同标题口径 (`by_title`) 完全不受影响 —— 聚合链上单篇跑起来的稿子仍能自证。
"""
from __future__ import annotations

import sqlite3

from core.timeutil import local_now
from sources import redian_source as rs


def _redian(tmp_path, monkeypatch, rows):
    """rows: [(id, title, read_num, pan_urls)]

    ★ `created_at` 必须存成**字符串**: `read_maps` 用 `local_cutoff()` 拼的时间
      字符串做比较, 而 SQLite 里数字恒小于文本 —— 存 REAL 时间戳会让所有行
      被时间条件过滤掉, 测试就变成"什么都查不到"的假通过。
    """
    p = tmp_path / "redian.db"
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE wechat_articles(
      id INTEGER PRIMARY KEY, title TEXT, read_num INTEGER, publish_at TEXT,
      pan_urls TEXT, created_at TEXT)""")
    now = local_now()
    c.executemany(
        "INSERT INTO wechat_articles VALUES (?,?,?,NULL,?,?)",
        [(i, t, r, pan, now) for i, t, r, pan in rows])
    c.commit()
    c.close()
    monkeypatch.setattr(rs, "connect_redian", lambda: sqlite3.connect(p))
    rs.clear_read_cache()
    return p


def test_aggregated_link_is_excluded(tmp_path, monkeypatch):
    """一个 share id 挂 3 个互不相关的标题 → 它的高阅读不能借给任何题材。"""
    agg = "https://pan.quark.cn/s/045ea3668d67"
    _redian(tmp_path, monkeypatch, [
        (1, "最新！黄仁勋辞职后加盟香港科技大学", 1951, agg),
        (2, "最难考的双非top5", 341, agg),
        (3, "韦东奕，获奖！", 134, agg),
    ])
    by_title, by_res = rs.read_maps()

    assert "045ea3668d67" not in by_res, "聚合盘链必须从同资源口径里剔除"
    # 同标题口径不受影响 —— 黄仁勋那篇自己确实跑起来了
    assert by_title[rs.norm_title("最新！黄仁勋辞职后加盟香港科技大学")] == 1951


def test_two_title_link_is_kept(tmp_path, monkeypatch):
    """只挂 2 个标题的是真·同资源重复发, 必须保留（实测「刺绣打字机」1863 阅读）。"""
    same = "https://pan.quark.cn/s/916875c338de"
    _redian(tmp_path, monkeypatch, [
        (1, "刺绣打字机直达链接入口", 1863, same),
        (2, "刺绣打字机无广直达链接入口", 0, same),
        (3, "七宗罪测试附入口免费", 2078, "https://pan.quark.cn/s/d3c27eaa8c08"),
    ])
    _, by_res = rs.read_maps()

    assert by_res["916875c338de"] == 1863
    assert by_res["d3c27eaa8c08"] == 2078


def test_same_title_different_link_counts_as_one(tmp_path, monkeypatch):
    """同一标题、不同盘链（各号各转存一次）—— 标题只有一个, 不该被判成聚合。"""
    k1 = "https://pan.quark.cn/s/aaaa1111"
    k2 = "https://pan.quark.cn/s/bbbb2222"
    _redian(tmp_path, monkeypatch, [
        (1, "麦穗与羊原稿自取", 900, k1),
        (2, "麦穗与羊原稿自取", 1200, k2),
        (3, "麦穗与羊原稿自取【入口】", 300, k1),
    ])
    _, by_res = rs.read_maps()

    # 归一后是同一个标题 → 每个 id 只挂 1 个标题, 都保留
    assert by_res[k1.split("/")[-1]] == 900
    assert by_res[k2.split("/")[-1]] == 1200


def test_missing_db_returns_empty(tmp_path, monkeypatch):
    """redian 库不存在时返回空 map, 不抛异常。"""
    import sources.redian_source as m

    monkeypatch.setattr(m, "connect_redian",
                        lambda: (_ for _ in ()).throw(FileNotFoundError("no db")))
    m.clear_read_cache()
    assert m.read_maps() == ({}, {})


def test_empty_pan_urls_does_not_crash(tmp_path, monkeypatch):
    """pan_urls 为空/只有空白行时不该产生空字符串 key。"""
    _redian(tmp_path, monkeypatch, [
        (1, "没有盘链的文章", 5000, ""),
        (2, "只有空白的文章", 6000, "\n   \n"),
    ])
    by_title, by_res = rs.read_maps()
    assert by_res == {}
    assert by_title[rs.norm_title("没有盘链的文章")] == 5000
