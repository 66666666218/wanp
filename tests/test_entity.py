"""实体台账：词是否有搜索需求、赢家号归属、一词一号锁。

数据依据（2026-11-20 阅读归因，449 篇已发布稿）：
- 搜一搜占 91.1% 阅读；
- 同实体同日多号 73 组，赢家占该组搜一搜中位 **72.7%**；
- 全周期按实体看，最大号占比中位 **100%**（85/102 个 ≥80%）；
- 发够篇数但单篇最高 <20 的词（拼豆 9 篇最高 15、出生那天的月亮 7 篇最高 14）
  继续铺 100% 是 0 流量。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date

from pipeline import entity as ent


# ---------------------------------------------------------------- 实体键
def test_entity_key_strips_marketing_and_heat_prefix():
    assert ent.entity_key("刺绣打字机直达链接入口") == "刺绣打字机"
    assert ent.entity_key("最近很火的刺绣打字机 附链接 【自取】") == "刺绣打字机"
    assert ent.entity_key("身高差模拟器 附链接 【自取】") == "身高差模拟器"
    # 同一资源的三种写法必须收敛到同一个键，否则赢家号统计会散掉
    assert ent.entity_key("最近爆火的河北内卷网入口") == ent.entity_key("河北内卷网 入口")


def test_entity_key_empty_returns_blank():
    assert ent.entity_key("") == ""
    assert ent.entity_key("入口") == ""


# ---------------------------------------------------------------- 台账
def _db(tmp_path, rows):
    """造一个最小 memory.db。rows: (account_id, msg_id, item_idx, title, ref_date, channels)"""
    p = tmp_path / "memory.db"
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE read_snapshots(
        snap_date TEXT, account_id INT, msg_id INT, item_idx INT, title TEXT,
        ref_date TEXT, total_reads INT, channels TEXT, ts REAL, total_friend_cnt INT)""")
    for aid, mid, idx, title, rd, ch in rows:
        c.execute("INSERT INTO read_snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                  ("2026-11-20", aid, mid, idx, title, rd, 0,
                   json.dumps(ch), 0, None))
    c.commit()
    c.close()
    return p


def test_verdict_dead_after_enough_posts(tmp_path):
    p = _db(tmp_path, [
        (6, 1, 1, "拼豆速拼图纸入口", "2026-11-01", {"7": 12}),
        (9, 2, 1, "拼豆速拼图纸入口", "2026-11-02", {"7": 3}),
        (10, 3, 1, "拼豆速拼图纸入口 最新", "2026-11-03", {"7": 15}),
    ])
    lg = ent.build(p)
    assert lg.stat("拼豆速拼图纸").posts == 3
    # 用临时台账替换缓存，才能让 verdict 读到这份数据
    ent._CACHE["lg"] = lg
    try:
        assert ent.verdict("拼豆速拼图纸", {6, 9, 10}) == "dead"
        # 样本不足 → 不下结论（"没测到"不等于"确认没人搜"）
        assert ent.verdict("拼豆速拼图纸", {6, 9, 10}, min_posts=4) == "unknown"
    finally:
        ent.clear_cache()


def test_verdict_live_and_owner(tmp_path):
    p = _db(tmp_path, [
        (5, 1, 1, "刺绣打字机直达链接入口", "2026-10-17", {"7": 1272}),
        (6, 2, 1, "刺绣打字机直链", "2026-10-17", {"7": 101}),
        (2, 3, 1, "刺绣打字机入口", "2026-10-18", {"7": 75}),
    ])
    lg = ent.build(p)
    ent._CACHE["lg"] = lg
    try:
        assert ent.verdict("刺绣打字机", {5, 6, 2}) == "live"
        assert lg.owner("刺绣打字机", {5, 6, 2}) == (5, 1272)
        # 赢家号停用后，第二名接班
        assert lg.owner("刺绣打字机", {6, 2}) == (6, 101)
        # 全部停用 → 没有赢家
        assert lg.owner("刺绣打字机", {1}) == (0, 0)
    finally:
        ent.clear_cache()


def test_dead_verdict_ignores_disabled_accounts(tmp_path):
    """停用号的历史量不能代表"这个词还能跑"。"""
    p = _db(tmp_path, [
        (5, 1, 1, "老资源入口", "2026-09-01", {"7": 900}),
        (9, 2, 1, "老资源入口", "2026-11-01", {"7": 1}),
        (10, 3, 1, "老资源入口", "2026-11-02", {"7": 2}),
        (12, 4, 1, "老资源入口", "2026-11-03", {"7": 1}),
    ])
    ent._CACHE["lg"] = ent.build(p)
    try:
        assert ent.verdict("老资源", {5, 9, 10, 12}) == "live"
        assert ent.verdict("老资源", {9, 10, 12}) == "dead"
    finally:
        ent.clear_cache()


def test_latest_snapshot_wins(tmp_path):
    """同一篇有多天快照时按最新 ref_date 取，不能累加。"""
    p = _db(tmp_path, [
        (6, 1, 1, "身高差模拟器", "2026-10-23", {"7": 100}),
        (6, 1, 1, "身高差模拟器", "2026-10-25", {"7": 1040}),
    ])
    lg = ent.build(p)
    st = lg.stat("身高差模拟器")
    assert st.posts == 1
    assert st.src7_sum == 1040


def test_handoff_days(tmp_path):
    p = _db(tmp_path, [
        (6, 1, 1, "刺绣打字机入口", "2026-10-18", {"7": 100}),
    ])
    ent._CACHE["lg"] = ent.build(p)
    try:
        today = date(2026, 10, 28)
        assert ent.handoff_days("刺绣打字机", 6, today=today) == 10
        assert ent.handoff_days("刺绣打字机", 7, today=today) is None
    finally:
        ent.clear_cache()


def test_missing_db_is_not_an_error(tmp_path):
    lg = ent.build(tmp_path / "nope.db")
    assert lg.stats == {}
    assert ent.Ledger().owner("任何词") == (0, 0)


def test_rows_picks_latest_by_snap_date_not_ref_date(tmp_path):
    """同一篇的每行快照 `ref_date`（发布日）都一样，拿它比较会取到旧快照。

    旧实现 `if ref_date >= prev_ref_date` 在 ref_date 恒等时**永远成立**，
    于是"最后读到的那行"获胜 —— 逆序写入（补历史 / 重跑导入）就会取到最早的
    小阅读数，把整个实体台账的搜一搜权重压扁。
    """
    p = tmp_path / "memory.db"
    c = sqlite3.connect(p)
    c.execute("""CREATE TABLE read_snapshots(
        snap_date TEXT, account_id INT, msg_id INT, item_idx INT, title TEXT,
        ref_date TEXT, total_reads INT, channels TEXT, ts REAL, total_friend_cnt INT)""")
    # 故意倒序写：先最新，再补旧的
    for snap, reads in (("2026-11-23", 300), ("2026-11-22", 90), ("2026-11-21", 10)):
        c.execute("INSERT INTO read_snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (snap, 1, 555, 1, "某测试文章", "2026/11/20", reads, "{}", 0, None))
    c.commit()
    c.close()
    rows = ent._rows(p)
    assert len(rows) == 1
    assert rows[0][3] == 300          # 取最新快照的累计阅读
