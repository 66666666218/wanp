"""投放路由层测试(全离线, 不发任何真实请求)。

覆盖 2026-10-22 架构审查补上的「能力路由」:

    改动前: 6 个自动投放点全写死 wechat_draft(官方 API, 要 AppSecret),
            而实测 accounts 表 0 行 ⇒ 自动投放一律撞 NotConfigured,
            唯一能用的 mp 后台(cookie)只有手工命令有入口。
    改动后: 有 AppSecret 走官方, 只有 cookie 走 mp 后台, 都没有才报错。

这里钉住四件事:
  1. 三条分支各自走对;
  2. **指定了不存在的号不许退回默认号**(否则会把稿投进错的账号);
  3. **链接审计在路由之上, 走 cookie 路线也不能绕过**;
  4. 两条路线的返回值对调用方是同一种东西(media_id/message/account_name)。
"""
from __future__ import annotations

import pytest

from config.settings import settings
from core.accounts import Account
from publishers import dispatch, mp_draft, mp_store
from publishers.mp_session import MPAccount
from publishers.wechat_draft import DraftError, DraftResult, NotConfigured


# ---------------------------------------------------------------- 造数据
def _official(aid: int = 1, configured: bool = True) -> Account:
    return Account(
        id=aid, name=f"官方号{aid}",
        appid=f"wx{aid}" if configured else "",
        appsecret="secret" if configured else "",
        author="", enabled=True, is_default=False, note="", source="db",
    )


def _mp(aid: int = 1) -> MPAccount:
    return MPAccount(id=aid, name=f"号{aid}", token="tk", bizuin="456",
                     cookies={"slave_sid": "x"})


@pytest.fixture
def no_official(monkeypatch):
    """默认号：没有任何官方凭证(复刻 accounts 表 0 行的现状)。"""
    monkeypatch.setattr(dispatch._accounts, "default_account", lambda: None)
    monkeypatch.setattr(dispatch._accounts, "get", lambda aid: None)


@pytest.fixture
def with_cookie(monkeypatch, no_official):
    """补上 mp 后台登录态。"""
    monkeypatch.setattr(dispatch.mp_store, "default", lambda: _mp(1))
    monkeypatch.setattr(dispatch.mp_store, "get", lambda aid: _mp(aid) if aid == 1 else None)


@pytest.fixture
def cookie_push(monkeypatch):
    """拦掉真正建草稿, 记录调用参数。"""
    seen: dict = {}

    def fake_create(acct, title, html, digest="", author="", cover_url="", allow_browser=True):
        seen.update(acct=acct, title=title, html=html, digest=digest,
                    author=author, cover_url=cover_url)
        return mp_draft.DraftResult(ok=True, media_id="mid_cookie_1", via="http")

    monkeypatch.setattr(dispatch.mp_draft, "create_draft", fake_create)
    return seen


# ---------------------------------------------------------------- 路由三分支
def test_route_prefers_official_when_secret_present(monkeypatch):
    """有 AppSecret 就走官方 API —— 合规、有容量预检, 是首选。"""
    monkeypatch.setattr(dispatch._accounts, "default_account", lambda: _official(1, True))
    assert dispatch.route_of() == dispatch.ROUTE_OFFICIAL


def test_route_falls_back_to_cookie_when_no_secret(with_cookie):
    """没有 AppSecret 但有 cookie ⇒ 必须走 mp 后台, 不能报"未配置"。

    这就是改动前最致命的地方: 用户两个号都能登录、都能建草稿,
    但自动投放全军覆没, 因为代码只认官方那一条路。
    """
    assert dispatch.route_of() == dispatch.ROUTE_COOKIE


def test_route_empty_when_neither(no_official, monkeypatch):
    monkeypatch.setattr(dispatch.mp_store, "default", lambda: None)
    assert dispatch.route_of() == ""
    with pytest.raises(NotConfigured) as ei:
        dispatch.push_draft("标题", "<p>正文</p>")
    msg = str(ei.value)
    assert "AppSecret" in msg and "mplogin" in msg, "报错必须同时给出两条补救路径"


