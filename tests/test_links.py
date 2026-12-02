"""网盘链接归属: 任何一条不是我们的链接都不许进稿, 更不许进草稿箱。

这组用例守的是**唯一变现入口**。踩过的真实坑:
  * find_urls 只认 http(s):// —— 实测 8 种真实写法里 5 种完全看不见
    ("pan.quark.cn/s/xxx 提取码 1234" 这种最常见), 于是换链换不掉、审计也查不出;
  * redian 的 my_pan_urls 里有 23 条存的是报错文本 "⚠️源分享已被封(41031),未转存",
    它 truthy 但不是链接 → 决策层不拦截、换链把它当替换目标 → 稿子写进一段报错;
  * 审计只扫正文, 不扫标题和摘要。
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

import main as cli
from core.constants import find_pan_urls, is_pan_url, normalize_pan, pan_identity
from core.db import DraftSource, Task
from pipeline import link_swap
from publishers.mp_editor_snapshot import EditorItem
from publishers.mp_link_targets import LinkAudit, LinkError, canonical_body
from publishers.mp_publish_links import audit_item
from sources.redian_source import _split_links

MINE = "https://pan.quark.cn/s/5433e7a8a3b3"
OTHER = "https://pan.quark.cn/s/91ccef84d2fa"
WARN = "⚠️源分享已被封(41031),未转存"


class TestLooseRecognition(unittest.TestCase):
    def test_forms_that_find_urls_cannot_see(self):
        """这几种写法 find_urls 一条都抓不到, 必须由 find_pan_urls 兜住。"""
        cases = {
            "pan.quark.cn/s/abc123 提取码 1234": "pan.quark.cn/s/abc123",
            "www.pan.baidu.com/s/1AbCd": "www.pan.baidu.com/s/1AbCd",
            "https：//pan.quark.cn/s/abc": "pan.quark.cn/s/abc",
            "链接：pan.baidu.com/s/1xyz?pwd=k9m2": "pan.baidu.com/s/1xyz?pwd=k9m2",
            "ｈｔｔｐｓ://pan.quark.cn/s/abc": "pan.quark.cn/s/abc",
            "xxx.lanzoux.com/iABC123": "xxx.lanzoux.com/iABC123",
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                got = find_pan_urls(text)
                self.assertIn(want, got, f"漏检: {text} → {got}")

    def test_upstream_domain_fragment_still_matched(self):
        """蓝奏云的真实域名是 xxx.lanzou*.com —— 不能因为 PAN_HOSTS 里只写了
        片段 'lanzou' 就整类漏掉(蓝奏云是资源号最常用的盘之一)。"""
        self.assertTrue(find_pan_urls("lanzou.com/s/abc"))
        self.assertTrue(find_pan_urls("abc.lanzoui.com/iXYZ"))

    def test_bare_fragment_is_not_a_link(self):
        """'lanzou' 裸词不能被当成链接, 否则替换会误伤正文。"""
        self.assertEqual(find_pan_urls("lanzou 这个词不该算链接"), [])

    def test_trailing_punctuation_stripped(self):
        got = find_pan_urls("https://pan.quark.cn/s/abc。下载后建议")
        self.assertEqual(got, ["https://pan.quark.cn/s/abc"])

    def test_non_link_error_text_rejected(self):
        self.assertFalse(is_pan_url(WARN))
        self.assertTrue(is_pan_url(MINE))

    def test_normalize_tolerates_writing_variants(self):
        for a, b in [
            (MINE, "pan.quark.cn/s/5433e7a8a3b3"),
            (MINE, "https://pan.quark.cn/s/5433e7a8a3b3/"),
            (MINE, "HTTPS://PAN.QUARK.CN/s/5433e7a8a3b3"),
            (MINE, "www.pan.quark.cn/s/5433e7a8a3b3"),
        ]:
            with self.subTest(a=a, b=b):
                self.assertEqual(normalize_pan(a), normalize_pan(b))


class TestDirtyMyPanUrls(unittest.TestCase):
    def test_split_links_drops_error_text(self):
        self.assertEqual(_split_links(WARN), [])
        self.assertEqual(_split_links(f"{WARN}\n{MINE}"), [MINE])

    def test_swap_does_not_use_error_text_as_target(self):
        """把报错文本当替换目标 → 别人的链接会变成一段报错字。
        过滤之后 mapping 为空, 于是走"无我方链接"分支, leftover 保留(宁可拦下)。"""
        sw = link_swap.swap(f"资源在 {OTHER} 自取", "", [OTHER], [WARN])
        self.assertEqual(sw.mapping, {})
        self.assertEqual(sw.replaced, 0)
        self.assertEqual(sw.leftover, [OTHER])

    def test_mine_links_filters_garbage(self):
        self.assertEqual(link_swap.mine_links([WARN]), [])
        self.assertEqual(link_swap.mine_links([WARN, MINE]), [MINE])


class TestDecoratedMyPanUrl(unittest.TestCase):
    """redian 的 my_pan_urls 会带装饰文本: "...(提取码 8888) [百度]"。

    装饰是给人看的(百度盘没提取码等于废链), 所以替换时**保留整串**;
    但比对身份时必须先抽出真正的 URL, 否则我自己的链接被判成别人的:
    enforce 换成整串 → 下一轮又抽出裸 URL → 永远残留 → 整篇稿被拒。
    实测 #2431(81.9 分)三版全废, token 白烧。
    """
    DECORATED = "https://pan.baidu.com/s/1d6V2wbaOOV04Kr5lD0lANA (提取码 8888) [百度]"
    BARE = "https://pan.baidu.com/s/1d6V2wbaOOV04Kr5lD0lANA"

    def test_decorated_mine_is_recognized_as_ours(self):
        mine = link_swap.mine_links([self.DECORATED])
        self.assertEqual(mine, [self.DECORATED])
        self.assertTrue(link_swap.is_ours(self.BARE, mine))
        # 书写变体同样认得出来
        self.assertTrue(link_swap.is_ours("pan.baidu.com/s/1d6V2wbaOOV04Kr5lD0lANA", mine))

    def test_enforce_is_noop_when_link_is_ours(self):
        """认得出是自己的 → 不该再动它(动一次就多一次"残留"死循环)。"""
        mine = link_swap.mine_links([self.DECORATED])
        out, n, remain = link_swap.enforce(f"点这里 {self.BARE} 下载", mine)
        self.assertEqual((n, remain), (0, []))
        self.assertIn(self.BARE, out)

    def test_enforce_still_replaces_foreign_link(self):
        """别人的链照样要换掉, 且替换成带提取码的整串(百度盘没码等于废链)。"""
        mine = link_swap.mine_links([self.DECORATED])
        out, n, remain = link_swap.enforce("地址 https://pan.quark.cn/s/91ccef84d2fa", mine)
        self.assertEqual(n, 1)
        self.assertEqual(remain, [])
        self.assertIn("8888", out)
        self.assertNotIn("91ccef84d2fa", out)

    def test_audit_reports_clean(self):
        mine = link_swap.mine_links([self.DECORATED])
        self.assertEqual(link_swap.audit(f"地址 {self.BARE}", mine), [])

    def test_plain_links_still_compare_equal(self):
        self.assertEqual(pan_identity(self.BARE), normalize_pan(self.BARE))


class TestSwapCoversSchemeless(unittest.TestCase):
    def test_schemeless_foreign_link_is_swapped(self):
        """旧实现: find_urls 看不见无 scheme 写法 → 别人的链原样留在正文里。"""
        text = "资源在 pan.quark.cn/s/91ccef84d2fa 提取码 1234 自取"
        sw = link_swap.swap(text, "", [], [MINE], use_placeholder=True)
        self.assertIn("[[LINK:0]]", sw.text)
        self.assertNotIn("91ccef84d2fa", sw.text)
        self.assertEqual(sw.leftover, [])
        # 回填后是我方链接
        final = link_swap.restore_placeholders(sw.text, sw.placeholders)
        self.assertIn(MINE, final)

    def test_known_original_link_maps_to_mine(self):
        sw = link_swap.swap(f"原文 {OTHER}", "", [OTHER], [MINE], use_placeholder=True)
        self.assertEqual(sw.mapping, {OTHER: MINE})
        self.assertIn("[[LINK:0]]", sw.text)

    def test_no_mine_link_keeps_leftover(self):
        """我方一条链接都没有 → 不能假装替换过, leftover 必须暴露出来。"""
        sw = link_swap.swap(f"原文 {OTHER}", "", [OTHER], [], use_placeholder=True)
        self.assertEqual(sw.leftover, [OTHER])


class TestAudit(unittest.TestCase):
    def test_detects_schemeless_foreign(self):
        self.assertEqual(link_swap.audit("看 pan.quark.cn/s/91ccef84d2fa", [MINE]),
                         ["pan.quark.cn/s/91ccef84d2fa"])

    def test_accepts_variants_of_my_link(self):
        for text in (MINE, "pan.quark.cn/s/5433e7a8a3b3",
                     "https://pan.quark.cn/s/5433e7a8a3b3/"):
            with self.subTest(text=text):
                self.assertEqual(link_swap.audit(text, [MINE]), [])

    def test_fullwidth_colon_foreign(self):
        self.assertTrue(link_swap.audit("https：//pan.quark.cn/s/deadbeef", [MINE]))


class TestEnforce(unittest.TestCase):
    def test_replaces_all_foreign_and_keeps_mine(self):
        text = f"A {OTHER} B pan.baidu.com/s/1zzz C {MINE}"
        out, n, remain = link_swap.enforce(text, [MINE])
        self.assertEqual(n, 2)
        self.assertEqual(remain, [])
        self.assertEqual(out, f"A {MINE} B {MINE} C {MINE}")

    def test_no_mine_means_cannot_enforce(self):
        out, n, remain = link_swap.enforce(f"A {OTHER}", [])
        self.assertEqual(n, 0)
        self.assertEqual(out, f"A {OTHER}")
        self.assertEqual(remain, [OTHER])

    def test_repeated_foreign_link_replaced_everywhere(self):
        out, n, remain = link_swap.enforce(f"{OTHER} 和 {OTHER}", [MINE])
        self.assertEqual(n, 2)
        self.assertNotIn("91ccef84d2fa", out)


class TestPushAuditCoversTitleAndDigest(unittest.TestCase):
    def _push(self, **kw):
        from publishers import wechat_draft as wd

        class R:
            status_code = 200

            def json(self):
                return {"access_token": "tk", "expires_in": 7200,
                        "media_id": "m1", "errcode": 0, "errmsg": "ok"}

        def fake_post(url, **k):
            return R()

        class FakeAcct:
            id = 1
            name = "测试号"
            author = ""
            configured = True

        with patch.object(wd, "get_token", return_value="tk"), \
             patch.object(wd, "_acct_required", return_value=FakeAcct()), \
             patch.object(wd, "draft_box_size", return_value=0), \
             patch.object(wd, "_replace_images", side_effect=lambda t, h: (h, 0)), \
             patch.object(wd.requests, "post", fake_post):
            return wd.push_draft(my_links=[MINE], **kw)

    def test_foreign_link_in_title_is_blocked(self):
        from publishers.wechat_draft import DraftError

        with self.assertRaises(DraftError) as cm:
            self._push(title="看这个 pan.quark.cn/s/91ccef84d2fa",
                       html="<p>正文</p>", digest="")
        self.assertIn("标题", str(cm.exception))

    def test_foreign_link_in_digest_is_blocked(self):
        from publishers.wechat_draft import DraftError

        with self.assertRaises(DraftError) as cm:
            self._push(title="正常标题", html="<p>正文</p>",
                       digest="提取 pan.baidu.com/s/1zzz")
        self.assertIn("摘要", str(cm.exception))

    def test_clean_draft_passes(self):
        """我方链接的各种写法都必须放行, 不能把自家稿子误杀。"""
        res = self._push(title="正常标题", html=f"<p>获取 {MINE}</p>", digest="摘要")
        self.assertEqual(res.media_id, "m1")


class TestRunnerEnforce(unittest.TestCase):
    def test_enforce_covers_title_digest_and_items(self):
        from pipeline.rewriter import RewriteOutput, Section
        from pipeline.runner import _enforce_links

        out = RewriteOutput(
            title=f"标题里有 {OTHER}",
            digest=f"摘要 {OTHER}",
            sections=[
                Section(type="paragraph", text=f"正文 {OTHER}"),
                Section(type="list", items=[f"要点 {OTHER}", "要点2"]),
            ],
        )
        n, remain = _enforce_links(out, [MINE])
        self.assertEqual(remain, [])
        self.assertEqual(n, 4)
        self.assertIn(MINE, out.title)
        self.assertIn(MINE, out.digest)
        self.assertIn(MINE, out.sections[0].text)
        self.assertIn(MINE, out.sections[1].items[0])
        # 全文再无他人链接
        joined = " ".join([out.title, out.digest, out.sections[0].text] + out.sections[1].items)
        self.assertEqual(link_swap.audit(joined, [MINE]), [])

    def test_enforce_without_mine_reports_remain(self):
        from pipeline.rewriter import RewriteOutput, Section
        from pipeline.runner import _enforce_links

        out = RewriteOutput(title="t", digest="d",
                            sections=[Section(type="paragraph", text=f"正文 {OTHER}")])
        n, remain = _enforce_links(out, [])
        self.assertEqual(n, 0)
        self.assertEqual(remain, [OTHER])


class TestTaskMyLinksFallback(unittest.TestCase):
    def test_old_row_falls_back_to_redian(self):
        """旧任务行没记 my_links → 回 redian 取, 而不是跳过审计。"""
        import core.db as db

        t = Task(article_id=2148, variant_no=1)
        row = {"my_links": "", "article_id": 2148}
        with patch("sources.redian_source.my_pan_links", return_value=[MINE]):
            got = db.my_links_of(row)
        self.assertEqual(got, [MINE])
        self.assertEqual(t.article_id, 2148)

    def test_nurture_row_has_no_links(self):
        import core.db as db

        row = {"my_links": "", "article_id": -3}
        self.assertIsNone(db.my_links_of(row))


class TestPlaceholderLeftover(unittest.TestCase):
    def test_unknown_index_falls_back_to_our_link(self):
        """模型编出 [[LINK:5]] 时旧实现会把它**原样留在正文里发出去**:
        读者看到一串方括号, 而这条稿的变现入口也没了。"""
        got = link_swap.restore_placeholders(
            "看这里 [[LINK:0]] 和 [[LINK:5]]", {"[[LINK:0]]": MINE})
        self.assertNotIn("LINK", got)
        self.assertEqual(got.count(MINE), 2)

    def test_no_links_means_token_removed(self):
        got = link_swap.restore_placeholders("只有 [[LINK:9]]", {})
        self.assertEqual(got, "只有 ")


class TestEnforceAccumulatesRemain(unittest.TestCase):
    def test_earlier_section_remain_not_lost(self):
        """旧实现每段都覆盖 remain, 第一段有漏网、最后一段干净时会被掩盖。"""
        from pipeline.rewriter import RewriteOutput, Section
        from pipeline.runner import _enforce_links

        out = RewriteOutput(
            title="t", digest="d",
            sections=[
                Section(type="paragraph", text=f"前 {OTHER}"),
                Section(type="paragraph", text="后面没有链接"),
            ],
        )
        n, remain = _enforce_links(out, [])      # 没有我方链接 → 换不掉
        self.assertEqual(n, 0)
        self.assertIn(OTHER, remain)


class TestSchedulerLock(unittest.TestCase):
    """锁测试必须用临时目录。

    ★ 这里踩过真坑: 原先直接读写 `data/scheduler.lock`, 跑一次测试就把
      **正在运行的调度进程**的锁删掉, 下一轮就可能启动第二个实例。
      测试进程和线上进程共享同一个文件系统, 所以必须隔离。
    """

    def test_second_instance_is_rejected(self):
        from pipeline import scheduler as s

        with tempfile.TemporaryDirectory() as d:
            with patch.object(s.settings, "db_path", str(Path(d) / "t.db")):
                try:
                    self.assertTrue(s.acquire_lock())
                    self.assertFalse(s.acquire_lock())
                finally:
                    s.release_lock()

    def test_stale_lock_is_reclaimed(self):
        from pipeline import scheduler as s

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "scheduler.lock"
            p.write_text("999999", encoding="utf-8")     # 不存在的 pid
            with patch.object(s.settings, "db_path", str(Path(d) / "t.db")):
                try:
                    self.assertTrue(s.acquire_lock())
                finally:
                    s.release_lock()


# ---------------- 手工投单篇(mpdraft)也必须过同一道闸 ----------------
def _mp_acct(aid: int = 1):
    from publishers.mp_session import MPAccount

    return MPAccount(id=aid, name=f"号{aid}", token="tk", bizuin=f"b{aid}",
                     cookies={"slave_sid": "s"})


def _prepare(tmp_path, monkeypatch, body: str, my_links: str):
    """造一个 HTML + 一条带 my_links 的任务行, 返回 (路径, mpdraft 参数)。"""
    from types import SimpleNamespace

    from config.settings import settings
    from core import db as _db
    from publishers import mp_store

    html_path = tmp_path / "v1_1_1.html"
    html_path.write_text(f"<html><body>{body}</body></html>", encoding="utf-8")
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(mp_store, "default", lambda: _mp_acct(1))
    monkeypatch.setattr(mp_store, "get",
                        lambda aid: _mp_acct(aid) if aid == 1 else None)
    monkeypatch.setattr("core.accounts.list_accounts", lambda: [])
    with _db.session() as c:
        c.execute("INSERT INTO rewrite_tasks (id, article_id, variant_no,"
                  " new_title, html_path, my_links) VALUES (1, 1, 1, '成稿', ?, ?)",
                  (str(html_path), my_links))
    return html_path, SimpleNamespace(html=str(html_path), title="", digest="",
                                      author="", account=0, force=False)


def test_mpdraft_goes_through_dispatch(tmp_path, monkeypatch):
    """`mpdraft` 必须走 dispatch 统一入口, 不能直连 mp_draft.create_draft。

    ★ 直连 = 绕过链接审计 + 账号归一 + 防重复投。手工投单篇是最容易漏闸的场景
      (自动路径有 runner/scheduler 层层把关, 但手工命令谁都能敲)。
    """
    from publishers import dispatch, mp_draft
    from publishers.wechat_draft import DraftResult

    _p, args = _prepare(tmp_path, monkeypatch, "<p>正常正文</p>", MINE)
    seen: dict = {}
    monkeypatch.setattr(mp_draft, "create_draft",
                        lambda *a, **kw: seen.setdefault("create", 1))
    monkeypatch.setattr(dispatch, "push_draft",
                        lambda **kw: seen.update(dispatch=kw) or DraftResult(
                            media_id="m1", account_id=1, account_name="号A",
                            verified=True, message="ok"))
    assert cli.cmd_mpdraft(args) == 0
    assert "dispatch" in seen, "mpdraft 必须经 dispatch 投放"
    assert "create" not in seen, "直连 create_draft 就是绕过闸门"
    assert seen["dispatch"]["my_links"] == [MINE], "审计白名单要跟着稿件走"


def test_mpdraft_rejects_foreign_link(tmp_path, monkeypatch, capsys):
    """手工稿里混进别人的网盘链 ⇒ 拒绝投放, 且不许真的建了草稿。"""
    from publishers import mp_draft

    _p, args = _prepare(tmp_path, monkeypatch,
                        f"<p>正文里有个链接 {OTHER}</p>", MINE)
    seen: dict = {}
    monkeypatch.setattr(mp_draft, "create_draft",
                        lambda *a, **kw: seen.setdefault("create", 1))
    rc = cli.cmd_mpdraft(args)
    out = capsys.readouterr().out
    assert rc == 1, f"有别人的链接必须拒绝投放, 实际 rc={rc}\n{out}"
    assert "create" not in seen, "被拦下时不许真去建草稿"
    assert "网盘链接" in out, f"报错要说清是链接问题: {out}"


OWNED_SHARE = "https://pan.baidu.com/s/DemoAbC?pwd=abcd"


@pytest.mark.parametrize("content", [
    f'<p><a href="{OWNED_SHARE}">自家资料</a></p>',
    "<p>资料：ＰＡＮ．ＢＡＩＤＵ．ＣＯＭ/s/DemoAbC?pwd=abcd。</p>",
    "<p>资料：ＰＡＮ。ＢＡＩＤＵ｡ＣＯＭ/s/DemoAbC?pwd=abcd！</p>",
    '<p><a href="//pan.baidu.com/s/DemoAbC?pwd=abcd">资料</a></p>',
    "<p>不含链接</p>",
    '<p><img src="https://img.example.test/cover.png" alt="封面"></p>',
    '<p id="tip"><a href="#tip">查看提示</a></p>',
])
def test_publish_allows_exact_own_share_and_passive_content(content: str):
    LinkAudit([f"{OWNED_SHARE} (提取码 abcd)"]).body(content)


@pytest.mark.parametrize("target", [
    "https://pan.baidu.com/s/Other?pwd=abcd",
    "https://pan.baidu.com/s/demoabc?pwd=abcd",
    "http://pan.baidu.com/s/DemoAbC?pwd=abcd",
    "https://pan.baidu.com/s/DemoAbC?pwd=other",
    "https://pan.baidu.com/s/DemoAbC",
    "https://pan.baidu.com/s/DemoAbC?pwd=abcd#other",
    "https://pan.baidu.com/s/DemoAbC?pwd=abcd&amp;next=other",
    "https://pan.baidu.com/s/DemoAbC?pwd=abcd&amp;pwd=abcd",
    "https://pan.baidu.com/s/DemoAbC/extra?pwd=abcd",
    "https://pan.baidu.com/s/DemoAbC资料?pwd=abcd",
    "https://short.example.test/a",
    "https://pan.baidu.com@other.example.test/s/DemoAbC?pwd=abcd",
    "https：//pan.baidu.com/s/DemoAbC?pwd=abcd",
    "pan.baidu.com/s/DemoAbC?pwd=abcd",
    "javascript:void(0)",
])
def test_publish_checks_actual_href_independently_of_display(target: str):
    with pytest.raises(LinkError, match="正文：跳转地址") as exc:
        LinkAudit([OWNED_SHARE]).body(f'<a href="{target}">{OWNED_SHARE}</a>')
    assert target not in str(exc.value)
    assert OWNED_SHARE not in str(exc.value)


@pytest.mark.parametrize("text", [
    "去看看 other.example.test/share。",
    "去看看other。example。test/share",
    "去看看ｏｔｈｅｒ。ｅｘａｍｐｌｅ｡ｔｅｓｔ/share",
    "去看看 ｈｔｔｐｓ：／／ｏｔｈｅｒ．ｅｘａｍｐｌｅ．ｔｅｓｔ／ｓｈａｒｅ",
    "other.example.test/资料",
    "192.0.2.1/share",
    "[2001:db8::1]/share",
    "<span>other.example</span><b>.test/share</b>",
    "https&#58;&#47;&#47;other.example.test/share",
    "https%3A%2F%2Fother%2Eexample%2Etest%2Fshare",
    "https%253A%252F%252Fother%252Eexample%252Etest%252Fshare",
    "https&amp;amp;colon;&amp;amp;sol;&amp;amp;sol;other.example.test/share",
    "other.exa\u200bmple.test/share",
])
def test_publish_blocks_visible_external_addresses(text: str):
    with pytest.raises(LinkError, match="显示文字"):
        LinkAudit([OWNED_SHARE]).body(f"<p>{text}</p>")


@pytest.mark.parametrize("suffix", ["？pwd=other", "？ｐｗｄ＝other", "。/extra", "｡#extra"])
def test_publish_does_not_truncate_a_punctuated_address(suffix: str):
    share = "https://pan.baidu.com/s/DemoAbC"
    with pytest.raises(LinkError, match="显示文字"):
        LinkAudit([share]).body(f"<p>{share}{suffix}</p>")


@pytest.mark.parametrize("content", [
    '<a href="https://other.example.test/"><img src="https://img.example.test/a.png"></a>',
    '<span data-href="https://other.example.test/">资料</span>',
    '<p><span class="mp-link-card">未知卡片</span></p>',
    '<iframe src="https://other.example.test/"></iframe>',
    '<meta http-equiv="refresh" content="0;url=https://other.example.test/">',
    '<a href="#ok" href="https://other.example.test/">重复属性</a>',
    '<img src="java&#10;script:void(0)">',
    '<div style="background: url(https://other.example.test/x)">资料</div>',
])
def test_publish_fails_closed_on_unverified_navigation(content: str):
    with pytest.raises(LinkError, match="正文"):
        LinkAudit([]).body(content)


@pytest.mark.parametrize(("field", "label"), [
    ("title", "标题"), ("digest", "摘要"), ("author", "作者"), ("source_url", "阅读原文"),
])
def test_publish_audits_non_body_fields(field: str, label: str):
    values = dict(title="自家资料", content="<p>正文</p>", digest="", author="", source_url="")
    values[field] = "https://other.example.test/share"
    with pytest.raises(LinkError, match=label):
        audit_item(EditorItem(**values), DraftSource(1, "100", 9, (OWNED_SHARE,)))


# ---------------- 新版编辑器：HTML5 容器与 ProseMirror 渲染层 ----------------
# 2026-11-30 实测（wx.version=20638040）：编辑器用 HTML5 容器排版，libxml2
# 不认这些标签；渲染层还会补一堆纯排版标记。两侧（模型 data.multi_item 与
# 编辑器 ProseMirror）必须能比较相等，同时任何真正改了内容的差异仍要拦下。
_IMG = "https://img.example.test/a.png"


@pytest.mark.parametrize("tag", ["section", "article", "header", "footer", "figure",
                                 "figcaption", "main", "aside", "mark"])
def test_publish_accepts_html5_containers(tag: str):
    """已知安全 HTML5 容器必须放行（原严格解析直接 `Tag X invalid` 全拦）。"""
    LinkAudit([]).body(f"<{tag}><p>正文</p></{tag}>")
    assert f"<{tag}>" in canonical_body(f"<{tag}><p>正文</p></{tag}>")


@pytest.mark.parametrize("content", [
    "<nav>菜单</nav>",
    "<custom-el>x</custom-el>",
    "<video src='https://other.example.test/v'></video>",
    "<p><em>x</p></em>",
    "<p>x</p><!DOCTYPE html>",
    "<?xml version='1.0'?><p>x</p>",
    "<a href='#ok' href='https://other.example.test/'>重复</a>",
])
def test_publish_still_fails_closed_on_unknown_or_broken_structure(content: str):
    """放开的只有白名单容器；未知标签、错嵌套、声明、重复属性照旧拦截。"""
    with pytest.raises(LinkError):
        LinkAudit([]).body(content)


def test_publish_canonical_body_ignores_pm_render_markers():
    """模型侧（无标记）与编辑器渲染侧（补标记）必须比较相等。"""
    model = f'<p><img data-src="{_IMG}" alt="图"></p>'
    rendered = (f'<p><span><img data-src="{_IMG}" src="{_IMG}" alt="图"'
                ' contenteditable="false" class="rich_pages wxw-img"></span>'
                '<img class="ProseMirror-separator" alt="">'
                '<br class="ProseMirror-trailingBreak"></p>')
    list_model = "<ul><li>要点</li></ul>"
    list_rendered = ('<ul class="list-paddingleft-1"><li class="list-paddingleft-3">'
                     "<section>要点</section></li></ul>")
    quote_model = "<blockquote><p>引用</p></blockquote>"
    quote_rendered = "<blockquote><section><p>引用</p></section></blockquote>"
    assert canonical_body(model) == canonical_body(rendered)
    assert canonical_body(list_model) == canonical_body(list_rendered)
    assert canonical_body(quote_model) == canonical_body(quote_rendered)


@pytest.mark.parametrize(("rendered", "same"), [
    # 2026-12-01 实测 16 号 100000136：连续两张图被塞进同一个无属性 span。
    (f'<span><img data-src="{_IMG}" alt="A" contenteditable="false" class="rich_pages wxw-img">'
     f'<img data-src="{_IMG}2" alt="B" contenteditable="false" class="rich_pages wxw-img">'
     '<img class="ProseMirror-separator" alt=""><br class="ProseMirror-trailingBreak"></span>', True),
    # 壳里混了文字 / 锚链接 / 属性 / 图间文字时**不能**剥壳，仍须视为真实差异。
    (f'<span>说明<img data-src="{_IMG}" alt="A"><img data-src="{_IMG}2" alt="B"></span>', False),
    (f'<span><a href="https://other.example.test/"><img data-src="{_IMG}" alt="A"></a>'
     f'<img data-src="{_IMG}2" alt="B"></span>', False),
    (f'<span class="x"><img data-src="{_IMG}" alt="A"><img data-src="{_IMG}2" alt="B"></span>', False),
    (f'<span><img data-src="{_IMG}" alt="A">中间<img data-src="{_IMG}2" alt="B"></span>', False),
])
def test_publish_canonical_body_handles_multi_image_spans(rendered: str, same: bool):
    """只剥「全是图片、无文字、无其它属性」的壳；其余一律保留差异。"""
    model = f'<p><img data-src="{_IMG}" alt="A"><img data-src="{_IMG}2" alt="B"></p>'
    assert (canonical_body(model) == canonical_body(f"<p>{rendered}</p>")) is same


@pytest.mark.parametrize(("left", "right"), [
    # 占位图带真 src：不是编辑器补的占位，不能当渲染标记吞掉
    (f'<p><img data-src="{_IMG}" alt="图"></p>',
     f'<p><img data-src="{_IMG}" alt="图">'
     '<img class="ProseMirror-separator" src="https://other.example.test/x.png" alt=""></p>'),
    # span 里有文字：不是纯图包裹层，不能剥
    (f'<p>文字<img data-src="{_IMG}" alt="图"></p>',
     f'<p><span>文字<img data-src="{_IMG}" alt="图"></span></p>'),
    # 白名单之外的 class 原样保留
    (f'<p><img data-src="{_IMG}" alt="图"></p>',
     f'<p><img data-src="{_IMG}" alt="图" class="rich_pages wxw-img evil"></p>'),
    # 正文文字不同不能靠渲染标记掩盖
    ("<p>正文甲</p>", "<p>正文乙</p>"),
])
def test_publish_canonical_body_keeps_real_differences(left: str, right: str):
    assert canonical_body(left) != canonical_body(right)


def test_publish_canonical_body_ignores_style_type_marker_blocks():
    """2026-12-01 实测 7 号 100000238（wx.version 97475096）：模型末尾的
    `<p><mp-style-type data-value="0"></mp-style-type></p>` 在编辑器里整段消失，
    剥掉标记后只剩空壳 `<p>`，两侧必须比较相等。"""
    model = ('<section><p>正文</p></section>'
             '<p style="text-align:center"><mp-style-type data-value="0"></mp-style-type></p>')
    rendered = '<section><p>正文</p></section>'
    assert canonical_body(model) == canonical_body(rendered)
    LinkAudit([]).body(model)


@pytest.mark.parametrize("content", [
    # 标记带非数字值：不是已知样式枚举，不能当渲染标记放行
    '<p><mp-style-type data-value="x"></mp-style-type></p>',
    # 标记带额外属性：不是已知形态
    '<p><mp-style-type data-value="0" data-url="https://other.example.test/"></mp-style-type></p>',
])
def test_publish_style_type_marker_shape_still_fails_closed(content: str):
    """只放行「纯数字 data-value、无其它属性」的标记形态；其它一律不放。"""
    with pytest.raises(LinkError):
        LinkAudit([]).body(content)
    # 形态不对的标记也不能被当渲染标记剥掉：必须留下可比较的差异。
    assert canonical_body(content).count("mp-style-type") >= 1


@pytest.mark.parametrize(("content", "must_keep"), [
    # 标记里藏了文字
    ('<p><mp-style-type data-value="0">x</mp-style-type></p>', "x"),
    # 标记和真图混在同一个块：不能整块当空壳丢掉
    (f'<p><mp-style-type data-value="0"></mp-style-type><img data-src="{_IMG}" alt="图"></p>', _IMG),
    # 块里有可见文字：剥完标记后不是空块
    ('<p><mp-style-type data-value="0"></mp-style-type>正文</p>', "正文"),
])
def test_publish_style_type_marker_never_hides_block_content(content: str, must_keep: str):
    """只剥「独占空块」的样式标记；块里还有内容时内容必须仍在，不能被一起吞掉。"""
    LinkAudit([]).body(content)  # 无外链，审查通过即可
    bare = canonical_body('<p><mp-style-type data-value="0"></mp-style-type></p>')
    assert canonical_body(content).replace("mp-style-type", "") != bare
    assert must_keep in canonical_body(content)


def test_publish_style_type_marker_block_with_link_is_audited():
    """样式标记所在块里的外链照旧审查：白名单外的链接必须拦下。"""
    with pytest.raises(LinkError, match="跳转地址"):
        LinkAudit([]).body('<p><mp-style-type data-value="0"></mp-style-type>'
                           '<a href="https://other.example.test/x">x</a></p>')


def test_publish_style_type_marker_only_with_numeric_value():
    """`data-value` 只认 0–9999 的纯数字，值不参与外链审查（它只是样式枚举）。"""
    for value in ("0", "1", "42", "9999"):
        LinkAudit([]).body(f'<p><mp-style-type data-value="{value}"></mp-style-type></p>')
    for value in ("", "-1", "1.5", " 1", "0x1", "true"):
        with pytest.raises(LinkError):
            LinkAudit([]).body(f'<p><mp-style-type data-value="{value}"></mp-style-type></p>')


def test_publish_canonical_body_ignores_leaf_text_and_image_spans():
    """2026-12-01 实测 7 号 100000238（wx.version 97475096）：模型侧文字包在
    `<span leaf="">…</span>` 里，图片装在同一个壳里；编辑区侧是裸文字/裸图。"""
    assert canonical_body('<p><span leaf="">甲</span><span leaf="">乙</span></p>') == \
        canonical_body("<p>甲乙</p>")
    assert canonical_body("<p>前<span leaf=\"\">中</span>后</p>") == \
        canonical_body("<p>前中后</p>")
    assert canonical_body(f'<p><span leaf=""><img data-src="{_IMG}" alt="图"></span></p>') == \
        canonical_body(f'<p><img data-src="{_IMG}" alt="图"></p>')


@pytest.mark.parametrize(("left", "right"), [
    # leaf 有非空值：不是已知渲染标记，原样保留
    ('<p><span leaf="1">甲</span></p>', "<p>甲</p>"),
    # 文字 span 里混了图片：不是纯文字壳，不能摊平
    (f'<p><span leaf="">甲<img data-src="{_IMG}" alt="图"></span></p>',
     f'<p>甲<img data-src="{_IMG}" alt="图"></p>'),
    # 无 leaf 的纯文字 span：编辑器不会摊平，不能在此吞掉
    ('<p><span>甲</span></p>', "<p>甲</p>"),
])
def test_publish_canonical_body_keeps_unconfirmed_leaf_spans(left: str, right: str):
    assert canonical_body(left) != canonical_body(right)


def test_publish_canonical_body_keeps_styled_empty_p_blocks():
    """未知属性的空块（带 class/id/data-*）不能被当纯样式空段吞掉。"""
    for attrs in ('class="x"', 'id="y"', 'data-foo="1"', 'style="color:red" dir="rtl"'):
        assert canonical_body(f'<p {attrs}></p>') != canonical_body("<div></div>")


def test_publish_canonical_body_ignores_li_continuation_sections():
    """2026-12-02 实测 7 号 100000247（wx.version 29252160）：列表项里粗体之后的
    续行文字在编辑器侧被包进同级无属性 `<section>`，模型侧是 `strong` 的 tail。
    同版 16 号 100000162 还实测了另一种：整段行内内容（文字+粗体混排）被包壳，
    模型侧这段文字是父节点文字、粗体再单独包 `<span leaf="">`。只剥这一种；
    带属性、含块级内容、出现在其它容器里的 section 仍保留差异。"""
    model = "<ul><li><strong>要点</strong>续行一</li><li><strong>要点二</strong></li></ul>"
    rendered = ("<ul><li><strong>要点</strong><section>续行一</section></li>"
                "<li><strong>要点二</strong><section></section></li></ul>")
    assert canonical_body(model) == canonical_body(rendered)
    # 文字接回位置正确：前后兄弟的相对顺序不能变。模型侧这里的「前」「尾」
    # 都是裸文字（编辑器会把裸文字包进 span），所以用 span 写法对照。
    assert canonical_body("<ul><li><span leaf=\"\">前</span><strong>中</strong>"
                          "<section>后</section><span leaf=\"\">尾</span></li></ul>") == \
        canonical_body("<ul><li><span leaf=\"\">前</span><strong>中</strong>"
                       "<span leaf=\"\">后尾</span></li></ul>")
    # 文字+行内元素混排被整段包壳时，模型侧开头文字是父节点文字（编辑器再包
    # `<span leaf="">`），不能靠比对去猜。拆壳只把子节点插回，开头文字仍留在
    # 父节点文字里，所以模型侧也必须写父节点文字才对得上。
    assert canonical_body(
        "<ul><li>适合<strong>学习</strong>的人，也适合<b>上班族</b>。</li></ul>"
    ) == canonical_body(
        "<ul><li><section>适合<strong>学习</strong>的人，也适合<b>上班族</b>。</section></li></ul>")
    # 上一步把开头文字一并压进 strong：模型必须有同样的 span 壳才相等
    assert canonical_body(
        '<ul><li><span leaf=""><strong>学习</strong></span>的人</li></ul>'
    ) == canonical_body(
        '<ul><li><section><span leaf=""><strong>学习</strong></span>的人</section></li></ul>')


@pytest.mark.parametrize("rendered", [
    # section 带属性：不是已知渲染标记
    '<ul><li><strong>要点</strong><section class="x">续行</section></li></ul>',
    # section 里还有子元素（图片/段落）：不是纯文字续行包裹
    "<ul><li><strong>要点</strong><section><p>续行</p></section></li></ul>",
    # section 出现在段落等其它容器里：不在已实测的 li/blockquote 范围
    "<p><strong>要点</strong><section>续行</section></p>",
])
def test_publish_canonical_body_keeps_unconfirmed_continuation_sections(rendered: str):
    model = "<ul><li><strong>要点</strong>续行</li></ul>"
    assert canonical_body(model) != canonical_body(rendered)


def test_publish_continuation_section_link_still_audited():
    """续行 section 里若藏了外链，正文审查仍必须先拦下（归一化在审查之后）。"""
    with pytest.raises(LinkError):
        LinkAudit([]).body('<ul><li><strong>要点</strong>'
                           '<section>见 <a href="https://other.example.test/x">这里</a>'
                           "</section></li></ul>")



def test_publish_leaf_span_attribute_still_audited():
    """leaf 只认空值；其它值仍按未核实编辑属性拦截。"""
    LinkAudit([]).body('<p><span leaf="">甲</span></p>')
    with pytest.raises(LinkError):
        LinkAudit([]).body('<p><span leaf="1">甲</span></p>')


def test_publish_audits_rendered_editor_content():
    """渲染标记不影响审查：我方链接放行，别人的链接仍拦截。"""
    owned = "https://pan.baidu.com/s/DemoAbC?pwd=abcd"
    rendered = (f'<section><p>正文 <a href="{owned}">资料</a></p>'
                f'<p><span><img data-src="{_IMG}" src="{_IMG}" alt="图"'
                ' contenteditable="false" class="rich_pages wxw-img"></span>'
                '<img class="ProseMirror-separator" alt="">'
                '<br class="ProseMirror-trailingBreak"></p>'
                '<ul class="list-paddingleft-1"><li><section>要点</section></li></ul></section>')
    LinkAudit([owned]).body(rendered)
    with pytest.raises(LinkError, match="跳转地址"):
        LinkAudit([owned]).body(rendered.replace(owned, "https://other.example.test/x"))


@pytest.mark.parametrize(("content", "reason"), [
    # img 的 contenteditable 是已知属性，但只允许 "false"（编辑器渲染层会加）
    ('<p><img src="https://img.example.test/a.png" contenteditable="true"></p>', "编辑属性"),
    # 其它标签上的 contenteditable 根本不在允许属性里
    ('<p contenteditable="true">正文</p>', "导航属性或组件"),
])
def test_publish_rejects_unverified_contenteditable(content: str, reason: str):
    with pytest.raises(LinkError, match=reason):
        LinkAudit([]).body(content)


if __name__ == "__main__":
    unittest.main()


# ---------------- 盘名标签校正 / 重复链接去重 ----------------
class TestNormalizeLabels:
    def test_wrong_brand_is_rewritten_to_real_host(self):
        """原文写「迅雷网盘」但链接是夸克 → 必须改成「夸克网盘」。"""
        out, n = link_swap.normalize_labels("迅雷网盘：https://pan.quark.cn/s/abc")
        assert out == "夸克网盘：https://pan.quark.cn/s/abc"
        assert n == 1

    def test_baidu_label_on_quark_link_is_fixed(self):
        out, _ = link_swap.normalize_labels("百度网盘：pan.quark.cn/s/abc123")
        assert out.startswith("夸克网盘：")

    def test_correct_label_is_left_alone(self):
        text = "夸克网盘：https://pan.quark.cn/s/abc"
        out, n = link_swap.normalize_labels(text)
        assert out == text and n == 0

    def test_duplicate_link_across_paragraphs_is_dropped(self):
        """同一篇里同一条链接贴两遍（获取方式 + 文末）只留第一处。"""
        seen: set[str] = set()
        first, n1 = link_swap.normalize_labels(
            "夸克网盘：https://pan.quark.cn/s/abc", seen)
        second, n2 = link_swap.normalize_labels(
            "迅雷网盘：https://pan.quark.cn/s/abc", seen)
        assert "pan.quark.cn/s/abc" in first and n1 == 0
        assert second == "" and n2 == 1

    def test_two_different_links_are_both_kept(self):
        seen: set[str] = set()
        a, _ = link_swap.normalize_labels("夸克网盘：https://pan.quark.cn/s/abc", seen)
        b, _ = link_swap.normalize_labels("百度网盘：https://pan.baidu.com/s/xyz", seen)
        assert "pan.quark.cn" in a and "pan.baidu.com" in b

    def test_punctuation_only_remnant_becomes_empty(self):
        seen = {link_swap.normalize_pan("https://pan.quark.cn/s/abc")}
        out, n = link_swap.normalize_labels("夸克网盘：https://pan.quark.cn/s/abc。", seen)
        assert out == "" and n == 1


def test_runner_normalize_links_works_across_sections():
    """一条链接分在两段（获取方式 + 文末）时，要跨段去重。"""
    from pipeline import runner
    from pipeline.rewriter import RewriteOutput, Section

    out = RewriteOutput(title="t", digest="", sections=[
        Section(type="paragraph", text="夸克网盘：https://pan.quark.cn/s/abc"),
        Section(type="paragraph", text="迅雷网盘：https://pan.quark.cn/s/abc"),
    ])
    n = runner._normalize_links(out)
    assert n == 1
    assert "pan.quark.cn" in out.sections[0].text
    assert out.sections[1].text == ""


def test_clean_dangling_link_intro():
    """模型写「另一个备用入口是。」却没给第二个链接 —— 不能留着断头句。"""
    text = "下载走夸克网盘，链接在这里：https://pan.quark.cn/s/x。另一个备用入口是。"
    out, n = link_swap.clean_dangling_links(text)
    assert n == 1
    assert "备用入口" not in out
    assert "pan.quark.cn/s/x" in out


def test_clean_dangling_keeps_real_headings():
    """「获取方式：」可能是正常小标题，后面下一段才是链接，不能删。"""
    for text in ("获取方式：", "入口在这。", "备用链接：https://pan.quark.cn/s/x"):
        out, n = link_swap.clean_dangling_links(text)
        assert n == 0 and out == text


def test_wrong_brand_keeps_pan_kind_when_rewriting():
    """「阿里云盘：」不能只把品牌词换掉（会变成「夸克：」，丢了“网盘”）。"""
    out, _ = link_swap.normalize_labels("阿里云盘：https://pan.quark.cn/s/abc")
    assert out == "夸克网盘：https://pan.quark.cn/s/abc"
