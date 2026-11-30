"""养号稿测试 —— 纯原创、不带链接、按周期出稿

运行: python -m unittest discover -s tests -v

★ 全程不打真实 LLM: `call_llm` 被换成本地假实现，测的是
  "生成后的三道闸（禁项 / 去重 / 合规）与频控" 这一层逻辑。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings  # noqa: E402
from core import db  # noqa: E402
from pipeline import dedup, nurture  # noqa: E402

CLEAN_BODY = ("楼下的修鞋摊摆了十九年。师傅姓陈，手上全是黑胶印。"
              "他修鞋前会先把鞋里外擦一遍，说这样才看得清哪里真的坏了。"
              "有次我问他一双鞋能修几回，他抬头想了想，说，只要你还愿意穿，就能一直修。")


def _payload(title: str, body: str) -> str:
    return json.dumps({
        "title": title,
        "digest": "一件小事，写了十九年。",
        "sections": [{"type": "paragraph", "text": body}],
    }, ensure_ascii=False)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gzh_nurture_"))
        self._db = settings.db_path
        self._out = settings.output_dir
        self._enabled = settings.nurture_enabled
        self._interval = settings.nurture_interval_days
        settings.db_path = str(self.tmp / "t.db")
        settings.output_dir = str(self.tmp / "outputs")
        settings.nurture_enabled = True
        settings.nurture_interval_days = 3
        (self.tmp / "outputs").mkdir(parents=True, exist_ok=True)
        dedup.clear_cache()

    def tearDown(self) -> None:
        settings.db_path = self._db
        settings.output_dir = self._out
        settings.nurture_enabled = self._enabled
        settings.nurture_interval_days = self._interval
        dedup.clear_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_llm(self, *texts: str):
        """按顺序返回给定内容，用完后循环。"""
        seq = list(texts) or [_payload("一篇正常的随笔", CLEAN_BODY)]
        box = {"i": 0}

        def _call(*_a, **_kw):
            raw = seq[min(box["i"], len(seq) - 1)]
            box["i"] += 1
            return raw, "fake-model", 321

        return _call

    def seed_nurture(self, text: str = CLEAN_BODY, when: float | None = None) -> None:
        p = self.tmp / "outputs" / "seed.md"
        p.write_text(text, encoding="utf-8")
        t = db.Task(article_id=-1, variant_no=1, kind="nurture", md_path=str(p),
                    new_title="旧的养号稿", src_title="立意", status="rewritten")
        db.upsert_task(t)
        if when is not None:
            with db.session() as c:
                c.execute("UPDATE rewrite_tasks SET updated_at=? WHERE id=?", (when, t.id))


class TestCheckClean(_Base):
    def test_clean_prose_passes(self):
        self.assertEqual(nurture.check_clean(CLEAN_BODY), [])

    def test_url_blocked(self):
        self.assertIn("网址", nurture.check_clean("详见 https://example.com/x"))

    def test_pan_keyword_blocked(self):
        hits = nurture.check_clean("正文最后附上资源包，提取码 8888")
        self.assertIn("资源/下载类字眼", hits)

    def test_pan_domain_blocked(self):
        self.assertIn("网盘域名", nurture.check_clean("链接在 pan.quark.cn/s/abcd"))

    def test_contact_blocked(self):
        self.assertIn("引导加好友", nurture.check_clean("需要的加我微信"))
        self.assertIn("手机号", nurture.check_clean("电话 13812345678"))
        self.assertIn("邮箱", nurture.check_clean("邮箱 abc@qq.com"))

    def test_keyword_reply_blocked(self):
        self.assertIn("关键词回复导流", nurture.check_clean("关注后回复「模板」领取"))


class TestStatus(_Base):
    def test_never_generated_is_due(self):
        st = nurture.status()
        self.assertTrue(st["due"])
        self.assertEqual(st["count"], 0)
        self.assertEqual(st["interval_days"], 3)
        self.assertEqual(st["next_text"], "随时可出")
        self.assertGreaterEqual(st["directions"], 20)

    def test_generated_today_not_due(self):
        self.seed_nurture(when=time.time())
        st = nurture.status()
        self.assertFalse(st["due"])
        self.assertGreaterEqual(st["days_left"], 1)
        self.assertEqual(st["count"], 1)

    def test_interval_respected(self):
        self.seed_nurture(when=time.time() - 4 * 86400)
        self.assertTrue(nurture.status()["due"])

    def test_interval_setting_taken(self):
        settings.nurture_interval_days = 7
        self.assertEqual(nurture.status()["interval_days"], 7)


class TestGenerate(_Base):
    def test_not_due_returns_empty(self):
        self.seed_nurture(when=time.time())
        with mock.patch.object(nurture, "call_llm", self.fake_llm()):
            self.assertEqual(nurture.generate(), [])

    def test_disabled_returns_empty(self):
        settings.nurture_enabled = False
        with mock.patch.object(nurture, "call_llm", self.fake_llm()):
            self.assertEqual(nurture.generate(), [])

    def test_happy_path(self):
        with mock.patch.object(nurture, "call_llm",
                               self.fake_llm(_payload("修鞋摊的十九年", CLEAN_BODY))):
            out = nurture.generate()
        self.assertEqual(len(out), 1)
        t = out[0].task
        self.assertIsNotNone(t)
        self.assertEqual(t.kind, "nurture")
        self.assertEqual(t.status, "rewritten")
        self.assertLess(t.article_id, 0)          # 负数 id，不与 redian 正数冲突
        self.assertEqual(t.orig_score, 100)       # 无源文
        self.assertEqual(t.orig_level, "safe")
        self.assertEqual(t.direction if hasattr(t, "direction") else out[0].direction,
                         out[0].direction)
        self.assertTrue(Path(t.md_path).exists())
        self.assertTrue(Path(t.html_path).exists())
        # 真正落库了
        self.assertEqual(len(db.nurture_tasks(10)), 1)
        self.assertEqual(db.stats()["nurture"], 1)

    def test_html_has_no_link(self):
        with mock.patch.object(nurture, "call_llm",
                               self.fake_llm(_payload("修鞋摊的十九年", CLEAN_BODY))):
            out = nurture.generate()
        html = Path(out[0].task.html_path).read_text(encoding="utf-8")
        self.assertNotIn("http://", html.replace("http://www.w3.org", ""))  # 只放过命名空间
        self.assertNotIn("pan.", html)

    def test_forbidden_content_retries_then_gives_up(self):
        bad = _payload("免费送模板", "需要的加我微信，回复关键词领取资源包")
        with mock.patch.object(nurture, "call_llm", self.fake_llm(bad)):
            out = nurture.generate(max_tries=3)
        self.assertEqual(out, [])
        self.assertEqual(db.nurture_tasks(10), [])

    def test_retry_switches_direction_until_clean(self):
        """第一次踩红线，第二次干净 → 应当出一篇，而不是整批废掉"""
        bad = _payload("免费送模板", "加我微信领取资源包")
        good = _payload("修鞋摊的十九年", CLEAN_BODY)
        with mock.patch.object(nurture, "call_llm", self.fake_llm(bad, good)):
            out = nurture.generate(max_tries=3)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].task.new_title, "修鞋摊的十九年")

    def test_dedup_against_history(self):
        """和历史稿雷同 → 作废重来；一直雷同就一直不出"""
        self.seed_nurture(text=CLEAN_BODY, when=time.time() - 10 * 86400)
        with mock.patch.object(nurture, "call_llm",
                               self.fake_llm(_payload("别的标题", CLEAN_BODY))):
            out = nurture.generate(max_tries=2)
        self.assertEqual(out, [])
        # 只剩那条 seed
        self.assertEqual(len(db.nurture_tasks(10)), 1)

    def test_custom_direction_hits_content_redline(self):
        """自定方向也要过内容红线：影视/短剧/资料一律不生，且不该白花 LLM 钱"""
        called = []

        def _spy(*a, **kw):
            called.append(1)
            return self.fake_llm(_payload("不该出现", CLEAN_BODY))(*a, **kw)

        with mock.patch.object(nurture, "call_llm", _spy):
            for bad in ("推荐几部好看的短剧", "《夫人另有所谋》第一集解说", "考研真题资料合集"):
                out = nurture.generate(direction=bad, max_tries=2)
                self.assertEqual(out, [], f"方向「{bad}」应当被拦")
        self.assertEqual(called, [], "被拦下的方向不该调用 LLM")
        self.assertEqual(db.nurture_tasks(10), [])

    def test_custom_direction_clean_still_works(self):
        """正常自定方向不能被误拦"""
        with mock.patch.object(nurture, "call_llm",
                               self.fake_llm(_payload("修鞋摊的十九年", CLEAN_BODY))):
            out = nurture.generate(direction="修鞋摊的老手艺")
        self.assertEqual(len(out), 1)

    def test_variants_create_distinct_ids(self):
        a = _payload("修鞋摊的十九年", CLEAN_BODY)
        b = _payload("菜市场的清早", "五点半的菜市场，灯还没全亮。摊主把青菜一把把码齐，水珠还挂在叶子上。"
                                  "有人蹲下来挑豆角，两个人为了五毛钱讲了一会儿，最后都笑了。")
        with mock.patch.object(nurture, "call_llm", self.fake_llm(a, b)):
            out = nurture.generate(variants=2)
        ids = [r.task.article_id for r in out]
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 2)        # 不重复
        self.assertTrue(all(i < 0 for i in ids))

    def test_next_nurture_id_decreases(self):
        self.assertEqual(db.next_nurture_id(), -1)
        self.seed_nurture()
        self.assertEqual(db.next_nurture_id(), -2)

    def test_push_uses_target_account(self):
        sent = {}

        class _FakeRes:
            media_id = "MEDIA123"
            account_id = 7
            account_name = "资源号"
            message = "已投"

        def _fake_push(**kw):
            sent.update(kw)
            return _FakeRes()

        import publishers.dispatch as dsp

        with mock.patch.object(nurture, "call_llm",
                               self.fake_llm(_payload("修鞋摊的十九年", CLEAN_BODY))), \
                mock.patch.object(dsp, "push_draft", _fake_push):
            out = nurture.generate(account_id=7, push=True)

        self.assertEqual(out[0].task.status, "drafted")
        self.assertEqual(out[0].task.account_id, 7)
        self.assertEqual(sent["account_id"], 7)
        # ★ 养号稿是"零链接"稿 ⇒ 传**空名单**而不是 None:
        #   my_links=None 会让 audit_links 直接 return, 整个链接审计被跳过 ——
        #   这条路径上混进别人的网盘链也照样投进草稿箱。
        #   空名单 = 我方链接一个都没有 ⇒ 正文里任何盘链都判他人 ⇒ 拒绝投放。
        self.assertEqual(sent["my_links"], [])

    def test_push_failure_marks_failed_not_crash(self):
        import publishers.dispatch as dsp

        def _boom(**_kw):
            raise RuntimeError("草稿箱已满")

        with mock.patch.object(nurture, "call_llm",
                               self.fake_llm(_payload("修鞋摊的十九年", CLEAN_BODY))), \
                mock.patch.object(dsp, "push_draft", _boom):
            out = nurture.generate(push=True)
        self.assertEqual(out[0].task.status, "failed")
        self.assertIn("草稿箱已满", out[0].task.error)


class _FakeRes:
    def __init__(self, media_id: str = "MEDIA123", account_id: int = 7):
        self.media_id = media_id
        self.account_id = account_id
        self.account_name = "资源号"
        self.message = "已投"


class TestPushBacklog(_Base):
    """养号稿积压的**慢投**: 一次投太多会被风控, 所以按每日额度慢慢来。

    用户口径(2026-11-30): 先发完带链接的, 再每天投一篇养号稿。
    """

    def setUp(self) -> None:
        super().setUp()
        self._quota = settings.nurture_push_per_day
        settings.nurture_push_per_day = 1

    def tearDown(self) -> None:
        settings.nurture_push_per_day = self._quota
        super().tearDown()

    def _seed(self, n: int, account_id: int = 7, base: float | None = None) -> list[int]:
        """塞 n 篇待投养号稿, 时间从早到晚(早的 id 在列表前面)。"""
        base = base or (time.time() - 10 * 86400)
        ids = []
        for i in range(n):
            p = self.tmp / "outputs" / f"n{account_id}_{i}.html"
            p.write_text(CLEAN_BODY, encoding="utf-8")
            # ★ article_id 按号错开: upsert 的唯一键是 (article_id, variant_no),
            #   两号用同一组 id 会互相覆盖(测试里踩过)。
            t = db.Task(article_id=-100 - account_id * 50 - i, variant_no=1,
                        account_id=account_id, kind="nurture",
                        new_title=f"老稿{i}", src_title=f"立意{i}",
                        html_path=str(p), status="rewritten")
            db.upsert_task(t)
            with db.session() as c:
                c.execute("UPDATE rewrite_tasks SET created_at=?, updated_at=? WHERE id=?",
                          (base + i * 3600, base + i * 3600, t.id))
            ids.append(t.id)
        return ids

    def test_quota_one_per_day(self):
        ids = self._seed(3)
        sent = []

        def _fake_push(**kw):
            sent.append(kw)
            return _FakeRes(media_id=f"M{len(sent)}", account_id=7)

        import publishers.dispatch as dsp

        with mock.patch.object(dsp, "push_draft", _fake_push):
            out = nurture.push_backlog(7)
        self.assertEqual(len(out), 1)
        self.assertEqual(sent[0]["account_id"], 7)
        self.assertEqual(sent[0]["my_links"], [])       # 零链接稿传空名单
        # 最先投的是最早那篇(ids[0])
        self.assertEqual(int(db.nurture_backlog(7, limit=1)[0]["id"]), ids[1])
        # 投过的那篇变成 drafted, 其余仍是 rewritten
        with db.session() as c:
            st = [r[0] for r in c.execute(
                "SELECT status FROM rewrite_tasks WHERE kind='nurture' ORDER BY id")]
        self.assertEqual(st, ["drafted", "rewritten", "rewritten"])

    def test_quota_used_today_blocks_second(self):
        self._seed(2)
        import publishers.dispatch as dsp

        with mock.patch.object(dsp, "push_draft", lambda **kw: _FakeRes()):
            nurture.push_backlog(7)
            again = nurture.push_backlog(7)
        self.assertEqual(again, [], "当天额度用完不能再投")

    def test_oldest_first(self):
        self._seed(3)
        settings.nurture_push_per_day = 2
        seen = []

        def _fake_push(**kw):
            seen.append(kw["title"])
            return _FakeRes(media_id=f"M{len(seen)}")

        import publishers.dispatch as dsp

        with mock.patch.object(dsp, "push_draft", _fake_push):
            out = nurture.push_backlog(7)

        self.assertEqual([r.new_title for r in out], ["老稿0", "老稿1"])
        self.assertEqual(seen, ["老稿0", "老稿1"])

    def test_quota_zero_disables(self):
        self._seed(1)
        settings.nurture_push_per_day = 0
        import publishers.dispatch as dsp

        pushed = []
        with mock.patch.object(dsp, "push_draft", lambda **kw: pushed.append(kw)):
            self.assertEqual(nurture.push_backlog(7), [])
        self.assertEqual(pushed, [])

    def test_force_ignores_today_usage_but_not_cap(self):
        """force 只免"今天已投过"的扣减; 每日上限仍然在 —— 那是风控口径本身。"""
        self._seed(3)
        import publishers.dispatch as dsp

        with mock.patch.object(dsp, "push_draft", lambda **kw: _FakeRes()):
            nurture.push_backlog(7)                     # 用掉今天的 1 篇
            out = nurture.push_backlog(7, force_quota=True)
        self.assertEqual(len(out), 1, "force 也不能突破每日 1 篇上限")

    def test_failure_stays_rewritten(self):
        """投失败的那篇不能被当成"投过了"跳过 —— 状态停在 rewritten, 明天再试。"""
        self._seed(1)
        import publishers.dispatch as dsp

        def _boom(**kw):
            raise RuntimeError("200003 invalid session")

        with mock.patch.object(dsp, "push_draft", _boom):
            out = nurture.push_backlog(7)
        self.assertEqual(out, [])
        with db.session() as c:
            r = c.execute("SELECT status, drafted_at FROM rewrite_tasks "
                          "WHERE kind='nurture'").fetchone()
        self.assertEqual(r["status"], "rewritten")
        self.assertEqual(int(r["drafted_at"] or 0), 0)

    def test_dirty_backlog_skipped(self):
        """规则收紧前生成的稿里若有链接/盘关键词, 投前第二道闸要拦住。"""
        self._seed(1)
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET html_path=? WHERE kind='nurture'",
                      (str(self.tmp / "outputs" / "bad.html"),))
        (self.tmp / "outputs" / "bad.html").write_text(
            "加我微信领取资源包 https://example.com", encoding="utf-8")
        import publishers.dispatch as dsp

        pushed = []
        with mock.patch.object(dsp, "push_draft", lambda **kw: pushed.append(kw)):
            self.assertEqual(nurture.push_backlog(7), [])
        self.assertEqual(pushed, [])

    def test_drafted_at_written_once(self):
        """首次进草稿箱时间只写一次: 重复登记不能把它刷成今天(否则额度天天重置)。"""
        self._seed(1)
        import publishers.dispatch as dsp

        with mock.patch.object(dsp, "push_draft", lambda **kw: _FakeRes()):
            nurture.push_backlog(7)
        self.assertEqual(db.nurture_backlog(7, limit=1), [])   # 已投, 积压里没了
        with db.session() as c:
            row = c.execute("SELECT id, drafted_at FROM rewrite_tasks "
                            "WHERE kind='nurture'").fetchone()
        first = float(row["drafted_at"])
        self.assertGreater(first, db.today_start())
        # 同号再登记一次(换草稿 id): drafted_at 不能被刷新
        db.mark_pushed(int(row["id"]), 7, "M-again", "")
        with db.session() as c:
            second = c.execute("SELECT drafted_at FROM rewrite_tasks "
                               "WHERE kind='nurture'").fetchone()[0]
        self.assertEqual(first, float(second))

    def test_account_isolation(self):
        """7 号的积压不该被 8 号的额度或积压影响。"""
        self._seed(2, account_id=7)
        self._seed(2, account_id=8)
        import publishers.dispatch as dsp

        with mock.patch.object(dsp, "push_draft", lambda **kw: _FakeRes()):
            out = nurture.push_backlog(7)
        self.assertEqual(len(out), 1)
        self.assertEqual(db.nurture_pushed_today(7), 1)
        self.assertEqual(db.nurture_pushed_today(8), 0)
        self.assertEqual(len(db.nurture_backlog(8, limit=10)), 2)


class TestCrossDirectionCooldown(unittest.TestCase):
    def test_recent_cross_directions(self):
        from types import SimpleNamespace

        now = time.time()
        rows = [
            SimpleNamespace(src_title="方向A", updated_at=now),
            SimpleNamespace(src_title="方向B", updated_at=now - 10 * 86400),
            SimpleNamespace(src_title="", updated_at=now),
        ]
        with mock.patch.object(nurture.db, "nurture_tasks", return_value=rows):
            self.assertEqual(nurture._recent_cross_directions(7), {"方向A"})


if __name__ == "__main__":
    unittest.main()