def test_explicit_missing_account_does_not_fall_back(with_cookie):
    """指定了一个没登录态的号 ⇒ 报错, 绝不悄悄投到默认号。

    ★ accounts.resolve() 的语义是"取不到就退回默认", 用在投放上会把稿子
      投进别人的草稿箱。所以路由层单独用 get(), 不用 resolve()。
    """
    assert dispatch.route_of(99) == ""
    with pytest.raises(NotConfigured):
        dispatch.push_draft("标题", "<p>正文</p>", account_id=99)


# ---------------------------------------------------------------- 审计铁律
def test_cookie_route_still_audits_links(with_cookie, cookie_push):
    """走 mp 后台这条"另一套实现"时, 外链一样要被拒。

    审计只在 wechat_draft 内部做过, 如果路由层不补一刀,
    cookie 路线就成了绕过第四道闸(投放前审计)的后门。
    """
    with pytest.raises(DraftError) as ei:
        dispatch.push_draft(
            "标题", '<p><a href="https://pan.quark.cn/s/OTHER">取</a></p>',
            my_links=["https://pan.quark.cn/s/mine"],
        )
    assert "不是你的网盘链接" in str(ei.value)
    assert cookie_push == {}, "被审计拦下时不该真的调建草稿接口"


def test_audit_scans_digest_too(with_cookie, cookie_push):
    """摘要也要扫 —— 摘要是分享卡片上直接露出来的那一行。"""
    with pytest.raises(DraftError):
        dispatch.push_draft(
            "标题", "<p>正文干净</p>",
            digest="资源在 https://pan.quark.cn/s/OTHER",
            my_links=["https://pan.quark.cn/s/mine"],
        )


# ---------------------------------------------------------------- 返回值统一
def test_cookie_route_returns_unified_result(with_cookie, cookie_push):
    """调用方只认 media_id/message/account_name —— 两条路必须长得一样。"""
    res = dispatch.push_draft(
        "标题X", "<p>正文X</p>", digest="摘要X",
        my_links=["https://pan.quark.cn/s/mine"],
    )
    assert isinstance(res, DraftResult), "返回值类型必须和官方路一致, 否则调用方要分叉"
    assert res.media_id == "mid_cookie_1"
    assert res.account_name == "号1"
    assert res.account_id == 1
    assert "草稿" in res.message
    assert cookie_push["title"] == "标题X"


def test_cookie_failure_raises_draft_error(monkeypatch, with_cookie):
    """mp 后台用 ok=False 表达失败, 上层用异常 —— 翻译必须在这里做掉。"""
    monkeypatch.setattr(
        dispatch.mp_draft, "create_draft",
        lambda *a, **kw: mp_draft.DraftResult(ok=False, step="登录态", error="cookie 失效",
                                             hint="重新扫码"),
    )
    with pytest.raises(DraftError) as ei:
        dispatch.push_draft("标题", "<p>正文</p>")
    assert "cookie 失效" in str(ei.value)


def test_cookie_dry_run_never_pushes(with_cookie, cookie_push):
    """dry_run 在 cookie 路线上也要真的"只预演" —— 不能因为那边没有 dry-run
       参数就当普通投放跑掉。"""
    res = dispatch.push_draft("标题", "<p>正文</p>", dry_run=True)
    assert cookie_push == {}, "dry-run 竟然真的调了建草稿接口"
    assert "[dry-run]" in res.message
    assert res.media_id == ""


def test_cover_url_unescapes_html_entities():
    """封面 URL 常从 HTML 抠出来, 带 &amp; 直传等于给微信一个坏地址。"""
    assert dispatch._cover_url(None, "https://mmbiz.qpic.cn/x?a=1&amp;b=2") \
        == "https://mmbiz.qpic.cn/x?a=1&b=2"
    assert dispatch._cover_url(None, "") == ""


# ---------------------------------------------------------------- 防重复投
def test_duplicate_push_same_account_blocked(monkeypatch, with_cookie, cookie_push):
    """同一个号重复建会白占草稿箱额度, 后台也难分辨新旧 —— 必须拦。"""
    monkeypatch.setattr(dispatch, "_pushed_to", lambda s: {1})
    with pytest.raises(DraftError) as ei:
        dispatch.push_draft("标题", "<p>正文</p>", account_id=1, source="/out/v1.html")
    assert "已经投过" in str(ei.value)
    assert cookie_push == {}, "被拦下时不该真的调建草稿接口"


