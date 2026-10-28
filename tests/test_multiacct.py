"""多账号隔离专项测试 —— 验证"每个号是独立的"

运行: python -m unittest discover -s tests -v

光有 account_id 字段不算实现。真正的判据是：A 号做过的事，不能悄悄影响 B 号。
这里逐条钉住五个维度：
    进度(哪些篇已出稿) / 配额(今天推进几篇) / 养号节奏 / 养号方向池 / 决策流水
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings  # noqa: E402
from core import accounts, db  # noqa: E402
from pipeline import dedup, nurture  # noqa: E402

A, B = 1, 2


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gzh_multi_"))
        self._db = settings.db_path
        self._out = settings.output_dir
        self._pap = settings.per_account_progress
        settings.db_path = str(self.tmp / "t.db")
        settings.output_dir = str(self.tmp / "outputs")
        settings.per_account_progress = True
        (self.tmp / "outputs").mkdir(parents=True, exist_ok=True)
        dedup.clear_cache()

    def tearDown(self) -> None:
        settings.db_path = self._db
        settings.output_dir = self._out
        settings.per_account_progress = self._pap
        dedup.clear_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self, aid: int, account_id: int, status: str = "rewritten",
             kind: str = "resource", title: str = "", text: str = "",
             variant: int = 1, when: float | None = None):
        p = self.tmp / "outputs" / f"{account_id}_{aid}_{variant}.md"
        p.write_text(text or f"账号{account_id} 的第 {aid} 篇稿子，正文用于去重比对。", encoding="utf-8")
        t = db.Task(article_id=aid, variant_no=variant, account_id=account_id, kind=kind,
                    new_title=title or f"稿子 {aid}", src_title=title or f"稿子 {aid}",
                    md_path=str(p), status=status)
        db.upsert_task(t)
        if when is not None:
            with db.session() as c:
                c.execute("UPDATE rewrite_tasks SET updated_at=? WHERE id=?", (when, t.id))
        return t


class TestProgress(_Base):
    def test_progress_is_per_account(self):
        """A 号发过的资源，B 号还能发（默认 PER_ACCOUNT_PROGRESS=1）"""
        self.seed(1001, A)
        self.assertEqual(db.processed_ids(A), {1001})
        self.assertEqual(db.processed_ids(B), set())
        self.assertEqual(db.processed_ids(), {1001})        # None = 全局视角

    def test_attempted_counts_dup_per_account(self):
        self.seed(1002, A, status="dup")
        self.assertEqual(db.attempted_ids(A), {1002})
        self.assertEqual(db.processed_ids(A), set())        # aux: dup 不算已出稿
        self.assertEqual(db.attempted_ids(B), set())        # B 号不受牵连

    def test_global_mode_falls_back(self):
        """PER_ACCOUNT_PROGRESS=0 时退回全局唯一进度（一稿只发一次的用法）"""
        settings.per_account_progress = False
        self.seed(1003, A)
        acct = A if settings.per_account_progress else None
        self.assertEqual(db.processed_ids(acct), {1003})
        self.assertIn(1003, db.attempted_ids(None))


class TestQuota(_Base):
    def test_quota_is_per_account(self):
        for i in range(3):
            self.seed(2000 + i, A)
        self.assertEqual(db.advanced_today(A), 3)
        self.assertEqual(db.advanced_today(B), 0)           # A 号吃满配额不连累 B 号
        self.assertEqual(db.advanced_today(), 3)            # 全局口径仍可查

    def test_drafted_today_is_per_account(self):
        self.seed(2100, A, status="drafted")
        self.seed(2101, B, status="drafted")
        self.assertEqual(db.drafted_today(A), 1)
        self.assertEqual(db.drafted_today(B), 1)
        self.assertEqual(db.drafted_today(), 2)

    def test_yesterday_does_not_count(self):
        self.seed(2200, A, when=time.time() - 2 * 86400)
        self.assertEqual(db.advanced_today(A), 0)


class TestNurturePerAccount(_Base):
    def test_each_account_has_own_rhythm(self):
        self.seed(-1, A, kind="nurture", when=time.time())   # A 号今天出过
        st_a = nurture.status(A)
        st_b = nurture.status(B)
        self.assertFalse(st_a["due"])
        self.assertTrue(st_b["due"])                        # B 号不该被 A 号拖住
        self.assertEqual(st_a["count"], 1)
        self.assertEqual(st_b["count"], 0)

    def test_history_is_per_account(self):
        self.seed(-1, A, kind="nurture")
        self.seed(-2, B, kind="nurture")
        self.assertEqual([r["article_id"] for r in db.nurture_tasks(10, account_id=A)], [-1])
        self.assertEqual([r["article_id"] for r in db.nurture_tasks(10, account_id=B)], [-2])
        self.assertEqual(len(db.nurture_tasks(10)), 2)

    def test_direction_pool_is_per_account(self):
        """A 号用掉的立意，B 号还能用 —— 两个号是两个独立的人"""
        self.seed(-1, A, kind="nurture", title="把一件很小的事坚持做下去，会悄悄改变一个人")
        used_a = nurture._used_directions(A)
        used_b = nurture._used_directions(B)
        self.assertIn("把一件很小的事坚持做下去，会悄悄改变一个人", used_a)
        self.assertEqual(used_b, set())

    def test_generate_respects_account_rhythm(self):
        """A 号还没到期 → 只给 B 号出；A 号那次直接返回空，不浪费一次 LLM 调用"""
        self.seed(-1, A, kind="nurture", when=time.time())
        calls = {"n": 0}

        def _fake_llm(*_a, **_kw):
            calls["n"] += 1
            return ('{"title":"菜市场的清早","digest":"一段小事","sections":'
                    '[{"type":"paragraph","text":"五点半的菜市场，灯还没全亮。摊主把青菜一把把码齐。"}]}',
                    "fake", 10)

        import json as _json
        from unittest import mock

        with mock.patch.object(nurture, "call_llm", _fake_llm):
            self.assertEqual(nurture.generate(account_id=A), [])   # A 号没到期
            out_b = nurture.generate(account_id=B)                 # B 号该出
        self.assertEqual(len(out_b), 1)
        self.assertEqual(out_b[0].task.account_id, B)
        self.assertEqual(calls["n"], 1)                            # 只调了一次模型
        self.assertTrue(_json.dumps(out_b[0].task.new_title))


class TestDecisionsPerAccount(_Base):
    def test_decision_rows_are_tagged_and_filterable(self):
        db.save_decision({"article_id": 3001, "account_id": A, "title": "给 A 看的", "action": "publish"})
        db.save_decision({"article_id": 3002, "account_id": B, "title": "给 B 看的", "action": "hold"})
        rows_a = db.recent_decisions(limit=50, account_id=A)
        rows_b = db.recent_decisions(limit=50, account_id=B)
        self.assertEqual([r["article_id"] for r in rows_a], [3001])
        self.assertEqual([r["article_id"] for r in rows_b], [3002])
        self.assertEqual(db.decision_summary(24, account_id=A)["total"], 1)
        self.assertEqual(db.decision_summary(24)["total"], 2)

    def test_old_rows_default_to_zero(self):
        """老库补列后历史记录按账号 0 解释，不该消失"""
        db.save_decision({"article_id": 3003, "title": "历史决策", "action": "skip"})
        self.assertEqual(len(db.recent_decisions(limit=50, account_id=0)), 1)


class TestOwnTitlesAndCooldown(_Base):
    def test_own_titles_per_account(self):
        self.seed(4001, A, title="A 号的类目")
        self.seed(4002, B, title="B 号的类目")
        self.assertEqual(db.own_titles(account_id=A), ["A 号的类目"])
        self.assertEqual(db.own_titles(account_id=B), ["B 号的类目"])
        self.assertEqual(len(db.own_titles()), 2)

    def test_history_articles_per_account(self):
        self.seed(4101, A)
        self.seed(4102, B)
        self.assertEqual([x[0] for x in db.history_articles(30, account_id=A)], [4101])
        self.assertEqual(len(db.history_articles(30)), 2)


class TestAccountStats(_Base):
    def test_counts_do_not_mix(self):
        self.seed(5001, A, status="rewritten")
        self.seed(5002, A, status="drafted")
        self.seed(5003, B, status="drafted")
        a = db.account_stats(A)
        b = db.account_stats(B)
        self.assertEqual((a["rewritten"], a["drafted"]), (1, 1))
        self.assertEqual((b["rewritten"], b["drafted"]), (0, 1))

    def test_list_tasks_filter(self):
        self.seed(5101, A)
        self.seed(5102, B)
        self.assertEqual([r["article_id"] for r in db.list_tasks(50, account_id=A)], [5101])
        self.assertEqual(len(db.list_tasks(50)), 2)


class TestAccountResolution(_Base):
    def test_two_accounts_are_resolved_independently(self):
        a1 = accounts.add("一号", "wxid001", "sec001")
        a2 = accounts.add("二号", "wxid002", "sec002")
        self.assertEqual(accounts.resolve(a1).name, "一号")
        self.assertEqual(accounts.resolve(a2).name, "二号")
        # token 缓存文件必须分开
        from publishers import wechat_draft as wd

        self.assertNotEqual(wd._token_file(accounts.get(a1)), wd._token_file(accounts.get(a2)))
        self.assertNotEqual(wd._material_file(accounts.get(a1)), wd._material_file(accounts.get(a2)))


if __name__ == "__main__":
    unittest.main()
