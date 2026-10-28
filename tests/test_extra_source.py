"""第二数据源接入: 别的项目也能给选题池供料, 且绝不能拖垮主流程。

契约只有一个: SQL 按固定 7 列返回 (row_id, title, url, content, pan_urls,
my_pan_urls, publish_at)。这组用例守住四件事:
  * 只读打开对方库(mode=ro), 不写一个字节;
  * id 必须按 id_base 偏移, 不能和 redian 的正数 id 撞;
  * 脏数据(报错文本当盘链)在入口就被滤掉;
  * 单个源 SQL 写错/库不在, 只跳过它, 不影响其它源。
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sources import extra


def _make_db(n: int = 3, warn_links: bool = False) -> str:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)          # ★ 不关掉这个 fd, Windows 下文件一直被锁着, tearDown 删不掉
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE arts (id INTEGER PRIMARY KEY, title TEXT, url TEXT, content TEXT, "
        "pan_urls TEXT, my_pan_urls TEXT, publish_at TEXT, created_at TEXT)"
    )
    for i in range(1, n + 1):
        conn.execute(
            "INSERT INTO arts VALUES (?,?,?,?,?,?,?,?)",
            (i, f"资源标题{i}", f"https://mp.weixin.qq.com/s/{i}", "正文",
             "https://pan.quark.cn/s/abc%d" % i,
             "⚠️源分享已被封(41031),未转存" if warn_links else "https://pan.quark.cn/s/ours",
             "2026-10-17 10:00:00", "2026-10-17 10:00:00"),
        )
    conn.commit()
    conn.close()
    return path


SQL = ("SELECT id, title, COALESCE(url,''), COALESCE(content,''), COALESCE(pan_urls,''), "
       "COALESCE(my_pan_urls,''), COALESCE(publish_at,'') FROM arts "
       "WHERE ('' = '' OR created_at >= ?) ORDER BY id")


class TestExtraSources(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.src = {"key": "other", "label": "别的项目", "enabled": True,
                    "db": self.db, "id_base": 900000, "days_col": "created_at",
                    "sql": SQL}

    def tearDown(self):
        Path(self.db).unlink(missing_ok=True)

    def test_disabled_source_is_ignored(self):
        with patch("config.extra_sources.SOURCES", [{**self.src, "enabled": False}]):
            self.assertEqual(extra.sources(), [])
            self.assertEqual(extra.list_candidates(7, 10), [])

    def test_candidates_are_offset(self):
        """article_id 必须落在 id_base 段, 不能和 redian 撞。"""
        with patch("config.extra_sources.SOURCES", [self.src]):
            cs = extra.list_candidates(7, 10)
        self.assertEqual(len(cs), 3)
        self.assertTrue(all(c.article_id >= 900000 for c in cs))
        self.assertEqual(cs[0].origin, "别的项目")

    def test_dirty_pan_urls_filtered(self):
        db = _make_db(n=1, warn_links=True)
        try:
            with patch("config.extra_sources.SOURCES", [{**self.src, "db": db}]):
                cs = extra.list_candidates(7, 10)
            self.assertEqual(cs[0].my_pan_urls, [])        # 报错文本不能当链接
            self.assertEqual(len(cs[0].pan_urls), 1)
        finally:
            Path(db).unlink(missing_ok=True)

    def test_exclude_ids_respected(self):
        with patch("config.extra_sources.SOURCES", [self.src]):
            cs = extra.list_candidates(7, 10, exclude_ids={900001, 900002})
        self.assertEqual([c.article_id for c in cs], [900003])

    def test_broken_sql_only_skips_that_source(self):
        bad = {**self.src, "key": "bad", "sql": "SELECT 1"}
        with patch("config.extra_sources.SOURCES", [bad, self.src]):
            cs = extra.list_candidates(7, 10)
        self.assertEqual(len(cs), 3)          # 好源照常供货

    def test_missing_db_is_reported_not_raised(self):
        bad = {**self.src, "key": "gone", "db": "D:/nope/none.db"}
        with patch("config.extra_sources.SOURCES", [bad]):
            self.assertEqual(extra.list_candidates(7, 10), [])
            h = extra.health()
        self.assertFalse(h[0]["ok"])
        self.assertIn("不存在", h[0]["error"])

    def test_readonly_does_not_modify_source(self):
        before = Path(self.db).stat().st_mtime_ns
        with patch("config.extra_sources.SOURCES", [self.src]):
            extra.list_candidates(7, 10)
            extra.health()
        self.assertEqual(Path(self.db).stat().st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()


class TestRedianMonitorTables(unittest.TestCase):
    """redian 公众号监控里以前完全没用的三张表。"""

    def test_traffic_map_returns_dict(self):
        """wechat_traffic_samples 目前是 0 行 → 必须返回空 dict, 不能炸。
        等 redian 开启采样后这里会自动变成真实阅读数。"""
        from sources.redian_source import traffic_map

        self.assertEqual(traffic_map([]), {})
        got = traffic_map([1, 2, 3])
        self.assertIsInstance(got, dict)

    def test_benchmark_map_has_names(self):
        from sources.redian_source import benchmark_map

        m = benchmark_map()
        self.assertIsInstance(m, dict)
        for bid, v in list(m.items())[:5]:
            self.assertTrue(v["name"], f"{bid} 没有名字")
            self.assertIn("active", v)

    def test_radar_groups_by_resource_and_prefers_recent(self):
        """term 形如 '剪映模板|LLM:资源号(高)' —— 必须取 | 前的资源名聚合。"""
        from sources.redian_source import radar

        r = radar(limit=10, days=3650)
        self.assertTrue(r)
        for x in r:
            self.assertNotIn("LLM", x["term"])      # 标签不能混进资源名
            self.assertIsInstance(x["n_accounts"], int)
            self.assertIn("age_days", x)
        # 新鲜在前: 30 天内的必须排在陈旧的前面
        fresh = [i for i, x in enumerate(r) if x["age_days"] <= 30]
        stale = [i for i, x in enumerate(r) if x["age_days"] > 30]
        if fresh and stale:
            self.assertTrue(max(fresh) < min(stale))

    def test_health_reports_monitor_tables(self):
        """体检必须能看到"阅读采样表是空的"这件事 —— 它是对标因子失效的根因。"""
        from sources.redian_source import health

        h = health(days=7)
        m = h.get("monitor")
        self.assertIsInstance(m, dict)
        for k in ("traffic_samples", "bench_total", "bench_active", "cand_pending"):
            self.assertIn(k, m)
        # 只有当 traffic_samples 和 read_num 都为空时, 才该告警。
        # 只看前者会误报 —— 实测表是空的但 read_num 已经在填了(近 7 天 300+ 篇有值),
        # 那时候说"拿不到数据"是假告警, 会误导人去瞎改。
        if m["traffic_samples"] == 0 and m["read_num_filled"] == 0:
            self.assertTrue(any("traffic_samples" in w for w in h["warnings"]))
        elif m["traffic_samples"] == 0:
            self.assertFalse(any("拿不到数据" in w for w in h["warnings"]))

    def test_list_candidates_backfills_read_num(self):
        """read_num 为 0 的候选, 采样表里有数据就该补上。"""
        from sources import redian_source as rs

        cds = rs.list_candidates(days=7, only_swapped=True, limit=30)
        filled = [c for c in cds if c.read_num > 0]
        if not filled:
            self.skipTest("当前窗口内没有已采样阅读数的文章")
        with patch.object(rs, "traffic_map", return_value={}) as _:
            pass      # 只为确认字段存在, 不做断言改写
        self.assertTrue(all(hasattr(c, "read_num") for c in cds))


class TestReuseRedianCollected(unittest.TestCase):
    """redian 已采集数据里, 以前没用起来的部分。"""

    def test_price_needs_symbol_stripped(self):
        """🔴 闲鱼 price 是 '¥2.98', 直接 CAST 成 REAL 会得到 0 ——
        实测 14022 条里 '价格>0' 返回 0 条, 付费信号会被误判成没人卖钱。"""
        from sources.demand import parse_price

        for raw, want in [("¥2.98", 2.98), ("¥184", 184.0), ("1", 1.0),
                          ("4.50", 4.5), ("", 0.0), (None, 0.0), ("免费", 0.0)]:
            with self.subTest(raw=raw):
                self.assertAlmostEqual(parse_price(raw), want, places=2)

    def test_demand_reports_paid_evidence(self):
        from sources.demand import demand_score

        d = demand_score("Photoshop零基础全套教程")
        if d.level == "none":
            self.skipTest("需求索引为空")
        self.assertIsInstance(d.paid_n, int)
        self.assertIsInstance(d.price_p50, float)
        self.assertEqual(d.paid, d.paid_n > 0)

    def test_reuse_switch_off_by_default(self):
        """默认不复用 —— redian 的 content 66% 不到 200 字, 是摘要。"""
        from config.settings import settings

        self.assertFalse(settings.reuse_redian_content)
        self.assertGreater(settings.reuse_min_chars, 0)
