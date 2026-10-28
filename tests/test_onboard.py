"""接号体检 + 数据源体检。

这两个是"明天给几个号真跑"之前必须先能自证的东西：
  - onboard：每个号到底能不能取 token、有没有 draft 权限、草稿箱还剩多少；
  - source：redian 到底接上了没有、数据新不新、能不能吃。
"""
from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from core import accounts
from publishers import probe, wechat_draft


def acct(**kw):
    base = dict(id=1, name="测试号", appid="wxTEST", appsecret="s" * 32,
                author="", source="db")
    base.update(kw)
    return accounts.Account(**base)


# ---------------------------------------------------------------- 账号体检

def test_no_account_at_all():
    with patch.object(probe.accounts, "resolve", return_value=None):
        r = probe.probe(99)
    assert r.verdict == "no_cred"
    assert "account --add" in r.next_step


def test_unconfigured_account():
    with patch.object(probe.accounts, "resolve", return_value=acct(appid="", appsecret="")):
        r = probe.probe(1)
    assert r.verdict == "no_cred"
    assert r.configured is False
    assert "AppID" in r.next_step


def test_deep_false_is_offline():
    with patch.object(probe.accounts, "resolve", return_value=acct()), \
         patch.object(wechat_draft, "get_token") as gt:
        r = probe.probe(1, deep=False)
    assert r.verdict == "ok"
    gt.assert_not_called()


def test_ip_whitelist_error_is_classified():
    err = wechat_draft.DraftError(
        "获取 access_token 失败 —— [40164] 当前机器的出口 IP 不在这个公众号的 IP 白名单里")
    with patch.object(probe.accounts, "resolve", return_value=acct()), \
         patch.object(wechat_draft, "get_token", side_effect=err):
        r = probe.probe(1)
    assert r.verdict == "ip"
    assert r.ip_whitelist_ok is False
    assert r.token_ok is False
    assert "IP白名单" in r.next_step


def test_unauthorized_means_not_certified():
    err = wechat_draft.DraftError("[48001] 这个接口没有权限 —— 账号未认证")
    with patch.object(probe.accounts, "resolve", return_value=acct()), \
         patch.object(wechat_draft, "get_token", side_effect=err):
        r = probe.probe(1)
    assert r.verdict == "auth"
    assert r.certified is False
    assert "认证" in r.next_step


def test_invalid_secret_is_classified():
    err = wechat_draft.DraftError("[40001] AppSecret 不对, 或 access_token 已失效")
    with patch.object(probe.accounts, "resolve", return_value=acct()), \
         patch.object(wechat_draft, "get_token", side_effect=err):
        r = probe.probe(1)
    assert r.verdict == "no_cred"
    assert "32 位" in " ".join(r.notes)


def test_happy_path_reads_draft_box():
    with patch.object(probe.accounts, "resolve", return_value=acct()), \
         patch.object(wechat_draft, "get_token", return_value="tk"), \
         patch.object(wechat_draft, "draft_box_size", return_value=12):
        r = probe.probe(1)
    assert r.verdict == "ok"
    assert r.token_ok is True
    assert r.draft_count == 12
    assert "12/100" in r.next_step


def test_full_draft_box_blocks_push():
    with patch.object(probe.accounts, "resolve", return_value=acct()), \
         patch.object(wechat_draft, "get_token", return_value="tk"), \
         patch.object(wechat_draft, "draft_box_size", return_value=100):
        r = probe.probe(1)
    assert r.verdict == "draft_full"
    assert "删" in r.next_step


def test_nearly_full_warns():
    with patch.object(probe.accounts, "resolve", return_value=acct()), \
         patch.object(wechat_draft, "get_token", return_value="tk"), \
         patch.object(wechat_draft, "draft_box_size", return_value=95):
        r = probe.probe(1)
    assert r.verdict == "ok"
    assert any("只剩 5 条" in n for n in r.notes)


def test_summarize_counts_reasons():
    rs = [probe.ProbeResult(1, "A", verdict="ok"),
          probe.ProbeResult(2, "B", verdict="ip"),
          probe.ProbeResult(3, "C", verdict="ip")]
    s = probe.summarize(rs)
    assert "1/3" in s
    assert "IP 白名单 2 个" in s


def test_summarize_all_ok():
    assert probe.summarize([probe.ProbeResult(1, "A", verdict="ok")]) == "全部 1 个号可用"


# ---------------------------------------------------------------- 数据源体检