def test_duplicate_push_other_account_allowed(monkeypatch, with_cookie, cookie_push):
    """投过号2 ≠ 投过号1。多号分发是正常需求, 不能一刀切。"""
    monkeypatch.setattr(dispatch, "_pushed_to", lambda s: {2})
    res = dispatch.push_draft("标题", "<p>正文</p>", account_id=1, source="/out/v1.html")
    assert res.media_id == "mid_cookie_1"


def test_force_allows_duplicate(monkeypatch, with_cookie, cookie_push):
    """确实要在同一个号再建一份时, force=True 必须放行。"""
    monkeypatch.setattr(dispatch, "_pushed_to", lambda s: {1})
    res = dispatch.push_draft("标题", "<p>正文</p>", account_id=1,
                              source="/out/v1.html", force=True)
    assert res.media_id == "mid_cookie_1"


def test_no_source_skips_duplicate_check(monkeypatch, with_cookie, cookie_push):
    """没给 source 就不查库 —— 保持向后兼容, 老调用方不传也不会突然被拦。"""
    monkeypatch.setattr(dispatch, "_pushed_to", lambda s: {1})
    res = dispatch.push_draft("标题", "<p>正文</p>", account_id=1)
    assert res.media_id == "mid_cookie_1"


def test_pushed_to_reads_real_db(tmp_path, monkeypatch):
    """_pushed_to 从 rewrite_tasks.pushed_accounts 反查, 不是猜的。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    from core import db as _db

    t = _db.Task(article_id=1, variant_no=1, style="practical", theme="green",
                 mode="rewrite", account_id=1, kind="resource",
                 src_title="原文", new_title="成稿", src_url="")
    t.html_path = "/out/a.html"
    _db.upsert_task(t)
    with _db.session() as c:
        c.execute("UPDATE rewrite_tasks SET pushed_accounts='1,3' WHERE html_path=?",
                  ("/out/a.html",))
        c.commit()
    assert dispatch._pushed_to("/out/a.html") == {1, 3}
    assert dispatch._pushed_to("/out/other.html") == set()


def test_prefer_official_forces_route(monkeypatch, with_cookie):
    """排障时能强制指定路线。"""
    monkeypatch.setattr(dispatch._accounts, "default_account", lambda: _official(1, True))
    assert dispatch.route_of() == dispatch.ROUTE_OFFICIAL
    # prefer=cookie 时应该跳过官方路, 走 mp 后台
    fired = {}
    monkeypatch.setattr(dispatch.mp_draft, "create_draft",
                        lambda *a, **kw: (fired.update(ok=1),
                                          mp_draft.DraftResult(ok=True, media_id="m",
                                                               via="http"))[1])
    dispatch.push_draft("t", "<p>x</p>", prefer=dispatch.ROUTE_COOKIE)
    assert fired.get("ok") == 1


# ------------------------------------------------ 正文本地图 → 微信 CDN
def test_upload_body_images_replaces_local_path(tmp_path, monkeypatch):
    """本地图必须换成 CDN 链接再投, 否则手机上就是裂图。

    抖音等外站源没有原图, pipeline 会生成一张本地"内容速览卡";
    mp_draft 把 HTML 原样塞进 content0, 本地路径微信根本访问不到。
    """
    p = tmp_path / "card.jpg"
    p.write_bytes(b"\xff\xd8\xff\xd9")
    html = f'<p>正文</p><img src="{p}" style="w" /><p>结尾</p>'
    seen = {}

    def fake_upload(acct, img, filename="img.png"):
        seen["name"] = filename
        return mp_draft.DraftResult(ok=True, media_id="https://mmbiz.qpic.cn/x.jpg")

    monkeypatch.setattr(dispatch.mp_draft, "upload_image", fake_upload)
    out, ok, fail = dispatch._upload_body_images(_mp(1), html)
    assert (ok, fail) == (1, 0)
    assert "mmbiz.qpic.cn" in out
    assert str(p) not in out
    assert seen["name"] == "card.jpg"


def test_upload_body_images_leaves_network_urls_alone():
    """外链不碰 —— 原图本来就是 mmbiz 自家 CDN, 传一遍纯浪费且会改写外链。"""
    html = ('<img src="https://mmbiz.qpic.cn/a.jpg" />'
            '<img src="//mmbiz.qpic.cn/b.jpg" />'
            '<img src="data:image/png;base64,AAAA" />')
    out, ok, fail = dispatch._upload_body_images(None, html)
    assert (ok, fail) == (0, 0)
    assert out == html


def test_upload_body_images_missing_file_is_removed(tmp_path):
    """传不上去的图必须从正文删掉, 不留裂图。

    ★ 踩过的坑: 早先只在日志里记一句"会是裂图"就照投, 结果草稿里出现一个
      裂图图标 —— 比没有图更难看, 而且完全看不出是接口问题还是网络问题。
    """
    html = '<p>前</p><img src="%s" /><p>后</p>' % (tmp_path / "nope.jpg")
    out, ok, fail = dispatch._upload_body_images(None, html)
    assert (ok, fail) == (0, 1)
    assert "<img" not in out
    assert "前" in out and "后" in out


def test_upload_body_images_rejects_non_url_result(tmp_path, monkeypatch):
    """接口若返回 fileid 之类的非网址(微信改过接口), 按失败处理 —— 否则照样是裂图。"""
    p = tmp_path / "a.jpg"
    p.write_bytes(b"\xff\xd8\xff\xd9")
    monkeypatch.setattr(dispatch.mp_draft, "upload_image",
                        lambda *a, **kw: mp_draft.DraftResult(ok=True, media_id="100000858"))
    out, ok, fail = dispatch._upload_body_images(None, f'<img src="{p}" />')
    assert (ok, fail) == (0, 1)
    assert "<img" not in out


def test_upload_body_images_partial_failure_keeps_good_one(tmp_path, monkeypatch):
    """一张成一张败: 成的那张必须换掉, 不能因为有一张失败就整体放弃。"""
    good = tmp_path / "good.jpg"
    good.write_bytes(b"\xff\xd8\xff\xd9")
    bad = tmp_path / "bad.jpg"          # 故意不创建
    html = f'<img src="{good}" /><img src="{bad}" />'
    monkeypatch.setattr(dispatch.mp_draft, "upload_image",
                        lambda *a, **kw: mp_draft.DraftResult(
                            ok=True, media_id="https://mmbiz.qpic.cn/ok.jpg"))
    out, ok, fail = dispatch._upload_body_images(None, html)
    assert (ok, fail) == (1, 1)
    assert "mmbiz.qpic.cn/ok.jpg" in out


def test_cookie_route_transports_local_images(monkeypatch, with_cookie, tmp_path):
    """端到端: 走 cookie 路线时, 交给 mp_draft 的 html 里已经没有本地路径。"""
    p = tmp_path / "card.jpg"
    p.write_bytes(b"\xff\xd8\xff\xd9")
    monkeypatch.setattr(dispatch.mp_draft, "upload_image",
                        lambda *a, **kw: mp_draft.DraftResult(
                            ok=True, media_id="https://mmbiz.qpic.cn/c.jpg"))
    got = {}

    def fake_create(acct, title, content_html, **kw):
        got["html"] = content_html
        return mp_draft.DraftResult(ok=True, media_id="mid", via="http")

    monkeypatch.setattr(dispatch.mp_draft, "create_draft", fake_create)
    dispatch.push_draft("标题", f'<p>x</p><img src="{p}" />', account_id=1)
    assert str(p) not in got["html"]
    assert "mmbiz.qpic.cn/c.jpg" in got["html"]


def test_pushed_to_reads_legacy_colon_format(tmp_path, monkeypatch):
    """库里历史记录写的是 "2:100000847", 也必须算"投过 2 号"。

    ★ 这是真漏过的 bug: `_pushed_to` 以前自己写 `x.strip().isdigit()`,
      带冒号的整条被丢掉 ⇒ 那两条历史记录对防重复完全隐形,
      同一篇再投一次也拦不住。
    """
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    from core import db as _db

    t = _db.Task(article_id=9, variant_no=1, style="practical", theme="green",
                 mode="rewrite", account_id=2, kind="resource",
                 src_title="原文", new_title="成稿", src_url="")
    t.html_path = "/out/legacy.html"
    _db.upsert_task(t)
    with _db.session() as c:
        c.execute("UPDATE rewrite_tasks SET pushed_accounts='1:100000051,2:100000847' "
                  "WHERE html_path=?", ("/out/legacy.html",))
        c.commit()
    assert dispatch._pushed_to("/out/legacy.html") == {1, 2}


# ---------------------------------------------------------------- 内容红线
def test_content_redline_blocks_push(with_cookie):
    """源标题放行 ≠ 成稿标题放行: 批量投放必须再扫一次内容红线。"""
    with pytest.raises(DraftError, match="内容红线"):
        dispatch.push_draft("388页《高性价比人生指南》电子版", "<p>正文</p>")


def test_content_redline_allows_normal_title(with_cookie, cookie_push):
    res = dispatch.push_draft("2026工作计划Excel模板", "<p>正文</p>")
    assert res.media_id


def test_cookie_route_falls_back_to_title_cover(monkeypatch, with_cookie,
                                                cookie_push, tmp_path):
    """没有可用封面时，按**标题**生成并上传 —— 绝不借草稿箱里的任意封面。

    ★ 旧实现借同号草稿箱封面，实测把「汽水音乐下载」配给了「手机灰度模式」、
      把别的号的关注横幅配给了 Win11 镜像稿。封面必须和本文标题对得上。
    """
    from pipeline import cover_pick

    p = tmp_path / "cover.jpg"
    p.write_bytes(b"\xff\xd8\xff\xd9")
    made = {}

    def fake_make(title, subtitle="", key=""):
        made["title"] = title
        return str(p)

    monkeypatch.setattr(cover_pick, "make_cover_file", fake_make)
    monkeypatch.setattr(dispatch.mp_draft, "pick_account_cover",
                        lambda *a, **k: pytest.fail("不该借草稿箱封面"))
    monkeypatch.setattr(
        dispatch.mp_draft, "upload_cdn_image",
        lambda acct, data, name="img.jpg", **kw: mp_draft.DraftResult(
            ok=True, media_id="https://mmbiz.qpic.cn/title-cover.jpg"))
    res = dispatch.push_draft("标题X", "<p>正文X</p>", cover="")
    assert res.media_id == "mid_cookie_1"
    assert cookie_push["cover_url"] == "https://mmbiz.qpic.cn/title-cover.jpg"
    assert made["title"] == "标题X"


def test_cookie_route_keeps_explicit_cover(monkeypatch, with_cookie, cookie_push):
    monkeypatch.setattr(dispatch, "_fallback_cover",
                        lambda *a, **k: pytest.fail("有封面时不该走兜底"))
    dispatch.push_draft("标题X", "<p>正文X</p>", cover="https://orig/cover.jpg")
    assert cookie_push["cover_url"] == "https://orig/cover.jpg"


def test_push_requires_cloud_authorization(monkeypatch, with_cookie):
    from core import cloud_license

    monkeypatch.setattr(settings, "license_enforce", True)
    monkeypatch.setattr(
        cloud_license, "publish_authorize",
        lambda *a, **k: (_ for _ in ()).throw(
            cloud_license.CloudLicenseError("卡密已过期")))
    with pytest.raises(DraftError, match="云端发布授权失败"):
        dispatch.push_draft("标题", "<p>正文</p>")


def test_push_passes_cloud_authorization(monkeypatch, with_cookie, cookie_push):
    from core import cloud_license

    called = {}
    monkeypatch.setattr(settings, "license_enforce", True)
    monkeypatch.setattr(cloud_license, "publish_authorize",
                        lambda *a, **k: called.update(a=a, k=k) or "tok")
    res = dispatch.push_draft("标题", "<p>正文</p>", article_id=42)
    assert res.media_id == "mid_cookie_1"
    assert called["k"]["article_id"] == 42
