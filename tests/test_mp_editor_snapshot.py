"""脱敏编辑器样本及只读网络限制；不使用真实账号或网络。"""
from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from publishers import mp_editor_snapshot as editor
from publishers.mp_session import MPAccount
from tools import probe_publish

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Page, Route

ACCOUNT = MPAccount(id=1, bizuin="111", token="offline-test")
DRAFT = "100"
PAGE_URL = editor.editor_url(ACCOUNT, DRAFT)
SCRIPT_URL = ("https://res.wx.qq.com/mpres/zh_CN/htmledition/js/"
              "media/appmsg_edit_v2_gray_fe.2f9bcd3e.js")
SOURCE = "https://pan.quark.cn/s/OwnSample"


def _editor_item(index: int) -> dict:
    return {
        "title": f"样本标题{index}", "digest": f"样本摘要{index}", "author": "测试作者",
        "content": f'<p>样本正文{index}<a href="{SOURCE}">资料</a></p>',
        "source_url": SOURCE if index else "", "seq": index, "share_page_type": 0,
        "more_read_info": {}, "appmsg_album_info": {"appmsg_album_infos": []},
        "product_activity": {}, "rumor_refutation": {}, "footer_gift_activity": {},
        "footer_common_shops": [], "footer_product_card": {}, "free_content": "",
    }


def _sample_page(count: int) -> str:
    saved = [_editor_item(i) for i in range(count)]
    return f"""<!doctype html><meta charset="utf-8">
    <div id="js_appmsg_preview"></div>
    <div class="title-editor__input"><div class="ProseMirror"></div></div>
    <div class="rich_media_content"><div class="ProseMirror"></div></div>
    <textarea id="js_description"></textarea><input id="author">
    <div id="js_article_url_area"><input type="checkbox" class="js_url_checkbox">
      <div class="article_url_setting"></div></div>
    <script src="{SCRIPT_URL}"></script>
    <script>
      const saved = {json.dumps(saved)};
      window.wx = {{version: '79944763', cgiData: {{bizUin: '111', action: 'edit', app_id: 100,
        appmsg_data: {{app_id: 100, data_seq: 'rev1', multi_item: saved}}}}}};
      const active = saved.length - 1;
      const body = document.querySelector('.rich_media_content .ProseMirror');
      const title = document.querySelector('.title-editor__input .ProseMirror');
      const current = saved[active];
      title.textContent = current.title;
      body.innerHTML = current.content;
      const p = body.querySelector('p');
      const span = document.createElement('span');
      span.setAttribute('leaf', '');
      p.firstChild.replaceWith(span);
      span.textContent = `样本正文${{active}}`;
      document.querySelector('#js_description').value = current.digest;
      document.querySelector('#author').value = current.author;
      document.querySelector('.js_url_checkbox').checked = !!current.source_url;
      document.querySelector('.article_url_setting').textContent = current.source_url;
      const view = {{dom: body, state: {{doc: {{textContent: body.textContent}}}}}};
      const forbidden = () => {{ throw new Error('not a read-only getter'); }};
      window.models = saved.map((item, i) => ({{...structuredClone(item),
        appmsg_album_info: JSON.stringify(item.appmsg_album_info),
        msg_index: i, source_url_checked: Number(!!item.source_url), pay_album_info: '{{}}',
        link_info: {{}}, appmsg_link: {{}}, weapp_link: {{}}, topic_card: {{}}, window_product: {{}},
        location: {{}}, yqj_info: {{}}, share_copyright_url: '', single_video_snap_card: {{}}, advert_info: {{}},
      }}));
      const articles = new WeakMap();
      for (const [i, model] of models.entries()) {{
        const slot = document.createElement('div');
        slot.className = 'js_appmsg_item' + (i === active ? ' current' : '');
        const label = document.createElement('span');
        label.className = 'js_appmsg_title';
        label.textContent = model.title;
        slot.append(label);
        document.querySelector('#js_appmsg_preview').append(slot);
        articles.set(slot, {{data: {{getData: () => model}}, getData: forbidden, flush: forbidden,
          _o: {{ueditor: {{getEditorData: forbidden, ueditor: {{getView: () => view}}}}}}}});
      }}
      window.jQuery = node => ({{data: key => key === 'article' ? articles.get(node) : undefined}});
    </script>"""


