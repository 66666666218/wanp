"""外部请求计量 + 草稿箱容量防护

这两块直接对应"会不会把额度吃掉"和"投到一半被拒"两个真实风险,
逻辑简单但一旦错了很难从现象反推, 所以单独立一组测试。
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import metrics


class TestMetrics(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp()) / "metrics.json"
        metrics.configure(path=self._tmp, enabled=True)
        metrics.reset()

    def tearDown(self):
        metrics.configure(enabled=False)
        metrics.reset()
        import shutil
        shutil.rmtree(self._tmp.parent, ignore_errors=True)

    def test_counts_by_kind(self):
        metrics.bump("fetch")
        metrics.bump("fetch")
        metrics.bump("wx_api")
        metrics.hit("fetch", 5)
        snap = metrics.snapshot()
        by = {i["key"]: i for i in snap["items"]}
        self.assertEqual(by["fetch"]["call"], 2)
        self.assertEqual(by["fetch"]["cache"], 5)
        self.assertEqual(by["wx_api"]["call"], 1)
        self.assertEqual(snap["totals"]["call"], 3)
        self.assertEqual(snap["totals"]["cache"], 5)

    def test_fail_is_separate_from_call(self):
        """失败也是一次真实发出的请求 —— 算额度时不能漏。"""
        metrics.bump("fetch", ok=False)
        snap = metrics.snapshot()
        fetch = next(i for i in snap["items"] if i["key"] == "fetch")
        self.assertEqual(fetch["call"], 1)
        self.assertEqual(fetch["fail"], 1)

    def test_persist_across_reload(self):
        metrics.bump("llm", 3)
        metrics.configure(path=self._tmp, enabled=True)   # 丢内存缓存, 强制重读
        snap = metrics.snapshot()
        llm = next(i for i in snap["items"] if i["key"] == "llm")
        self.assertEqual(llm["call"], 3)

    def test_disabled_writes_nothing(self):
        metrics.configure(enabled=False)
        metrics.bump("fetch", 9)
        metrics.configure(enabled=True)
        snap = metrics.snapshot()
        self.assertEqual(snap["totals"]["call"], 0)

    def test_snapshot_covers_all_kinds(self):
        """前端按 key 取文案, 少一个就少一张卡。"""
        keys = {i["key"] for i in metrics.snapshot()["items"]}
        self.assertEqual(keys, {"fetch", "image", "wx_api", "llm"})

    def test_sees_writes_from_other_processes(self):
        """Web 服务 / CLI / cron 是三份进程, 计数必须是同一份。

        ★ 曾经把计数缓存在进程内存里且不失效, 结果网页只看得到"这个进程自己"
          发过几次, CLI 洗稿的几十次抓取全是隐形的。
        """
        import json
        import os

        metrics.bump("fetch")
        self.assertEqual(metrics.snapshot()["totals"]["call"], 1)

        # 模拟另一个进程往同一个文件里加数
        d = json.loads(self._tmp.read_text(encoding="utf-8"))
        day = metrics.snapshot()["date"]
        d["days"][day]["fetch"]["call"] += 7
        self._tmp.write_text(json.dumps(d), encoding="utf-8")
        st = self._tmp.stat()
        os.utime(self._tmp, (st.st_atime, st.st_mtime + 1))   # 确保 mtime 一定变了

        self.assertEqual(metrics.snapshot()["totals"]["call"], 8)


class TestDraftBoxLimit(unittest.TestCase):
    """草稿箱 100 条是公众号的硬上限, 满了 draft/add 会被拒且报错难懂。"""

    def setUp(self):
        from publishers import wechat_draft

        self.wd = wechat_draft
        self._tmp = Path(tempfile.mkdtemp())
        self._orig_mat = wechat_draft.MATERIAL_CACHE
        wechat_draft.MATERIAL_CACHE = self._tmp / "mat.json"
        wechat_draft._TOTAL_CACHE.update({"acct": -1.0, "n": -1.0, "t": 0.0})
        self.calls: list[str] = []

        # 这里验的是"草稿箱满了会不会白投一次", 前提是账号已配好
        from core import accounts as _accounts

        self._fake = _accounts.Account(id=0, name="测试号", appid="wxT", appsecret="s", source="env")
        self._orig_req = wechat_draft._acct_required
        wechat_draft._acct_required = lambda account_id=None: self._fake

    def tearDown(self):
        import shutil

        self.wd.MATERIAL_CACHE = self._orig_mat
        self.wd._acct_required = self._orig_req
        self.wd._TOTAL_CACHE.update({"acct": -1.0, "n": -1.0, "t": 0.0})
        shutil.rmtree(self._tmp, ignore_errors=True)

    class FakeResp:
        status_code = 200
        headers = {"content-type": "image/jpeg"}
        content = b"\xff\xd8\xff\xd9"

        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d

        def raise_for_status(self):
            pass

    def _post(self, url, **kw):
        self.calls.append(url)
        if "draft/batchget" in url:
            return self.FakeResp({"total_count": self.boxed, "item": []})
        if "draft/add" in url:
            return self.FakeResp({"media_id": "draft_x"})
        return self.FakeResp({})

    def test_refuses_when_full(self):
        self.boxed = 100
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post):
            with self.assertRaises(self.wd.DraftError) as ctx:
                self.wd.push_draft(title="t", html="<p>x</p>", digest="")
        self.assertIn("草稿箱已满", str(ctx.exception))
        # 关键: 满了就别再浪费一次 draft/add(那一次必然失败)
        self.assertFalse(any("draft/add" in u for u in self.calls))

    def test_pushes_when_room_left(self):
        self.boxed = 3
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post):
            res = self.wd.push_draft(title="t", html="<p>x</p>", digest="")
        self.assertIn("draft/add", " ".join(self.calls))
        self.assertIn("草稿箱 4/100", res.message)

    def test_warns_near_limit(self):
        """90 条开始提醒, 但照常投。"""
        self.boxed = 95
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post):
            res = self.wd.push_draft(title="t", html="<p>x</p>", digest="")
        self.assertIn("草稿箱 96/100", res.message)

    def test_box_size_cached(self):
        """条数缓存 10 分钟, 批量投递时不会每篇都多问一次接口。"""
        self.boxed = 7
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post):
            n1 = self.wd.draft_box_size("tk")
            n2 = self.wd.draft_box_size("tk")
        self.assertEqual(n1, 7)
        self.assertEqual(n2, 7)
        self.assertEqual(sum(1 for u in self.calls if "batchget" in u), 1)


if __name__ == "__main__":
    unittest.main()
