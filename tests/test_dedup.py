"""出稿去重闸测试 —— "生成的草稿不要有相同的"

运行: python -m unittest discover -s tests -v
覆盖: 标题层判重 / 正文层判重 / 排除同篇多版 / 跨账号策略 / 只认已出稿状态
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings  # noqa: E402
from core import db  # noqa: E402
from pipeline import dedup  # noqa: E402

TEXT_A = ("这份PPT模板合集整理了1000套高质量模板，涵盖工作总结、项目汇报、毕业答辩、"
          "产品发布等常见场景，全部支持在线编辑和一键替换文字图表，下载后解压即可使用。")
# 和 A 高度重合(只换了几处词) —— 应该判重
TEXT_A2 = ("这份PPT模板合集整理了1000套高质量模板，涵盖工作总结、项目汇报、毕业答辩、"
           "产品发布等常见场景，全部支持在线编辑和一键替换文字图表，下载后解压就能直接用。")
TEXT_B = ("今天中午去吃牛肉面，汤头熬得很浓，老板说每天早上五点就开始炖。"
          "吃完顺着河边走了两站路，风有点凉，但心里挺安静。")


class _Base(unittest.TestCase):
    """每个用例一套独立 DB + 输出目录，绝不碰用户真实数据。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gzh_dedup_"))
        self._db = settings.db_path
        self._out = settings.output_dir
        settings.db_path = str(self.tmp / "t.db")
        settings.output_dir = str(self.tmp / "outputs")
        (self.tmp / "outputs").mkdir(parents=True, exist_ok=True)
        dedup.clear_cache()

    def tearDown(self) -> None:
        settings.db_path = self._db
        settings.output_dir = self._out
        dedup.clear_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, aid: int, text: str, title: str = "", status: str = "rewritten",
             account_id: int = 0, variant: int = 1, kind: str = "resource"):
        p = self.tmp / "outputs" / f"{aid}_{variant}.md"
        p.write_text(text, encoding="utf-8")
        t = db.Task(article_id=aid, variant_no=variant, account_id=account_id, kind=kind,
                    new_title=title, src_title=title, md_path=str(p), status=status)
        db.upsert_task(t)
        return t


class TestDedup(_Base):
    def test_empty_history_passes(self):
        self.assertIsNone(dedup.find(TEXT_A, "任意标题"))

    def test_same_title_blocks_before_reading_files(self):
        """标题归一后一致 → 直接判重，不必读正文"""
        self.make(101, TEXT_B, title="2024 最全 PPT 模板合集！")
        hit = dedup.find("完全不相干的一段话。", "2024最全PPT模板合集")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.reason, "title")
        self.assertEqual(hit.article_id, 101)

    def test_copy_body_blocks(self):
        self.make(102, TEXT_A, title="甲标题")
        hit = dedup.find(TEXT_A2, "乙标题")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.reason, "text")
        self.assertGreaterEqual(hit.jaccard, dedup.JACCARD_TH)
        self.assertIn("撞车", hit.note())

    def test_unrelated_passes(self):
        self.make(103, TEXT_A, title="甲标题")
        self.assertIsNone(dedup.find(TEXT_B, "乙标题"))

    def test_same_article_versions_not_deduped(self):
        """同一篇的多版是正常行为，不能自己拦自己"""
        self.make(104, TEXT_A, title="同一篇", variant=1)
        self.assertIsNone(dedup.find(TEXT_A, "同一篇", exclude_article_id=104,
                                     account_id=0))

    def test_exclude_task_id(self):
        t = self.make(105, TEXT_A, title="同一篇")
        self.assertIsNone(dedup.find(TEXT_A, "另一标题", exclude_task_id=t.id))

    def test_only_finished_states_count(self):
        """失败/作废的稿子不该拦住新稿"""
        self.make(106, TEXT_A, title="甲", status="failed")
        self.make(107, TEXT_A, title="乙", status="dup")
        self.assertIsNone(dedup.find(TEXT_A, "丙"))

    def test_cross_account_default_blocks(self):
        """默认跨账号：A 号发过的稿，B 号也不能发一模一样"""
        self.make(108, TEXT_A, title="甲", account_id=1)
        hit = dedup.find(TEXT_A, "乙", account_id=2)
        self.assertIsNotNone(hit)

    def test_same_account_only_opt_in(self):
        """cross_account=False 时，别的号的历史不参与比对"""
        self.make(109, TEXT_A, title="甲", account_id=1)
        self.assertIsNone(dedup.find(TEXT_A, "乙", account_id=2, cross_account=False))
        self.assertIsNotNone(dedup.find(TEXT_A, "乙", account_id=1, cross_account=False))

    def test_missing_md_file_is_not_crash(self):
        t = self.make(110, TEXT_A, title="甲")
        Path(t.md_path).unlink()
        dedup.clear_cache()
        self.assertIsNone(dedup.find(TEXT_A2, "乙"))

    def test_nurture_history_counts_too(self):
        """养号稿也是自己发过的内容，资源稿不能抄它"""
        self.make(-1, TEXT_A, title="甲", kind="nurture")
        hit = dedup.find(TEXT_A2, "乙")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.kind, "nurture")

    def test_empty_text_no_crash(self):
        self.make(111, TEXT_A, title="甲")
        self.assertIsNone(dedup.find("", ""))