@pytest.fixture(scope="module")
def local_browser() -> Iterator[Browser]:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        executable = Path(p.chromium.executable_path)
        if not executable.is_file():
            pytest.skip("本地未安装 Playwright Chromium")
        browser = p.chromium.launch(executable_path=str(executable), headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture()
def sample_editor(local_browser: Browser) -> Iterator[Callable[[int], Page]]:
    context = local_browser.new_context(offline=True, service_workers="block")
    context.route_web_socket("**/*", lambda route: route.close())
    page = context.new_page()

    def load(count: int) -> Page:
        content = _sample_page(count)

        def route_sample(route: Route) -> None:
            if route.request.url == PAGE_URL:
                route.fulfill(content_type="text/html; charset=utf-8", body=content)
            elif route.request.url == SCRIPT_URL:
                route.fulfill(content_type="text/javascript", body="// offline editor bundle fixture")
            else:
                route.abort()

        context.route("**/*", route_sample)
        page.goto(PAGE_URL)
        return page

    try:
        yield load
    finally:
        context.close()


@pytest.mark.parametrize("count", [1, 2])
def test_chromium_reads_complete_saved_models_in_order(sample_editor, count: int):
    snap = editor.read_snapshot(sample_editor(count), ACCOUNT, DRAFT)
    assert (snap.account_id, snap.appmsgid, snap.data_seq, snap.active_index) == (1, DRAFT, "rev1", count - 1)
    assert len(snap.items) == count
    for i, item in enumerate(snap.items):
        expected = _editor_item(i)
        assert item == editor.EditorItem(**{k: expected[k] for k in (
            "title", "digest", "content", "author", "source_url")})
    assert snap.active_content == snap.items[-1].content


@pytest.mark.parametrize(("change", "error"), [
    ("wx.version = 'future'", "编辑器版本尚未验证"),
    ("document.scripts[0].removeAttribute('src')", "编辑器版本尚未验证"),
    ("document.scripts[0].src = 'https://evil.example/appmsg_edit.js'", "编辑器版本尚未验证"),
    ("wx.cgiData.bizUin = 222", "账号或草稿 ID 与编辑器不符"),
    ("wx.cgiData.appmsg_data.app_id = 101", "账号或草稿 ID 与编辑器不符"),
    ("wx.cgiData.appmsg_data.multi_item.pop()", "无法确认完整篇数"),
    ("document.querySelector('.js_appmsg_item').remove()", "无法确认完整篇数"),
    ("models[1].msg_index = 0", "第 2 篇：无法核实篇目"),
    ("delete models[1].content", "第 2 篇：缺少标题、摘要、正文"),
    ("delete models[1].source_url", "第 2 篇：缺少标题、摘要、正文"),
    ("delete models[1].weapp_link", "第 2 篇：跳转字段缺失"),
    ("models[1].link_info = {url: 'private'}", "第 2 篇：存在未核实的跳转组件"),
    ("wx.cgiData.appmsg_data.multi_item[1].more_read_info = {article_list: ['private']}",
     "第 2 篇：存在未核实的跳转组件或附加正文"),
    ("models[1].appmsg_album_info = '{\"appmsg_album_infos\":[{\"x\":1}]}'",
     "第 2 篇：存在未核实的跳转组件或附加正文"),
    ("models[1].digest = 'changed'", "第 2 篇：初始稿与实际篇目模型不一致"),
    ("document.querySelector('.rich_media_content a').setAttribute('href', 'private')",
     "第 2 篇：当前编辑区与已保存篇目不一致"),
    ("history.replaceState(null, '', location.pathname + location.search"
     " + '&timestamp=1&timestamp=2')", "不是指定草稿的普通编辑页"),
])
def test_chromium_blocks_incomplete_or_inconsistent_snapshot(sample_editor, change: str, error: str):
    page = sample_editor(2)
    page.evaluate(change)
    with pytest.raises(editor.SnapshotError, match=error) as exc:
        editor.read_snapshot(page, ACCOUNT, DRAFT)
    assert "private" not in str(exc.value)


def test_chromium_accepts_new_editor_version_and_single_timestamp(sample_editor):
    """2026-11-30 实测：新版编辑器 20638040 会在导航后补 1 个 timestamp。"""
    page = sample_editor(2)
    page.evaluate("wx.version = '20638040';"
                  "history.replaceState(null, '', location.pathname + location.search"
                  " + '&timestamp=1700000000')")
    snap = editor.read_snapshot(page, ACCOUNT, DRAFT)
    assert len(snap.items) == 2 and snap.active_index == 1


@pytest.mark.parametrize("version", ["79944763", "20638040", "33266387", "99999999", "123456789012"])
def test_chromium_accepts_any_plausible_build_number(sample_editor, version: str):
    """`wx.version` 是 mpres 静态构建号，按灰度分支各自发版（实测已见 3 个并存）。

    白名单追不上新构建号；真正的安全断言是结构核对，所以纯数字构建号一律放行，
    包括从未记录过的值。
    """
    page = sample_editor(2)
    page.evaluate(f"wx.version = '{version}'")
    assert len(editor.read_snapshot(page, ACCOUNT, DRAFT).items) == 2


@pytest.mark.parametrize("version", ["''", "123", "1234567890123", "'future'", "'33266387x'", "-1"])
def test_chromium_rejects_implausible_build_number(sample_editor, version: str):
    """空值、太短/太长、非纯数字的版本号仍判为「编辑器版本尚未验证」。"""
    page = sample_editor(2)
    page.evaluate(f"wx.version = {version}")
    with pytest.raises(editor.SnapshotError, match="编辑器版本尚未验证"):
        editor.read_snapshot(page, ACCOUNT, DRAFT)


@pytest.mark.parametrize(("shown", "model", "accept"), [
    # 2026-12-01 实测 6 号 100000685：目录把模型里的普通空格渲染成 &nbsp;。
    # 只有渲染差异时放行；换成别的字、或空格位置变了仍拦。
    ("样本标题1&nbsp;附链接【自取】", "样本标题1 附链接【自取】", True),
    ("样本标题1&nbsp;附录【自取】", "样本标题1 附链接【自取】", False),
])
def test_chromium_directory_title_nbsp_is_render_only(
        sample_editor, shown: str, model: str, accept: bool):
    page = sample_editor(2)
    page.evaluate("""([shown, model]) => {
        document.querySelectorAll('.js_appmsg_title')[1].innerHTML = shown;
        document.querySelector(".title-editor__input .ProseMirror").textContent = model;
        models[1].title = model;
        wx.cgiData.appmsg_data.multi_item[1].title = model;
    }""", [shown, model])
    if not accept:
        with pytest.raises(editor.SnapshotError, match="目录标题与篇目模型不符"):
            editor.read_snapshot(page, ACCOUNT, DRAFT)
        return
    snap = editor.read_snapshot(page, ACCOUNT, DRAFT)
    assert snap.items[1].title == model, "建稿用模型原文，不采用渲染层标题"


def test_chromium_accepts_known_empty_link_shells(sample_editor):
    """真实编辑器把未使用的跳转字段填成已知空壳，不能当「未核实组件」拦掉。"""
    page = sample_editor(2)
    page.evaluate("""() => {
        for (const bag of [wx.cgiData.appmsg_data.multi_item[1], models[1]]) {
            bag.more_read_info = {article_list: []};
            bag.rumor_refutation = {extra_rumor: []};
            bag.advert_info = {back_transition: ''};
        }
        models[1].appmsg_album_info = '{"appmsg_album_infos": []}';
    }""")
    snap = editor.read_snapshot(page, ACCOUNT, DRAFT)
    assert len(snap.items) == 2
    assert snap.items[1].title == "样本标题1"


@pytest.mark.parametrize(("method", "resource", "url", "status", "fetched", "fulfilled"), [
    ("GET", "document", PAGE_URL, 200, True, True),
    ("GET", "document", PAGE_URL, 302, True, False),
    ("GET", "document", PAGE_URL + "&other=1", 200, False, False),
    ("POST", "document", PAGE_URL, 200, False, False),
    ("GET", "image", SCRIPT_URL, 200, False, False),
    ("GET", "script", "https://example.test/script.js", 200, False, False),
])
def test_precheck_routes_only_load_editor_and_static_resources(
    method: str, resource: str, url: str, status: int, fetched: bool, fulfilled: bool,
):
    req = SimpleNamespace(method=method, resource_type=resource, url=url,
                          is_navigation_request=lambda: resource == "document")
    response = Mock(ok=status == 200)
    route = Mock(request=req)
    route.fetch.return_value = response
    editor.allow_readonly_route(route, PAGE_URL)
    if fetched:
        route.fetch.assert_called_once_with(max_redirects=0, timeout=30000)
        response.dispose.assert_called_once_with()
    else:
        route.fetch.assert_not_called()
    if fulfilled:
        route.fulfill.assert_called_once_with(response=response)
        route.abort.assert_not_called()
    else:
        route.fulfill.assert_not_called()
        route.abort.assert_called_once_with()


@pytest.mark.parametrize(
    ("method", "resource", "url", "action"),
    [
        # 2026-11-30 实测：静态资源直接 continue_（不再 fetch+fulfill），
        # 代理号上才不会再因连接翻倍而 net::ERR_FAILED。
        ("GET", "script", SCRIPT_URL, "continue"),
        ("GET", "stylesheet", SCRIPT_URL.replace(".js", ".css"), "continue"),
        ("GET", "font", SCRIPT_URL.replace(".js", ".woff2"), "continue"),
        ("POST", "script", SCRIPT_URL, "abort"),
        ("GET", "image", SCRIPT_URL, "abort"),
        # 新版编辑器初始化会调一次子账号列表（精确放行这一个 GET），
        # 仍走「不跟随重定向」的 fetch+fulfill。
        ("GET", "xhr", "https://mp.weixin.qq.com/cgi-bin/switchacct?action=get_acct_list&f=json&lang=zh_CN&token=offline-test", "fetch"),
        ("GET", "xhr", editor.editor_url(ACCOUNT, DRAFT).replace(
            "/cgi-bin/appmsg?", "/cgi-bin/switchacct?action=get_acct_list&f=json&lang=zh_CN&token=offline-test&_x=1#"), "abort"),
        ("GET", "xhr", "https://mp.weixin.qq.com/cgi-bin/switchacct?action=switch&f=json&lang=zh_CN&token=offline-test", "abort"),
        ("POST", "xhr", "https://mp.weixin.qq.com/cgi-bin/switchacct?action=get_acct_list&f=json&lang=zh_CN&token=offline-test", "abort"),
        ("GET", "xhr", "https://mp.weixin.qq.com/cgi-bin/switchacct?action=get_acct_list&f=json&lang=zh_CN&token=someone-else", "abort"),
        ("GET", "xhr", "https://evil.example/cgi-bin/switchacct?action=get_acct_list&f=json&lang=zh_CN&token=offline-test", "abort"),
    ],
)
def test_precheck_static_continues_and_switchacct_allowlist(
    method: str, resource: str, url: str, action: str,
):
    """静态资源用 continue_（避免代理号连接翻倍）；子账号列表只放行精确的那一个。"""
    req = SimpleNamespace(method=method, resource_type=resource, url=url,
                          is_navigation_request=lambda: False)
    route = Mock(request=req)
    response = Mock(ok=True)
    route.fetch.return_value = response
    editor.allow_readonly_route(route, PAGE_URL)
    if action == "continue":
        route.continue_.assert_called_once_with()
        route.abort.assert_not_called()
        route.fetch.assert_not_called()
    elif action == "fetch":
        route.fetch.assert_called_once_with(max_redirects=0, timeout=30000)
        route.fulfill.assert_called_once_with(response=response)
        response.dispose.assert_called_once_with()
        route.continue_.assert_not_called()
        route.abort.assert_not_called()
    else:
        route.abort.assert_called_once_with()
        route.continue_.assert_not_called()
        route.fetch.assert_not_called()


@pytest.mark.parametrize("flag", ["--go", "--click-and-probe"])
def test_probe_refuses_click_modes_before_reading_account(monkeypatch, flag: str) -> None:
    monkeypatch.setattr(sys, "argv", ["probe_publish.py", "--appmsgid", DRAFT, flag])
    monkeypatch.setattr(probe_publish.mp_store, "default", lambda: pytest.fail("不能读取真实账号"))
    with pytest.raises(SystemExit) as exc:
        probe_publish.main()
    assert exc.value.code == 2
