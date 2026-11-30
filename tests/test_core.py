"""核心模块单元测试

运行: python -m unittest discover -s tests -v
覆盖: 原创度检测 / 换链 / 排版配图 / 洗稿 JSON 容错 / 选题打分
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import link_swap  # noqa: E402
from pipeline import originality as O  # noqa: E402
from pipeline.formatter import (  # noqa: E402
    DEFAULT_THEME,
    count_images,
    ensure_images,
    preview_html,
    theme_names,
    to_html,
)
from pipeline.rewriter import RewriteOutput, Section, _extract_json, variant_plan  # noqa: E402
from sources.redian_source import Candidate, _score  # noqa: E402

SRC = ("这份PPT模板合集整理了1000套高质量模板，涵盖工作总结、项目汇报、毕业答辩、"
       "产品发布等常见场景，全部支持在线编辑和一键替换文字图表。")


class TestOriginality(unittest.TestCase):
    def test_identical_is_risk(self):
        o = O.check(SRC, SRC)
        self.assertEqual(o.level, "risk")
        self.assertLessEqual(o.score, 5)

    def test_unrelated_is_safe(self):
        o = O.check("今天中午吃了碗牛肉面，汤头很浓，吃完去公园溜达了一圈。", SRC)
        self.assertEqual(o.level, "safe")
        self.assertGreaterEqual(o.score, 90)

    def test_half_copy_is_review(self):
        draft = ("这份PPT模板合集整理了1000套高质量模板，涵盖工作总结等场景。"
                 "不过多数人下载完就躺在网盘里吃灰了，关键其实在于你会不会改。")
        o = O.check(draft, SRC)
        self.assertIn(o.level, ("review", "risk"))
        self.assertGreaterEqual(o.longest_hit, 10)

    def test_punctuation_ignored(self):
        """加标点不应影响照搬判定"""
        a = "这是一段用于测试的原始文本内容用来验证标点符号是否被正确忽略"
        b = "这是一段，用于测试的原始文本内容，用来验证标点符号是否被正确忽略。"
        o = O.check(b, a)
        self.assertEqual(o.level, "risk")

    def test_empty_input(self):
        self.assertEqual(O.check("", SRC).score, 100)
        self.assertEqual(O.check(SRC, "").score, 100)


class TestLinkSwap(unittest.TestCase):
    def test_mapping_and_placeholder(self):
        text = "资源在这 https://pan.quark.cn/s/AAAA 自取"
        r = link_swap.swap(text, "", ["https://pan.quark.cn/s/AAAA"],
                           ["https://pan.quark.cn/s/BBBB"], use_placeholder=True)
        self.assertEqual(r.replaced, 1)
        self.assertIn("[[LINK:0]]", r.text)
        self.assertNotIn("AAAA", r.text)

    def test_restore_placeholder(self):
        ph = {"[[LINK:0]]": "https://pan.quark.cn/s/BBBB"}
        self.assertEqual(link_swap.restore_placeholders("地址 [[LINK:0]] 拿走", ph),
                         "地址 https://pan.quark.cn/s/BBBB 拿走")
        # LLM 写成变体也要能回填
        self.assertIn("BBBB", link_swap.restore_placeholders("地址 [[LINK: 0]] 拿走", ph))

    def test_direct_replace(self):
        r = link_swap.swap("链接 https://pan.quark.cn/s/AAAA", "",
                           ["https://pan.quark.cn/s/AAAA"], ["https://pan.quark.cn/s/BBBB"])
        self.assertIn("BBBB", r.text)
        self.assertEqual(r.leftover, [])

    def test_unknown_pan_link_replaced(self):
        """正文里出现没登记的他人链 → 兜底换掉(不能给他人引流), 并记进 notes 供核对"""
        r = link_swap.swap("主链 https://pan.quark.cn/s/AAAA 另见 https://pan.baidu.com/s/XXXX",
                           "", ["https://pan.quark.cn/s/AAAA"], ["https://pan.quark.cn/s/BBBB"])
        self.assertNotIn("baidu", r.text)
        self.assertIn("BBBB", r.text)
        self.assertTrue(any("baidu" in u for u in r.notes))

    def test_leftover_detected_when_no_mapping(self):
        """没有我方链接可换时, 他人链必须被标记为残留(需人工处理)"""
        r = link_swap.swap("资源见 https://pan.baidu.com/s/XXXX", "", [], [])
        self.assertTrue(any("baidu" in u for u in r.leftover))

    def test_leftover_detected_in_placeholder_mode(self):
        """★ 流水线始终用占位符模式, 残留检测不能因此失效"""
        r = link_swap.swap("资源见 https://pan.baidu.com/s/XXXX", "", [], [],
                           use_placeholder=True)
        self.assertTrue(any("baidu" in u for u in r.leftover))

    def test_my_urls_only_replaces_unregistered_link(self):
        """redian 存在 my_pan_urls 有值但 pan_urls 为空的数据 —— 必须仍替换掉他人链"""
        r = link_swap.swap("资源 https://pan.quark.cn/s/OTHER", "",
                           [], ["https://pan.quark.cn/s/MINE"], use_placeholder=True)
        self.assertNotIn("OTHER", r.text)
        self.assertIn("[[LINK:0]]", r.text)
        self.assertEqual(r.leftover, [])
        self.assertTrue(r.notes)          # 未登记链接, 记 notes 供核对

    def test_partial_transfer_no_leak(self):
        """只转存了一部分: 第二条原链也不能留在正文里"""
        r = link_swap.swap("A https://pan.quark.cn/s/AAA B https://pan.quark.cn/s/BBB", "",
                           ["https://pan.quark.cn/s/AAA", "https://pan.quark.cn/s/BBB"],
                           ["https://pan.quark.cn/s/MINE"], use_placeholder=True)
        self.assertNotIn("AAA", r.text)
        self.assertNotIn("BBB", r.text)
        self.assertEqual(r.leftover, [])

    def test_audit_blocks_foreign_link(self):
        """出稿前最后一道闸: 正文只能有我方盘链"""
        mine = ["https://pan.quark.cn/s/MINE"]
        self.assertEqual(link_swap.audit(
            "拿吧 https://pan.quark.cn/s/MINE", mine), [])
        bad = link_swap.audit("拿吧 https://pan.quark.cn/s/OTHER", mine)
        self.assertEqual(len(bad), 1)
        self.assertIn("OTHER", bad[0])

    def test_audit_ignores_non_pan_links(self):
        self.assertEqual(link_swap.audit("官网 https://example.com/a", []), [])


class TestFormatter(unittest.TestCase):
    def test_index_out_of_range_fixed(self):
        out = RewriteOutput(title="t", digest="d", sections=[
            Section(type="image_slot", index=99, caption="c"),
            Section(type="paragraph", text="p"),
        ])
        out2, added, _ = ensure_images(out, ["a", "b"], min_images=1)
        self.assertTrue(all(s.index < 2 for s in out2.sections if s.type == "image_slot"))

    def test_auto_insert_images(self):
        out = RewriteOutput(title="t", digest="d", sections=[
            Section(type="paragraph", text="第一段"),
            Section(type="paragraph", text="第二段"),
        ])
        out2, added, _ = ensure_images(out, ["a", "b", "c"], min_images=2)
        self.assertGreaterEqual(added, 1)
        self.assertGreaterEqual(count_images(out2), 2)

    def test_no_image_available(self):
        out = RewriteOutput(title="t", digest="d", sections=[
            Section(type="image_slot", index=0, caption="c")])
        out2, added, warn = ensure_images(out, [], min_images=2)
        self.assertEqual(added, 0)
        self.assertEqual(count_images(out2), 0)
        self.assertTrue(warn)


    def test_themes_render_differently(self):
        """多版除了文字, 排版也要能区分: 三个主题的强调色必须互不相同"""
        out = RewriteOutput(title="标题", digest="摘要", sections=[
            Section(type="heading", level=2, text="小节"),
            Section(type="paragraph", text="正文 见 https://pan.quark.cn/s/BBBB"),
            Section(type="quote", text="引用"),
            Section(type="image_slot", index=0, caption="配图"),
        ])
        htmls = {t: to_html(out, ["http://img/1.jpg"], t) for t in theme_names()}
        self.assertEqual(len(htmls), 3)
        self.assertEqual(len({h for h in htmls.values()}), 3)
        # 每个主题都要带自己的强调色, 且链接染成主题色
        for t, h in htmls.items():
            self.assertIn('href="https://pan.quark.cn/s/BBBB"', h)
        self.assertIn("#07c160", htmls["green"])
        self.assertIn("#2f6fd0", htmls["blue"])
        self.assertIn("#e8833a", htmls["warm"])

    def test_unknown_theme_falls_back(self):
        """传了不存在的主题不能崩, 回落默认主题"""
        out = RewriteOutput(title="t", digest="d", sections=[Section(type="paragraph", text="p")])
        self.assertEqual(to_html(out, [], "no-such-theme"), to_html(out, [], DEFAULT_THEME))

    def test_preview_shows_theme_badge(self):
        out = RewriteOutput(title="标题", digest="摘要", sections=[Section(type="paragraph", text="p")])
        pv = preview_html(out, [], "blue")
        self.assertIn("理性蓝", pv)
        self.assertIn("DOCTYPE", pv)


class TestImageRotation(unittest.TestCase):
    """多版若共用同一批图, 预览时几版长得一样, 挑不出来"""

    def test_rotate(self):
        from pipeline.runner import _rotate

        imgs = ["a", "b", "c", "d"]
        self.assertEqual(_rotate(imgs, 0), imgs)
        self.assertEqual(_rotate(imgs, 1), ["b", "c", "d", "a"])
        self.assertEqual(_rotate(imgs, 4), imgs)      # 偏移等于长度时回到原位
        self.assertEqual(_rotate([], 2), [])

    def test_variants_use_different_first_image(self):
        from pipeline.runner import _rotate

        imgs = ["a", "b", "c"]
        firsts = {_rotate(imgs, i)[0] for i in range(3)}
        self.assertEqual(len(firsts), 3)


class TestThemePlan(unittest.TestCase):
    def test_auto_rotates(self):
        from pipeline.runner import theme_plan

        p = theme_plan(3)
        self.assertEqual(len(p), 3)
        self.assertEqual(len(set(p)), 3)      # 三版三个主题
        p4 = theme_plan(4)                    # 版本多于主题数时循环复用
        self.assertEqual(p4[3], p4[0])

    def test_explicit_theme_uniform(self):
        from pipeline.runner import theme_plan

        self.assertEqual(set(theme_plan(3, "warm")), {"warm"})

    def test_bad_theme_defaults(self):
        from pipeline.runner import theme_plan

        self.assertEqual(set(theme_plan(2, "xxx")), {DEFAULT_THEME})


class TestRewriteParsing(unittest.TestCase):
    def test_strip_fence(self):
        self.assertEqual(_extract_json('```json\n{"title":"a"}\n```')["title"], "a")

    def test_surrounded_by_text(self):
        self.assertEqual(_extract_json('好的，这是结果：{"title":"a"} 希望满意')["title"], "a")

    def test_variant_plan_unique_enough(self):
        plan = variant_plan(3)
        self.assertEqual(len(plan), 3)
        self.assertEqual(len({p[0] for p in plan}), 3)
        plan5 = variant_plan(5)
        self.assertEqual(len(plan5), 5)


class TestGuard(unittest.TestCase):
    """防护类: 失败路径必须被拦住, 不能把坏稿投出去"""

    def test_empty_draft_rejected(self):
        """LLM 返回空 sections 时必须判失败, 不许出稿"""
        from unittest.mock import patch

        from pipeline import runner
        from pipeline.rewriter import RewriteOutput
        from sources.mp_fetcher import Article

        cd = Candidate(article_id=777001, title="t", url="http://x", author="a",
                       content="c" * 500, publish_at="", pan_urls=["https://pan.quark.cn/s/A"],
                       my_pan_urls=["https://pan.quark.cn/s/B"], read_num=0, trend_flag="", quality=5)
        with patch.object(runner, "fetch_article",
                          return_value=Article(url="u", title="t", text="原文" * 200, word_count=600)), \
             patch.object(runner, "rewrite", return_value=RewriteOutput(title="空", digest="", sections=[])):
            tasks = runner.process(cd, variants=1)
        self.assertTrue(tasks)
        self.assertEqual(tasks[0].status, "failed")
        self.assertIn("为空", tasks[0].error or "")
        # 清理
        with __import__("core.db", fromlist=["session"]).session() as c:
            c.execute("DELETE FROM rewrite_tasks WHERE article_id=777001")


class TestDeAiLocate(unittest.TestCase):
    """定点去 AI 味: 必须定位到整句, 而不是一个词"""

    def test_locates_offending_sentence(self):
        from pipeline import aiflavor

        text = "先说个正常句。随着人工智能的发展，这类工具越来越多了。最后一句收尾。"
        spans = aiflavor.locate(text)
        self.assertTrue(spans)
        self.assertIn("随着人工智能的发展", spans[0].sentence)
        self.assertTrue(spans[0].sentence.endswith("。"))

    def test_clean_text_has_no_span(self):
        from pipeline import aiflavor

        self.assertEqual(aiflavor.locate("今天中午吃了碗面，汤很浓。"), [])

    def test_dedup_and_limit(self):
        from pipeline import aiflavor

        s = "值得一提的是这一点。另外值得一提的是那一点。"
        spans = aiflavor.locate(s, limit=5)
        self.assertTrue(spans)
        self.assertEqual(len({x.sentence for x in spans}), len(spans))

    def test_offsets_align(self):
        """切句偏移必须准确, 否则会定位到错误的句子"""
        from pipeline.aiflavor import _sentences

        t = "第一句在这里。第二句短。第三句稍微长一点点。"
        spans = _sentences(t)
        for a, b, s in spans:
            self.assertEqual(t[a:b].strip(), s)


class TestPolishGuard(unittest.TestCase):
    """润色是锦上添花, 绝不能把网盘链接弄丢"""

    def test_link_losing_rewrite_rejected(self):
        from pipeline.rewriter import RewriteOutput, Section
        from pipeline.runner import _apply_polish

        out = RewriteOutput(title="t", digest="d", sections=[
            Section(type="paragraph", text="资源地址 [[LINK:0]] 自取。"),
        ])
        n = _apply_polish(out, {"资源地址 [[LINK:0]] 自取。": "资源在文末，自己找找。"})
        self.assertEqual(n, 0)
        self.assertIn("[[LINK:0]]", out.sections[0].text)

    def test_safe_rewrite_applied(self):
        from pipeline.rewriter import RewriteOutput, Section
        from pipeline.runner import _apply_polish

        out = RewriteOutput(title="t", digest="d", sections=[
            Section(type="paragraph", text="值得一提的是，这套模板挺好用。"),
            Section(type="list", items=["另外值得一提的是价格便宜。"]),
        ])
        n = _apply_polish(out, {"值得一提的是，这套模板挺好用。": "这套模板改起来挺顺手。"})
        self.assertEqual(n, 1)
        self.assertIn("挺顺手", out.sections[0].text)

    def test_polish_parses_mapping(self):
        """模型返回的改写对要能解析, 长度跑偏的丢弃"""
        from unittest.mock import patch

        from pipeline import aiflavor
        from pipeline.rewriter import RewriteOutput, Section, deai_polish

        out = RewriteOutput(title="t", digest="d", sections=[Section(type="paragraph", text="p")])
        spans = aiflavor.locate("随着技术的发展，值得一提的就是这一点。")
        raw = ('{"rewrites":[{"原句":"随着技术的发展，值得一提的就是这一点。",'
               '"新句":"这两年技术变了，这点值得说。"},'
               '{"原句":"随着技术的发展，值得一提的就是这一点。",'
               '"新句":"短"}]}')
        with patch("pipeline.rewriter.call_llm", return_value=(raw, "m", 30)):
            m, tk = deai_polish(spans)
        self.assertEqual(tk, 30)
        self.assertEqual(len(m), 1)          # 过短的改写被丢弃
        self.assertIn("这两年", list(m.values())[0])
        self.assertEqual(out.sections[0].text, "p")

    def test_polish_never_raises(self):
        from unittest.mock import patch

        from pipeline import aiflavor
        from pipeline.rewriter import deai_polish

        spans = aiflavor.locate("随着技术的发展，值得一提的就是这一点。")
        with patch("pipeline.rewriter.call_llm", side_effect=RuntimeError("boom")):
            self.assertEqual(deai_polish(spans), ({}, 0))


class TestComplianceLocate(unittest.TestCase):
    def test_locate_ad_word_sentence(self):
        from pipeline import compliance

        spans = compliance.locate("这套模板挺全。可以说是最好用的一套了。")
        self.assertTrue(spans)
        self.assertIn("最好", spans[0].sentence)
        self.assertTrue(any("极限词" in s.name for s in spans))

    def test_locate_induce_is_red_line(self):
        from pipeline import compliance

        spans = compliance.locate("关注后回复「资料」领取，还能转发到3个群。")
        self.assertTrue(spans)
        self.assertTrue(any("红线" in s.name for s in spans))

    def test_clean_text(self):
        from pipeline import compliance

        self.assertEqual(compliance.locate("这套模板分了六类，改起来挺快。"), [])

    def test_advice_best_is_not_ad_word(self):
        """「最好查一下」是建议语气, 不是广告法绝对化用语 —— 不能误报"""
        from pipeline import compliance

        self.assertTrue(compliance.check("签前最好查一下当地要求。").ok)
        self.assertTrue(compliance.check("这一步最好先备份原文件。").ok)
        self.assertTrue(compliance.check("报名前最好再核对一遍官方来源。").ok)
        self.assertTrue(compliance.check("文件比较大，最好在WiFi环境下下载。").ok)

    def test_real_ad_word_still_caught(self):
        from pipeline import compliance

        c = compliance.check("这套模板是市面上最好的合同模板。")
        self.assertIn("最好", c.ad_hits)
        self.assertEqual(c.level, "warn")

    def test_ordinal_first_not_ad_word(self):
        from pipeline import compliance

        self.assertTrue(compliance.check("第一步先把双方信息填完整。").ok)

    def test_healing_style_is_not_medical_claim(self):
        """「治愈系/治愈感」是内容风格标签, 不是疗效宣称 —— 不能判红线"""
        from pipeline import compliance

        for t in ("动漫题材为主，风格偏可爱治愈。",
                  "这组壁纸走的是治愈系路线。",
                  "配色很治愈，适合做桌面。",
                  "动漫题材为主，风格偏可爱治愈\n下一段",
                  "小小一个超治愈]",
                  "![成品展示，小小一个超治愈](http://x/1.jpg)"):
            c = compliance.check(t)
            self.assertEqual(c.level, "clean", t)

    def test_efficacy_claim_still_blocked(self):
        """「可以治愈/能治愈」仍是疗效宣称, 前缀守卫必须挡住"""
        from pipeline import compliance

        for t in ("这个方案可以治愈失眠。", "坚持使用能治愈颈椎病。"):
            self.assertEqual(compliance.check(t).level, "block", t)

    def test_real_medical_claim_still_blocked(self):
        from pipeline import compliance

        c = compliance.check("这套方案可以根治失眠，药到病除。")
        self.assertEqual(c.level, "block")
        self.assertTrue(c.risky_hits)


class TestCover(unittest.TestCase):
    """封面解析: 控制台投放时手里只有 html_path, 必须能反解出封面"""

    def setUp(self):
        import tempfile

        from publishers import wechat_draft

        self.wd = wechat_draft
        self.dir = Path(tempfile.mkdtemp())
        self.html = self.dir / "v1.html"
        self.html.write_text(
            '<section><p>x</p><img src="https://mmbiz.qpic.cn/a.jpg" /></section>',
            encoding="utf-8")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_from_html_first_image(self):
        self.assertEqual(self.wd.resolve_cover(str(self.html)), "https://mmbiz.qpic.cn/a.jpg")

    def test_fallback_generated_cover(self):
        p = self.dir / "v2.html"
        p.write_text("<section><p>无图</p></section>", encoding="utf-8")
        (self.dir / "v2_cover.jpg").write_bytes(b"\xff\xd8\xff")
        self.assertTrue(self.wd.resolve_cover(str(p)).endswith("v2_cover.jpg"))

    def test_no_cover_at_all(self):
        p = self.dir / "v3.html"
        p.write_text("<section><p>无图</p></section>", encoding="utf-8")
        self.assertEqual(self.wd.resolve_cover(str(p)), "")

    def test_explicit_images_win(self):
        self.assertEqual(self.wd.resolve_cover(str(self.html), ["http://x/1.jpg"]), "http://x/1.jpg")


class TestUrlRegex(unittest.TestCase):
    """★ 回归测试: URL 正则不能把链接后面的中文吞进来

    旧正则 `[^\\s"'<>）)】\\]]+` 里中文不在排除集, 于是
    "https://pan.quark.cn/s/abc。下载后建议…" 会被整段当成一个 URL。
    后果: 换链时 replace 会把链接后面**整句话一起删掉**; 渲染时整句变超链接。
    """

    def test_stops_at_chinese(self):
        from core.constants import find_urls

        u = find_urls("链接 https://pan.quark.cn/s/abc。下载后建议先分类")
        self.assertEqual(u, ["https://pan.quark.cn/s/abc"])

    def test_keeps_query_and_path(self):
        from core.constants import find_urls

        u = find_urls("见 https://pan.quark.cn/s/abc?entry=1&x=2 自取")
        self.assertEqual(u, ["https://pan.quark.cn/s/abc?entry=1&x=2"])

    def test_strips_trailing_punct(self):
        from core.constants import find_urls

        self.assertEqual(find_urls("（https://pan.quark.cn/s/abc）"), ["https://pan.quark.cn/s/abc"])
        self.assertEqual(find_urls("https://a.com/x."), ["https://a.com/x"])

    def test_swap_keeps_following_text(self):
        """替换他人链时不能把后面整句话一起吃掉"""
        r = link_swap.swap("资源在 https://pan.baidu.com/s/XXXX。下载后建议先分类存放。",
                           "", [], ["https://pan.quark.cn/s/MINE"], use_placeholder=False)
        self.assertEqual(r.text, "资源在 https://pan.quark.cn/s/MINE。下载后建议先分类存放。")

    def test_linkify_does_not_swallow_chinese(self):
        from pipeline.formatter import _linkify

        h = _linkify("拿吧 https://pan.quark.cn/s/abc。记得先存到自己网盘", "color:#07c160;")
        self.assertIn('href="https://pan.quark.cn/s/abc"', h)
        self.assertIn("</a>。记得先存到自己网盘", h)


class TestDupCheck(unittest.TestCase):
    """只跟源文比原创度不够: 同一个资源多个号都在发, 洗出来可能撞车"""

    def setUp(self):
        import tempfile

        from core import db as _db

        self.db = _db
        self.tmp = Path(tempfile.mkdtemp())
        self.md = self.tmp / "old.md"
        self.md.write_text(SRC * 4, encoding="utf-8")
        self.db.upsert_task(self.db.Task(article_id=888001, variant_no=1,
                                         md_path=str(self.md), status="rewritten"))

    def tearDown(self):
        import shutil

        with self.db.session() as c:
            c.execute("DELETE FROM rewrite_tasks WHERE article_id=888001")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_content_flagged(self):
        from pipeline.runner import dup_check

        note, jac = dup_check(SRC * 4, 777002)
        self.assertTrue(note)
        self.assertIn("撞车", note)
        self.assertGreater(jac, 0.5)

    def test_unrelated_not_flagged(self):
        from pipeline.runner import dup_check

        note, jac = dup_check("今天去菜市场买了两斤排骨，顺路修了鞋。", 777002)
        self.assertEqual(note, "")

    def test_own_article_excluded(self):
        """同一篇的不同版本之间不算撞车(那是正常的出多版)"""
        from pipeline.runner import dup_check

        note, _ = dup_check(SRC * 4, 888001)
        self.assertEqual(note, "")


class TestPushPayload(unittest.TestCase):
    """投放链路从未用真实凭证跑过, 所以 payload 必须能被离线验证。"""

    def setUp(self):
        import tempfile

        from publishers import wechat_draft

        self.wd = wechat_draft
        self.calls: list[str] = []
        self.payloads: dict[str, dict] = {}
        # ★ 必须把素材缓存指到临时目录: push_draft 会走真实 upload_thumb,
        #   否则假 media_id("thumb_1")会写进 data/.wx_material.json, 污染真实投放。
        self._orig_mat = wechat_draft.MATERIAL_CACHE
        self._tmp = Path(tempfile.mkdtemp())
        wechat_draft.MATERIAL_CACHE = self._tmp / "mat.json"

        # 多账号改造后, 真投放路径要求"凭证齐全"这个前提。
        # 这些用例验证的是 payload 形状与"绝不群发", 不需要真去取 token,
        # 所以直接给一个假账号(等价于"已经配好了一个号")。
        from core import accounts as _accounts

        self._fake_acct = _accounts.Account(
            id=0, name="测试号", appid="wxTESTAPPID", appsecret="secret",
            author="", source="env")
        self._orig_acct_req = wechat_draft._acct_required
        wechat_draft._acct_required = lambda account_id=None: self._fake_acct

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

        self.FakeResp = FakeResp

    def tearDown(self):
        import shutil

        self.wd.MATERIAL_CACHE = self._orig_mat
        self.wd._acct_required = self._orig_acct_req
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _post(self, url, **kw):
        self.calls.append(url)
        if "uploadimg" in url:
            return self.FakeResp({"url": "https://mmbiz.qpic.cn/replaced.jpg", "media_id": "m1"})
        if "add_material" in url:
            return self.FakeResp({"media_id": "thumb_1"})
        if "draft/batchget" in url:
            return self.FakeResp({"item": [{"media_id": "draft_1"}]})
        if "draft/add" in url:
            self.payloads["draft/add"] = kw.get("json") or {}
            return self.FakeResp({"media_id": "draft_1"})
        return self.FakeResp({})

    def _get(self, url, **kw):
        self.calls.append(url)
        return self.FakeResp({})

    def test_payload_shape(self):
        from unittest.mock import patch

        html = ('<p>正文</p><img src="https://mmbiz.qpic.cn/keep.jpg" />'
                '<img src="https://example.com/foreign.jpg" />')
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post), \
             patch.object(self.wd.requests, "get", self._get):
            res = self.wd.push_draft(title="标题", html=html, digest="摘要",
                                     cover="http://example.com/cover.jpg")

        self.assertTrue(res.verified)
        art = self.payloads["draft/add"]["articles"][0]
        self.assertEqual(art["title"], "标题")
        self.assertEqual(art["digest"], "摘要")
        self.assertEqual(art["thumb_media_id"], "thumb_1")
        # 外链图必须换成微信 CDN, 否则草稿里是裂图
        self.assertIn("mmbiz.qpic.cn/replaced.jpg", art["content"])
        self.assertNotIn("example.com/foreign.jpg", art["content"])

    def test_never_calls_freepublish(self):
        """只投草稿是硬约束: 任何路径都不许出现群发接口"""
        from unittest.mock import patch

        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post), \
             patch.object(self.wd.requests, "get", self._get):
            self.wd.push_draft(title="t", html="<p>x</p>", digest="")
        self.assertFalse(any("freepublish" in u or "message/mass" in u for u in self.calls))
        self.assertTrue(any("draft/add" in u for u in self.calls))

    def test_dry_run_offline(self):
        res = self.wd.push_draft(title="t", html="<p>x</p><img src='http://a/b.jpg' />",
                                 digest="", dry_run=True)
        self.assertIn("dry-run", res.message)
        self.assertEqual(self.calls, [])      # 没联网

    def test_foreign_pan_link_blocks_push(self):
        """正文混进别人的网盘链接时, 必须拒绝投放而不是照发"""
        from unittest.mock import patch

        from publishers.wechat_draft import DraftError

        html = '<p>拿吧</p><p>https://pan.quark.cn/s/OTHER</p>'
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post), \
             patch.object(self.wd.requests, "get", self._get):
            with self.assertRaises(DraftError):
                self.wd.push_draft(title="t", html=html, digest="",
                                   my_links=["https://pan.quark.cn/s/MINE"])
        self.assertEqual(self.payloads, {})   # 根本没调 draft/add

    def test_own_pan_link_allowed(self):
        from unittest.mock import patch

        html = '<p>拿吧 https://pan.quark.cn/s/MINE</p>'
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post), \
             patch.object(self.wd.requests, "get", self._get):
            res = self.wd.push_draft(title="t", html=html, digest="",
                                     my_links=["https://pan.quark.cn/s/MINE"])
        self.assertTrue(res.verified)

    def test_unknown_whitelist_skips_audit(self):
        """旧数据没有记录我方链接 → 不该因此把所有投放都卡死"""
        from unittest.mock import patch

        html = '<p>https://pan.quark.cn/s/MINE</p>'
        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post), \
             patch.object(self.wd.requests, "get", self._get):
            res = self.wd.push_draft(title="t", html=html, digest="", my_links=None)
        self.assertTrue(res.verified)

    def test_long_title_digest_truncated(self):
        """微信硬限制: 标题 64、摘要 120, 超了会被拒"""
        from unittest.mock import patch

        with patch.object(self.wd, "get_token", return_value="tk"), \
             patch.object(self.wd.requests, "post", self._post), \
             patch.object(self.wd.requests, "get", self._get):
            self.wd.push_draft(title="标" * 100, html="<p>x</p>", digest="摘" * 200)
        art = self.payloads["draft/add"]["articles"][0]
        self.assertLessEqual(len(art["title"]), 64)
        self.assertLessEqual(len(art["digest"]), 120)


class TestScoring(unittest.TestCase):
    def test_swapped_scores_higher(self):
        base = dict(article_id=1, title="t", url="u", author="a", content="c" * 300,
                    publish_at="", pan_urls=["x"], my_pan_urls=[], read_num=0,
                    trend_flag="", quality=5)
        a = Candidate(**base)
        b = Candidate(**{**base, "my_pan_urls": ["y"]})
        self.assertGreater(_score(b), _score(a))


class TestSourceCounts(unittest.TestCase):
    """首页"已换链"必须反映数据源真实规模, 不能由 only_swapped 过滤后的结果反推"""

    def test_counts_partitions(self):
        from unittest.mock import patch

        from sources import redian_source as rs

        class _C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=()):
                return self

            def fetchall(self):
                return [(1, 899), (0, 1178)]

        with patch.object(rs, "connect_redian", return_value=_C()):
            c = rs.counts(90)
        self.assertEqual(c, {"swapped": 899, "pending": 1178, "total": 2077})

    def test_counts_safe_when_db_missing(self):
        from unittest.mock import patch

        from sources import redian_source as rs

        with patch.object(rs, "connect_redian", side_effect=FileNotFoundError("no db")):
            self.assertEqual(rs.counts(90)["total"], 0)


class TestDecider(unittest.TestCase):
    """决策引擎: 权重、分类、时间解析、因子边界"""

    def test_weights_sum_to_one(self):
        from pipeline import decider as D

        # ★ 权重必须和为 1: 决策总分是加权归一, 和不为 1 会让"62 分过线"这个
        #   阈值含义漂移。加进 heat 因子时从 supply/fresh 里匀, 不动阈值。
        total = sum([D.W_DEMAND, D.W_SUPPLY, D.W_BENCH, D.W_MONEY,
                     D.W_FRESH, D.W_FIT, D.W_RISK, D.W_HEAT, D.W_MEMORY])
        self.assertAlmostEqual(total, 1.0, places=6)

    def test_category(self):
        from pipeline.decider import CAT_OTHER, category

        self.assertEqual(category("2026新版《房屋租赁合同模板》"), "模板素材")
        # ★ 这条以前判「设计制图」(因为设计制图排在课程教程前面, 第一个命中的算数)。
        #   按关键词具体度投票后判「课程教程」: 它命中了 入门到精通(5)+课程(2)+教程(2),
        #   而设计制图只有一个 ps(2)。它本来就是一门课, 新课目更准。
        self.assertEqual(category("【Photoshop入门到精通课程】PS教程"), "课程教程")
        # 但"素材 + 附带教程"的标题仍归素材类 —— 这是最容易被误判的一类
        self.assertEqual(category("PS笔刷预设合集｜附使用教程"), "设计制图")
        self.assertEqual(category("26仿宋楷体GB2312公文字体"), "模板素材")   # 字体归模板
        self.assertEqual(category("国考岗位表2026最新"), "考试资料")
        self.assertEqual(category("静音壁纸合集4K"), "壁纸头像")
        self.assertEqual(category("随手记的碎碎念"), CAT_OTHER)

    def test_ts_parses_redian_format(self):
        from pipeline.decider import _ts

        # 实测 redian 的 created_at 带微秒, publish_at 是 .000000
        self.assertIsNotNone(_ts("2026-10-17 08:04:16.662123"))
        self.assertIsNotNone(_ts("2026-09-13 19:18:21.000000"))
        self.assertIsNotNone(_ts("2026-09-13"))
        self.assertIsNotNone(_ts("2026/09/13 10:00:00"))
        self.assertIsNone(_ts(""))
        self.assertIsNone(_ts("不是时间"))

    def test_supply_single_cite_is_not_verified(self):
        """res_repost=1 的真实含义是"只有本篇在引用" —— 不能算已验证"""
        from pipeline.decider import _f_supply
        from sources.redian_source import Candidate

        cd = Candidate(1, "t", "u", "a", "", "", [], [], res_repost=1, repost=1)
        s, note = _f_supply(cd)
        self.assertLess(s, 20)
        self.assertNotIn("反复验证", note)

        cd2 = Candidate(2, "t", "u", "a", "", "", [], [], res_repost=11, repost=3)
        s2, note2 = _f_supply(cd2)
        self.assertGreater(s2, 60)
        self.assertIn("反复验证", note2)

    def test_risk_flags_title_hard_line(self):
        from pipeline.decider import _f_risk
        from sources.redian_source import Candidate

        cd = Candidate(1, "稳赚不赔的副业项目，日入过万", "u", "a", "", "", [], [])
        s, _note, hard = _f_risk(cd)
        self.assertLess(s, 60)
        self.assertTrue(hard)                 # 标题级硬红线要能单独拿出来拦截

    def test_risk_tolerates_missing_content(self):
        """1385/2077 篇 content 不足 200 字, 不能因此判死"""
        from pipeline.decider import _f_risk
        from sources.redian_source import Candidate

        cd = Candidate(1, "2026工作计划excel表格模板", "u", "a", "", "", [], [])
        s, _note, hard = _f_risk(cd)
        self.assertGreaterEqual(s, 85)
        self.assertFalse(hard)

    def test_money_needs_own_link(self):
        from pipeline.decider import _f_money
        from sources.redian_source import Candidate

        self.assertEqual(_f_money(Candidate(1, "课程", "u", "a", "", "", [], []))[0], 0.0)
        s, _ = _f_money(Candidate(2, "PS课程全套", "u", "a", "", "", [], [
            "https://pan.quark.cn/s/aaa"]))
        self.assertGreater(s, 60)

    def test_fit_other_category_is_neutral(self):
        """兜底类目「其它」不能和「其它」互相匹配成 100 分"""
        from pipeline.decider import _f_fit
        from sources.redian_source import Candidate

        hist = ["随手记的碎碎念"] * 8
        s, _ = _f_fit(Candidate(1, "另一段碎碎念", "u", "a", "", "", [], []), hist)
        self.assertEqual(s, 50.0)

    def test_fresh_uses_publish_at(self):
        import time as _t

        from pipeline.decider import _f_fresh
        from sources.redian_source import Candidate

        now = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime())
        old = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(_t.time() - 90 * 86400))
        fresh = Candidate(1, "t", "u", "a", "", publish_at=now, created_at=old,
                          pan_urls=[], my_pan_urls=[])
        stale = Candidate(2, "t", "u", "a", "", publish_at=old, created_at=now,
                          pan_urls=[], my_pan_urls=[])
        self.assertGreater(_f_fresh(fresh)[0], 90)
        self.assertLess(_f_fresh(stale)[0], 25)   # 抓取时间是今天也不算新

    def test_plan_zero_variants_when_skipped(self):
        """被拦掉的稿不该占洗稿预算"""
        from pipeline.decider import Decision, _plan_for
        from sources.redian_source import Candidate

        d = Decision(cd=Candidate(1, "PS课程", "u", "a", "", "", [], []),
                     action="skip", blocks=["同资源 14 天内发过"], score=90)
        self.assertEqual(_plan_for(d)[0], 0)
        d.action, d.blocks = "publish", []
        self.assertGreaterEqual(_plan_for(d)[0], 1)

    def test_demand_score_not_saturated(self):
        """单条命中的稀有词不能把需求分顶到 100(否则需求因子没有区分度)"""
        from sources.demand import Demand, grams

        # grams 是纯函数, 不依赖 redian 库
        gs = grams("2026新版房屋租赁合同模板")
        self.assertTrue(gs)
        for g in gs:
            self.assertFalse(set(g) <= set("的了是在有和与"), g)
        self.assertEqual(Demand().level, "none")

    def test_stopwords_do_not_kill_feature_words(self):
        """停用词必须按**整词**匹配, 不能拆成单字。

        回归: 早前把"壁纸/安装/文章"写进 set(), 于是 set() 拆出单字"纸/装/文",
        "拼豆图纸 → []"、"公文字体下载 → []", 需求恒为 0。
        """
        from sources.demand import grams

        self.assertTrue(grams("拼豆图纸"), "「拼豆图纸」不该被停用词吃光")
        self.assertIn("中文字体", grams("中文字体下载"))
        self.assertIn("装修效果", grams("装修效果图"))
        self.assertIn("个人简历", grams("个人简历模板"))
        # 真正的营销话术仍要被剔掉
        for g in grams("免费下载资源分享合集整理无水印可编辑"):
            self.assertFalse(any(w in g for w in ("免费", "下载", "分享", "合集")), g)


class TestVariantLead(unittest.TestCase):
    def test_lead_style_goes_first(self):
        from pipeline.rewriter import variant_plan

        plan = variant_plan(3, lead="deep")
        self.assertEqual(plan[0][0], "deep")
        self.assertEqual({p[0] for p in plan}, {"practical", "hype", "deep"})
        # 不传 lead 时行为不变
        self.assertEqual(variant_plan(3)[0][0], "practical")

    def test_unknown_lead_ignored(self):
        from pipeline.rewriter import variant_plan

        self.assertEqual(variant_plan(2, lead="auto")[0][0], "practical")


class TestDecisionTable(unittest.TestCase):
    # ★ 2026-11-30: 这组用例以前直连真实 data/gzhzdfw.db, prune_decisions(1) 当场
    #   把迁移来的 24135 行决策流水删光。决策流水是"同资源冷却/选题回放"的输入,
    #   不能拿真库当测试夹具 —— 统一改到临时库。
    def setUp(self):
        import tempfile

        from config.settings import settings

        self._db_path = settings.db_path
        self._tmp = tempfile.mkdtemp()
        settings.db_path = str(Path(self._tmp) / "t.db")

    def tearDown(self):
        import shutil

        from config.settings import settings

        settings.db_path = self._db_path
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_prune_decisions_commits(self):
        """closing(connect()) 不提交事务 —— 不显式 commit 的话 DELETE 会被静默回滚"""
        from core import db

        db.save_decision({"article_id": 999999, "title": "prune-test", "action": "skip"})
        with db.session() as c:
            c.execute("UPDATE decisions SET created_at=0 WHERE article_id=999999")
        n = db.prune_decisions(1)
        self.assertGreaterEqual(n, 1)
        with db.session() as c:
            left = c.execute("SELECT COUNT(*) FROM decisions WHERE article_id=999999").fetchone()[0]
        self.assertEqual(left, 0, "prune 报删了但行还在 —— 事务没提交")

    def test_save_decision_roundtrip(self):
        from core import db

        did = db.save_decision({"article_id": 999998, "title": "roundtrip",
                                "action": "publish", "score": 66.6, "variants": 3})
        self.assertGreater(did, 0)
        db.mark_decision(did, acted=True)
        rows = [r for r in db.recent_decisions(200) if r["article_id"] == 999998]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["action"], "publish")
        self.assertEqual(rows[0]["acted"], 1)
        with db.session() as c:
            c.execute("DELETE FROM decisions WHERE article_id=999998")


class TestMaterialCache(unittest.TestCase):
    """封面永久素材必须复用 —— add_material 每调一次就占一个永久素材名额"""

    def setUp(self):
        import tempfile

        from publishers import wechat_draft

        self.wd = wechat_draft
        self._orig = wechat_draft.MATERIAL_CACHE
        self.tmpdir = Path(tempfile.mkdtemp())
        wechat_draft.MATERIAL_CACHE = self.tmpdir / "mat.json"
        # 本地封面只允许读 output_dir 内的文件；测试把 output_dir 指到临时目录
        from config.settings import settings as _settings

        self._orig_out = _settings.output_dir
        _settings.output_dir = str(self.tmpdir)
        self.cover = self.tmpdir / "cover.jpg"
        self.cover.write_bytes(b"\xff\xd8\xff\xd9fakejpeg")
        self.posts: list[str] = []

    def tearDown(self):
        self.wd.MATERIAL_CACHE = self._orig
        from config.settings import settings as _settings

        _settings.output_dir = self._orig_out
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post(self, url, **kw):
        from unittest.mock import MagicMock

        self.posts.append(url)
        r = MagicMock()
        r.json.return_value = {"media_id": f"mid_{len(self.posts)}"}
        return r

    def test_same_cover_uploaded_once(self):
        from unittest.mock import patch

        with patch.object(self.wd.requests, "post", self._post):
            m1, c1 = self.wd.upload_thumb("tk", str(self.cover))
            m2, c2 = self.wd.upload_thumb("tk", str(self.cover))
        self.assertEqual(m1, m2)
        self.assertFalse(c1)
        self.assertTrue(c2)
        self.assertEqual(len(self.posts), 1, "同一张封面被重复上传, 会白占永久素材名额")

    def test_reuse_false_forces_upload(self):
        from unittest.mock import patch

        with patch.object(self.wd.requests, "post", self._post):
            self.wd.upload_thumb("tk", str(self.cover))
            m2, c2 = self.wd.upload_thumb("tk", str(self.cover), reuse=False)
        self.assertFalse(c2)
        self.assertEqual(len(self.posts), 2)      # 失效兜底路径必须能强制重传
        self.assertEqual(m2, "mid_2")

    def test_cache_size(self):
        from unittest.mock import patch

        with patch.object(self.wd.requests, "post", self._post):
            self.wd.upload_thumb("tk", str(self.cover))
        self.assertEqual(self.wd.material_cache_size(), 1)


class TestDbSessionCloses(unittest.TestCase):
    """db.session() 必须真的关连接; 用 db.connect() 当上下文会漏(第三轮踩过)"""

    def test_session_closes_connection(self):
        from core import db

        with db.session() as c:
            c.execute("SELECT 1")
        with self.assertRaises(Exception):
            c.execute("SELECT 1")

    def test_main_push_uses_session(self):
        src = Path(__file__).resolve().parent.parent / "main.py"
        body = src.read_text(encoding="utf-8")
        self.assertNotIn("with db.connect()", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)


def test_draft_word_count_is_plain_text_not_markdown():
    """成稿字数必须是**正文纯文本**字数, 不能是 Markdown 源码长度。

    ★ 踩过的坑: 原来写 `word_count = len(md)`, 而 md 里含 `##`、`-`、
      图片语法、空行, 实测把 671 字的稿子报成 1354 字(虚高近 2 倍)。
      后果是控制台看到的"1354字"不真实, 判断稿子够不够长也会误判。
    """
    import pathlib
    src = pathlib.Path("pipeline/runner.py").read_text(encoding="utf-8")
    assert "word_count = len(md)" not in src, "又按 Markdown 源码长度算字数了"
    assert "word_count = len(draft_text)" in src, "应改用正文纯文本 draft_text"

    nurture = pathlib.Path("pipeline/nurture.py").read_text(encoding="utf-8")
    assert "word_count=len(md)" not in nurture, "养号稿字数也有同样问题"


def test_expand_prompt_uses_configurable_length():
    """扩写长度目标必须来自配置, 不能写死。

    ★ 踩过的坑: 提示词写死"300-600 字", 实测 40 篇成稿真实正文中位仅 768 字,
      资源帖偏薄。改成配置后默认 900-1300, 想调不用改代码。
    """
    from prompts.rewrite import build_user_prompt
    p = build_user_prompt("expand", "标题", "原文", {}, 3, len_range=(900, 1300))
    assert "900-1300 字" in p
    assert "300-600" not in p, "旧的写死区间还在"
    # 不给参数时也要有一份合理默认
    p2 = build_user_prompt("expand", "标题", "原文", {}, 3)
    assert "900-1300 字" in p2
    # 不许靠注水凑字数 —— 提示词里要有这条约束
    assert "不许靠废话凑" in p or "不要为凑字数注水" in p


def test_target_images_doc_type():
    """文档/资料类选题要多配图: 这类帖的图就是"资料长什么样"的证明。"""
    from pipeline.runner import target_images
    assert target_images("2026高中数学公式学习资料合集", 6) == 4
    assert target_images("考研英语真题讲义 pdf", 5) == 4
    # 可用图不够时不能凭空变多
    assert target_images("某资料", 2) == 2
    # 视觉型仍然优先(壁纸图集要铺满)
    assert target_images("100+张4K壁纸", 20) == 6
    # 普通选题保持克制
    assert target_images("恋爱年龄差测试入口", 5) == 2
    # 没有可用图
    assert target_images("某资料", 0) == 0


# ---------------- pushed_accounts 双格式解析 ----------------
def test_parse_pushed_accepts_bare_ids():
    from core import db as _db

    assert _db.parse_pushed("1") == {1: ""}
    assert _db.parse_pushed("1,2") == {1: "", 2: ""}


def test_parse_pushed_accepts_colon_format():
    """历史写法 "号id:草稿id" 必须认 —— 漏掉它等于"这篇没投过"。"""
    from core import db as _db

    assert _db.parse_pushed("1:100000051,2:100000847") == {
        1: "100000051", 2: "100000847"}


def test_parse_pushed_handles_mixed_and_dirty():
    """库里两种写法混着存, 还有空段/空格。"""
    from core import db as _db

    got = _db.parse_pushed(" 1:100000051 , 2 ,, 3: ")
    assert got == {1: "100000051", 2: "", 3: ""}


def test_parse_pushed_ignores_garbage():
    from core import db as _db

    assert _db.parse_pushed("abc,1,x:2") == {1: ""}


def test_pushed_ids_and_empty():
    from core import db as _db

    assert _db.pushed_ids("1:100000051,2") == {1, 2}
    assert _db.pushed_ids("") == set()
    assert _db.pushed_ids(None) == set()


# ---------------- mark_pushed: 唯一的登记入口 ----------------
def test_mark_pushed_is_idempotent(tmp_path, monkeypatch):
    """同一个号重复登记只更新草稿 id, 不会写出两遍。"""
    from config.settings import settings
    from core import db as _db

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    t = _db.Task(article_id=1, variant_no=1, style="practical", theme="green",
                 mode="rewrite", account_id=0, kind="resource",
                 src_title="a", new_title="b", src_url="")
    _db.upsert_task(t)
    tid = _db.get_task(1, 1)["id"]
    _db.mark_pushed(tid, 2, "m1")
    _db.mark_pushed(tid, 2, "m1")
    raw = _db.get_task(1, 1)["pushed_accounts"]
    assert raw == "2:m1"
    assert _db.pushed_ids(raw) == {2}


def test_mark_pushed_accumulates_across_accounts(tmp_path, monkeypatch):
    from config.settings import settings
    from core import db as _db

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    t = _db.Task(article_id=1, variant_no=1, style="practical", theme="green",
                 mode="rewrite", account_id=0, kind="resource",
                 src_title="a", new_title="b", src_url="")
    _db.upsert_task(t)
    tid = _db.get_task(1, 1)["id"]
    _db.mark_pushed(tid, 1, "m1")
    _db.mark_pushed(tid, 2, "m2")
    got = _db.parse_pushed(_db.get_task(1, 1)["pushed_accounts"])
    assert got == {1: "m1", 2: "m2"}, "第二个号不能覆盖第一个号的投放事实"


def test_mark_pushed_keeps_legacy_entries(tmp_path, monkeypatch):
    """老记录(裸 id / 带草稿 id)混着存时, 登记新号不能把它们冲掉。"""
    from config.settings import settings
    from core import db as _db

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    t = _db.Task(article_id=1, variant_no=1, style="practical", theme="green",
                 mode="rewrite", account_id=0, kind="resource",
                 src_title="a", new_title="b", src_url="")
    _db.upsert_task(t)
    tid = _db.get_task(1, 1)["id"]
    with _db.session() as c:
        c.execute("UPDATE rewrite_tasks SET pushed_accounts='1:100000051,2' WHERE id=?",
                  (tid,))
        c.commit()
    _db.mark_pushed(tid, 3, "m3")
    got = _db.parse_pushed(_db.get_task(1, 1)["pushed_accounts"])
    assert got == {1: "100000051", 2: "", 3: "m3"}