def _make_redian(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE wechat_articles(
      id INTEGER PRIMARY KEY, title TEXT, created_at TEXT, my_pan_urls TEXT,
      benchmark_id INTEGER);
    CREATE TABLE wechat_pan_links(article_id INTEGER, pan_url TEXT);
    CREATE TABLE xianyu_items(id INTEGER PRIMARY KEY, title TEXT, created_at TEXT);
    CREATE TABLE xunlei_group_shares(id INTEGER PRIMARY KEY, msg_time TEXT);
    CREATE TABLE hot_source_items(id INTEGER PRIMARY KEY, captured_at TEXT);
    """)
    from datetime import datetime, timedelta

    now = datetime.now()
    def ts(**kw):
        return (now - timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S.%f")

    rows = [
        (1, "今天的新稿", ts(minutes=5), "https://pan.quark.cn/s/aaa", 7),
        (2, "三小时前", ts(hours=3), "https://pan.quark.cn/s/bbb", 8),
        (3, "没换链", ts(hours=9), "", 0),
        (4, "十天前", ts(days=10), "https://pan.quark.cn/s/ccc", 7),
    ]
    c.executemany("INSERT INTO wechat_articles VALUES (?,?,?,?,?)", rows)
    c.executemany("INSERT INTO wechat_pan_links VALUES (?,?)",
                  [(1, "https://pan.quark.cn/s/aaa"), (2, "https://pan.quark.cn/s/bbb")])
    c.execute("INSERT INTO xianyu_items VALUES (1,'a',?)", (ts(minutes=10),))
    c.execute("INSERT INTO xunlei_group_shares VALUES (1,?)", (ts(minutes=20),))
    c.execute("INSERT INTO hot_source_items VALUES (1,?)", (ts(hours=1),))
    c.commit()
    c.close()


def test_health_missing_db():
    from config.settings import settings

    with patch.object(settings, "redian_db", str(Path(tempfile.gettempdir()) / "nope_xyz.db")):
        h = probe_health()
    assert h["ok"] is False
    assert any("REDIAN_DB" in w for w in h["warnings"])


def probe_health(days=7):
    from sources import redian_source

    return redian_source.health(days)


def test_health_real_numbers():
    from config.settings import settings

    d = Path(tempfile.mkdtemp())
    db = d / "platform.db"
    _make_redian(db)
    with patch.object(settings, "redian_db", str(db)):
        h = probe_health(7)

    assert h["exists"] is True
    assert h["ok"] is True
    assert h["articles"]["total"] == 4
    assert h["articles"]["in_window"] == 3          # 十天前那篇被窗口挡掉
    assert h["swapped"]["in_window"] == 2
    assert h["swapped"]["pending"] == 1
    assert h["benchmarks"] == 2                     # 7 和 8
    assert h["resources"] == 2
    assert all(not x["stale"] for x in h["demand"])


def test_health_flags_stopped_source():
    """需求源都停更时必须报警 —— 否则决策会拿旧信号当新信号。"""
    from config.settings import settings

    d = Path(tempfile.mkdtemp())
    db = d / "platform.db"
    _make_redian(db)
    c = sqlite3.connect(db)
    old = "2026-01-01 00:00:00.000000"
    c.execute("UPDATE xianyu_items SET created_at=?", (old,))
    c.execute("UPDATE xunlei_group_shares SET msg_time=?", (old,))
    c.execute("UPDATE hot_source_items SET captured_at=?", (old,))
    c.commit()
    c.close()
    with patch.object(settings, "redian_db", str(db)):
        h = probe_health(7)

    assert all(x["stale"] for x in h["demand"])
    assert any("需求源" in w for w in h["warnings"])


def test_health_flags_no_swap():
    """有文章但一篇没换链 —— 候选池会空, 必须说清原因。"""
    from config.settings import settings

    d = Path(tempfile.mkdtemp())
    db = d / "platform.db"
    _make_redian(db)
    c = sqlite3.connect(db)
    c.execute("UPDATE wechat_articles SET my_pan_urls=''")
    c.commit()
    c.close()
    with patch.object(settings, "redian_db", str(db)):
        h = probe_health(7)

    assert h["swapped"]["in_window"] == 0
    assert any("换链" in w and "候选" in w for w in h["warnings"])


# ---------------------------------------------------------------- 时间口径

def test_local_cutoff_matches_redian_semantics():
    """redian 用 datetime.now() 写库, 所以边界必须是本地时间, 不能用 UTC 的 datetime('now')。"""
    from datetime import datetime, timedelta

    from core.timeutil import local_cutoff

    got = datetime.strptime(local_cutoff(7), "%Y-%m-%d %H:%M:%S")
    want = datetime.now() - timedelta(days=7)
    assert abs((got - want).total_seconds()) < 5


def test_human_age():
    from datetime import datetime, timedelta

    from core.timeutil import human_age

    now = datetime.now()
    assert human_age(now.strftime("%Y-%m-%d %H:%M:%S")) == "0 秒前" or "秒前" in human_age(
        now.strftime("%Y-%m-%d %H:%M:%S"))
    assert "分钟前" in human_age((now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"))
    assert "小时前" in human_age((now - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"))
    assert "天前" in human_age((now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"))
    assert human_age(None) == "未知"