class TestCrossAccountSameArticle(_Base):
    """同一篇铺多个号时，跨号的成稿必须互相看得见。

    ★ 回归 2026-11-17: `exclude_article_id` 是把"同一个 article 的全部记录"
      排除掉，本意只是放行**同一个号**的多版。结果一个爆款铺 13 个号时，
      号9 生成时看不见号8 的稿，当天 27 对成稿标题归一后完全相同
      （「lovei测试链接入口直达，手机打开就能测（附链接）」被 4 个号用掉）。
    """

    def test_same_article_other_account_still_dedups(self):
        self.make(301, TEXT_A, title="甲标题", account_id=1)
        hit = dedup.find(TEXT_A, "甲标题", exclude_article_id=301, account_id=2)
        self.assertIsNotNone(hit, "同一篇在别的号上必须参与比对, 否则跨号标题会撞车")
        self.assertEqual(hit.article_id, 301)

    def test_same_article_same_account_excluded(self):
        """同一号自己的多版仍然放行（否则第 2 版必被自己第 1 版拦下）。"""
        self.make(302, TEXT_A, title="甲标题", account_id=1, variant=1)
        self.assertIsNone(dedup.find(TEXT_A, "甲标题", exclude_article_id=302,
                                    account_id=1))

    def test_unknown_account_keeps_old_behaviour(self):
        """没传 account_id 的老调用方（写测试/工具）退回全排除，避免一刀切报错。"""
        self.make(303, TEXT_A, title="甲标题", account_id=1)
        self.assertIsNone(dedup.find(TEXT_A, "", exclude_article_id=303,
                                    title_sim=0))


class TestTitleNearDuplicate(_Base):
    """跨号标题近似判重 —— 27 对完全一致的标题靠它兜住。"""

    def test_near_identical_title_blocked(self):
        """差一两个字（归一后不相等）也要拦 —— 实测号9/号10 就是这种。"""
        self.make(401, TEXT_B, title="lovei测试链接入口直达，手机打开就能测（附链接）",
                  account_id=1)
        hit = dedup.find("另一段完全不相干的正文。",
                         "lovei测试链接入口直达，手机打开就能测一下（附链接）",
                         account_id=2, exclude_article_id=402)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.reason, "title_near")
        self.assertIn("几乎相同", hit.note())

    def test_really_different_title_passes(self):
        self.make(402, TEXT_B, title="lovei测试链接入口直达，测完记得核对这几项",
                  account_id=1)
        self.assertIsNone(dedup.find("另一段完全不相干的正文。",
                                    "番茄牛腩家常做法，炖够时间才好吃",
                                    account_id=2))

    def test_same_resource_but_rewritten_title_passes(self):
        """真正改写过的标题（实测 <0.5）不能被误伤 —— 那就等于不许铺多号了。"""
        self.make(403, TEXT_B, title="lovei测试链接入口直达，手机打开就能测（附链接）",
                  account_id=1)
        self.assertIsNone(dedup.find("另一段完全不相干的正文。",
                                    "lovei测试入口在这，手机点开直接测",
                                    account_id=2))

    def test_threshold_zero_disables_near_check(self):
        self.make(404, TEXT_B, title="lovei测试链接入口直达，手机打开就能测（附链接）",
                  account_id=1)
        self.assertIsNone(dedup.find("另一段完全不相干的正文。",
                                    "lovei测试链接入口直达，手机打开就能测一下（附链接）",
                                    account_id=2, title_sim=0))

    def test_exact_title_still_blocked_when_near_disabled(self):
        self.make(405, TEXT_B, title="lovei测试链接入口直达，手机打开就能测",
                  account_id=1)
        hit = dedup.find("另一段完全不相干的正文。",
                         "lovei测试链接入口直达，手机打开就能测！",
                         account_id=2, title_sim=0)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.reason, "title")


class TestAttemptedIds(_Base):
    """撞车作废的稿子不能再被自动流程当"没处理过" —— 否则 cron 每小时重洗一次烧 token。"""

    def test_dup_counts_as_attempted_only(self):
        self.make(201, TEXT_A, title="甲", status="rewritten")
        self.make(202, TEXT_A, title="乙", status="dup")
        self.make(203, TEXT_A, title="丙", status="failed")
        self.assertEqual(db.processed_ids(), {201})
        self.assertEqual(db.attempted_ids(), {201, 202})   # failed 不算(它可能连稿都没出)

    def test_content_redline_failure_is_globally_blocked(self):
        """内容红线失败要全局拉黑, 否则 5 个号会轮流重洗同一篇。"""
        self.make(205, TEXT_A, title="丁", status="failed")
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET error='成稿标题仍命中内容红线: xxx' "
                      "WHERE article_id=205")
        self.assertIn(205, db.content_blocked_ids())
        self.assertNotIn(205, db.attempted_ids())   # failed 的老语义不变

    def test_candidates_page_still_sees_dup(self):
        """候选页用 processed_ids，所以撞车过的篇还会列出来 —— 人工可以手动重跑"""
        self.make(204, TEXT_A, title="甲", status="dup")
        self.assertNotIn(204, db.processed_ids())


class TestSameResourceHistory(_Base):
    def test_excludes_current_account(self):
        """同资源多号分发时, 只把"别的号"的标题给模型看。"""
        self.make(301, TEXT_A, title="甲", account_id=1)
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET res_key='rk1' WHERE article_id=301")
            c.commit()
        self.assertEqual(len(db.same_resource_history("rk1", "", exclude_account=2)), 1)
        self.assertEqual(db.same_resource_history("rk1", "", exclude_account=1), [])


if __name__ == "__main__":
    unittest.main()
