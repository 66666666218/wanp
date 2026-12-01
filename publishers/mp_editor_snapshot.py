"""从受支持的微信编辑器只读取得有序全稿；不触发内容导出、保存或切篇。"""
from __future__ import annotations

import json
import re
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlencode, urlsplit

from core.log import log as _log
from publishers.mp_link_targets import LinkError, canonical_body
from publishers.mp_session import (
    MP,
    UA,
    MPAccount,
    browser_profile,
    chromium_proxy,
    profile_init_script,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import Browser, BrowserContext, Page, Playwright, Route, WebSocketRoute

EDITOR = "/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&isMul=0"
SEL_BODY = ".rich_media_content .ProseMirror"
# 2026-11-30 实测：`wx.version` 是 mpres 的**静态构建号**，按灰度分支各自发版，
# 同一批号上同时存在 79944763 / 20638040 / 33266387 三个值（11、15 号落在
# 33266387，其余号在 20638040）。所以「逐个值加白名单」永远追不上，每发一次版
# 就全局失效。改为：版本必须是纯数字构建号（6–12 位），且页面里必须有合法主机
# 下的 `appmsg_edit_v2_gray_fe.*` 编辑器脚本。真正证明「读的是实际发表所用模型」
# 的是 `_READ_JS` 的身份/篇数/篇序/模型与目录及编辑区逐项核对，版本号只用来
# 识别明显异常（空值、非数字、脚本缺失）。已知值仅用于观测记录。
EDITOR_VERSIONS = ("79944763", "20638040", "33266387")
_EDITOR_SCRIPT_MARK = "/media/appmsg_edit_v2_gray_fe."
_EDITOR_SCRIPT_HOST = "https://res.wx.qq.com/mpres/zh_CN/htmledition/"
_ID = re.compile(r"[1-9][0-9]*")

# 字段在初始快照和运行模型中的出现位置不同。少一个应有字段不等于空值。
_SAVED_NAV = ("more_read_info", "appmsg_album_info", "product_activity", "rumor_refutation",
              "footer_gift_activity", "footer_common_shops", "footer_product_card", "free_content")
_MODEL_NAV = tuple(k for k in _SAVED_NAV if k != "more_read_info") + (
    "pay_album_info", "link_info", "appmsg_link", "weapp_link", "topic_card", "window_product",
    "location", "yqj_info", "share_copyright_url", "single_video_snap_card", "advert_info",
)
_FIELDS = ("title", "digest", "content", "author", "source_url")
_COVERS = ("cdn_url", "cdn_url_back", "cdn_235_1_url", "cdn_16_9_url", "cdn_1_1_url",
           "cdn_3_4_url", "cdn_finder_url", "cdn_video_url")


class SnapshotError(ValueError):
    """只返回固定原因和篇号，不带页面地址、凭证或文章内容。"""


@dataclass(frozen=True)
class EditorItem:
    title: str
    digest: str
    content: str
    author: str = ""
    source_url: str = ""

    def comparison(self) -> tuple[str, ...]:
        return self.title, self.digest, canonical_body(self.content), self.author, self.source_url


@dataclass(frozen=True)
class EditorSnapshot:
    account_id: int
    appmsgid: str
    data_seq: str
    items: tuple[EditorItem, ...]
    active_index: int
    active_content: str
    active_title: str


def valid_draft_id(value: str) -> bool:
    return _ID.fullmatch(value) is not None


def editor_url(acct: MPAccount, appmsgid: str) -> str:
    if not valid_draft_id(appmsgid):
        raise SnapshotError("草稿 ID 格式不正确")
    return f"{MP}{EDITOR}&" + urlencode({"appmsgid": appmsgid, "token": acct.token, "lang": "zh_CN"})


def _readonly_subaccounts(url, req, token: str) -> bool:
    """新版编辑器初始化会调一次子账号列表（只读 JSON），精确放行这一种。

    2026-11-30 实测：`wx.version=20638040` 的编辑页在导航后会额外请求
    `GET /cgi-bin/switchacct?action=get_acct_list&f=json&lang=zh_CN&token=…`；
    以前只放行文档和静态资源，这个请求被终止后编辑器就一直停在空壳，
    `ProseMirror` 也不出现（表现为「无法加载指定草稿的只读编辑器」）。
    只认这个 GET + 这个 action + 当前账号的 token，其它 switchacct 仍拦截。
    """
    if not token:
        return False
    query = parse_qs(url.query)
    return (req.method == "GET" and url.scheme == "https"
            and url.netloc == "mp.weixin.qq.com"
            and url.path == "/cgi-bin/switchacct"
            and req.resource_type in {"xhr", "fetch"}
            and set(query) == {"action", "f", "lang", "token"}
            and query.get("action") == ["get_acct_list"]
            and query.get("f") == ["json"]
            and query.get("lang") == ["zh_CN"]
            and query.get("token") == [token])


def allow_readonly_route(route: Route, editor: str) -> None:
    """只取指定文档及微信静态资源；不加载正文资源或发任何写请求。"""
    req = route.request
    url = urlsplit(req.url)
    token = parse_qs(urlsplit(editor).query).get("token", [""])[0]
    allowed = (req.resource_type == "document" and req.is_navigation_request()
               and req.url == editor)
    static = (url.scheme == "https" and url.netloc == "res.wx.qq.com"
              and url.path.startswith("/mpres/")
              and req.resource_type in {"script", "stylesheet", "font"})
    sub = _readonly_subaccounts(url, req, token)
    if req.method != "GET" or not (allowed or static or sub):
        with suppress(Exception):
            route.abort()
        return
    if static:
        # 2026-11-30 实测：以前每个静态资源也走一遍 fetch+fulfill（为了不跟随
        # 重定向），在带认证代理的号上连接数翻倍、频繁 `net::ERR_FAILED`，整个
        # 编辑器停在空壳（8 个代理号因此报「无法打开指定草稿的只读编辑器」）。
        # 静态脚本一律直连放行：页面身份仍由 `_READ_JS` 对最终 URL、版本、
        # 身份字段复核，未知请求（包括一切写请求）照旧中止。
        with suppress(Exception):
            route.continue_()
        return
    # 文档与子账号列表只各一次，仍用「不跟随重定向」的取回：拿不到原样页面
    # 就中止，绝不读取跳转后的内容。
    try:
        response = route.fetch(max_redirects=0, timeout=30000)
        try:
            if response.ok:
                route.fulfill(response=response)
                return
        finally:
            with suppress(Exception):
                response.dispose()
    except Exception:  # noqa: BLE001 - 不输出请求地址
        pass
    with suppress(Exception):
        route.abort()


def restrict_readonly(context: BrowserContext, editor: str) -> Callable[[], None]:
    """在完成检查前禁止写请求，返回仅供正常发表流程解除限制的回调。"""
    released = False

    def http(route: Route) -> None:
        allow_readonly_route(route, editor)

    def socket(route: WebSocketRoute) -> None:
        if released:
            route.connect_to_server()
        else:
            route.close()

    def release() -> None:
        nonlocal released
        context.unroute("**/*", http)
        released = True

    context.route("**/*", http)
    context.route_web_socket("**/*", socket)
    return release


def open_editor_page(p: Playwright, acct: MPAccount, headless: bool
                     ) -> tuple[Browser, BrowserContext, Page]:
    """沿用账号已有的浏览器身份，不触发重新登录。"""
    try:
        profile = json.loads(acct.browser_profile or "{}")
    except ValueError:
        profile = {}
    seed = acct.bizuin or acct.name or "publish"
    group = acct.proxy_group or ""
    if not isinstance(profile, dict) or not profile:
        profile = browser_profile(seed, group)
    proxy = acct.proxy or profile.get("proxy") or ""
    launch: dict = {"headless": headless}
    browser_proxy = chromium_proxy(proxy) if proxy else None
    if browser_proxy:
        launch["proxy"] = browser_proxy
    browser = p.chromium.launch(**launch)
    try:
        context = browser.new_context(
            user_agent=acct.ua or profile.get("ua") or UA,
            viewport=profile.get("viewport") or {"width": 1500, "height": 950},
            device_scale_factor=float(profile.get("device_scale_factor") or 1.0),
            locale=profile.get("locale", "zh-CN"),
            timezone_id=profile.get("timezone_id", "Asia/Shanghai"),
            service_workers="block",
        )
        try:
            context.add_init_script(profile_init_script(seed, group))
        except Exception:  # noqa: BLE001 - 与原发表流程相同
            _log("  · 浏览器指纹注入失败，本次以基础身份运行")
        context.add_cookies([{"name": k, "value": v, "domain": ".qq.com", "path": "/"}
                             for k, v in acct.cookies.items()])
        return browser, context, context.new_page()
    except Exception:
        with suppress(Exception):
            browser.close()
        raise


def load_readonly_editor(context: BrowserContext, page: Page, acct: MPAccount, appmsgid: str
                         ) -> tuple[EditorSnapshot, Callable[[], None]]:
    url = editor_url(acct, appmsgid)
    try:
        release = restrict_readonly(context, url)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(SEL_BODY, state="attached", timeout=30000)
    except Exception:  # noqa: BLE001 - 不输出可能带登录参数的 Playwright 异常
        raise SnapshotError("无法加载指定草稿的只读编辑器") from None
    return read_snapshot(page, acct, appmsgid), release


def read_draft_snapshot(acct: MPAccount, appmsgid: str, *, headless: bool = True) -> EditorSnapshot:
    """在独立的只读浏览器中读全稿；不执行任何页面动作。"""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser, context, page = open_editor_page(p, acct, headless)
            try:
                snapshot, _ = load_readonly_editor(context, page, acct, appmsgid)
                return snapshot
            finally:
                with suppress(Exception):
                    browser.close()
    except SnapshotError:
        raise
    except Exception:  # noqa: BLE001 - Playwright 异常可能带登录参数
        raise SnapshotError("无法打开指定草稿的只读编辑器") from None


# 目标脚本提交时遍历同一目录的 article 实例。这里只用 data.getData()
# 和 getView()；article.getData()/flush()/getEditorData() 都有写状态的副作用。
_READ_JS = r"""
([origin, knownVersions, scriptHost, scriptMark, biz, appid, bodySelector, fields, nav, covers]) => {
  const fail = (reason, index = -1) => ({reason, index});
  // 2026-11-30 实测：新版编辑器会在导航时补一个 `timestamp` 缓存参数（只有 1 个），
  // 旧版没有。它不改变稿件身份，仍校验其余参数唯一且值正确。
  const knownParams = new Set(['t', 'action', 'type', 'isMul', 'appmsgid', 'token', 'lang',
                               'timestamp']);
  const url = new URL(location.href);
  const query = url.searchParams;
  const isId = (v, id) => ['number', 'string'].includes(typeof v) && String(v) === id;
  if (url.origin !== origin || url.pathname !== '/cgi-bin/appmsg' || url.hash ||
      [...query.keys()].some(k => !knownParams.has(k) || query.getAll(k).length !== 1) ||
      query.get('t') !== 'media/appmsg_edit' || query.get('action') !== 'edit' ||
      query.get('type') !== '77' || query.get('isMul') !== '0' || query.get('appmsgid') !== appid)
    return fail('page');
  const wx = window.wx;
  // `wx.version` 是 mpres 的静态构建号，每发一次版就变（实测已见 79944763 /
  // 20638040 / 33266387 三个并存）。白名单挡不住新构建号，真正起作用的是这个
  // 函数后面的结构核对；这里只拦明显异常的版本（空值/非纯数字）并确认编辑器
  // 脚本来自合法主机下的 appmsg_edit_v2_gray_fe.* chunk。
  const scripts = [...document.scripts].map(s => s.src);
  const version = String(wx?.version ?? '');
  if (!/^[0-9]{6,12}$/.test(version) ||
      !scripts.some(s => s.startsWith(scriptHost) && s.includes(scriptMark)))
    return fail('version');
  const cgi = wx.cgiData;
  const data = cgi?.appmsg_data;
  const set = v => v !== undefined && v !== null && v !== false && v !== 0 && v !== '0' && v !== '';
  if (!biz || !isId(cgi?.bizUin, biz) || !isId(cgi?.app_id, appid) || !isId(data?.app_id, appid))
    return fail('identity');
  if (cgi.action !== 'edit' || [cgi.bizmediaid, cgi.conflict, cgi.isNew, cgi.share,
        cgi.isFromLayout, data.history_time, data.is_illegal, data.is_rumor, data.is_malicious].some(set) ||
      typeof data.data_seq !== 'string' || !set(data.data_seq.trim()))
    return fail('state');
  const one = (sel, root = document) => {
    const list = root.querySelectorAll(sel);
    return list.length === 1 ? list[0] : null;
  };
  const dir = one('#js_appmsg_preview');
  const slots = dir ? [...dir.querySelectorAll('.js_appmsg_item')] : [];
  const active = slots.filter(n => n.classList.contains('current'));
  const $ = window.jQuery || window.$;
  if (typeof $ !== 'function' || !Array.isArray(data.multi_item) || !slots.length ||
      slots.length !== data.multi_item.length || active.length !== 1 ||
      slots.some(n => n.parentElement?.closest('.js_appmsg_item')))
    return fail('count');
  const items = [];
  const models = new Set();
  const index = slots.indexOf(active[0]);
  const select = (o, keys) => Object.fromEntries(keys.filter(k => Object.hasOwn(o, k)).map(k => [k, o[k]]));
  const known = new Set([...fields, ...nav, ...covers, 'source_url_checked']);
  const extras = o => Object.keys(o).filter(k => !known.has(k) &&
      /(?:url|href|link|jump|redirect|card|album|embed|product|weapp|more_read)/i.test(k) && set(o[k]));
  const standard = o => isId(o.share_page_type, '0') && ![
        o.del_flag, o.is_share_copyright, o.is_pay_subscribe
      ].some(set) && !isId(o.copyright_type, '2');
  for (let i = 0; i < slots.length; i++) {
    const saved = data.multi_item[i];
    const article = $(slots[i]).data('article');
    const model = article?.data?.getData?.();
    if (!saved || !model || models.has(model) || !isId(saved.seq, String(i)) ||
        !isId(model.seq, String(i)) || !isId(model.msg_index, String(i))) return fail('order', i);
    models.add(model);
    if (!standard(saved) || !standard(model)) return fail('type', i);
    if (extras(saved).length || extras(model).length) return fail('component', i);
    // 目录标题会把普通空格渲染成 `&nbsp;`（2026-12-01 实测 6 号 100000685），
    // 这里只把 NBSP 与首尾空白归一化后再逐字比较；不因此改变 model.title。
    const normTitle = s => String(s ?? '').replace(/\u00a0/g, ' ').trim().replace(/\s+/g, ' ');
    const title = one('.js_appmsg_title', slots[i]);
    if (!title || !model.title || normTitle(title.textContent) !== normTitle(model.title))
      return fail('title', i);
    items.push({saved: select(saved, [...fields, ...nav]),
                model: select(model, [...fields, ...nav, 'source_url_checked'])});
  }
  const title = one('.title-editor__input .ProseMirror');
  const body = one(bodySelector);
  const digest = one('#js_description');
  const author = one('#author');
  const source = one('#js_article_url_area .js_url_checkbox');
  const display = one('#js_article_url_area .article_url_setting');
  const editor = $(active[0]).data('article')?._o?.ueditor;
  const view = editor?.ueditor?.getView?.();
  if (!title || !body || !digest || !author || !source || !display || view?.dom !== body ||
      editor.__settingContent || view.state?.doc?.textContent !== body.textContent ||
      typeof digest.value !== 'string' || typeof author.value !== 'string' ||
      source.tagName !== 'INPUT' || source.type !== 'checkbox')
    return fail('active', index);
  // leaf 是纯渲染标记。只移除空标记和没有其它属性的纯文字包装。
  const copy = body.cloneNode(true);
  for (const node of copy.querySelectorAll('span[leaf=""]')) {
    node.removeAttribute('leaf');
    if (!node.attributes.length && [...node.childNodes].every(n => n.nodeType === Node.TEXT_NODE))
      node.replaceWith(...node.childNodes);
  }
  return {items, data_seq: data.data_seq, index, version, active: {
    title: title.innerText.trim(), titleHtml: title.innerHTML, digest: digest.value,
    author: author.value, body: copy.innerHTML, checked: source.checked,
    source: display.textContent.trim(),
  }};
}
"""

_REASONS = {
    "page": "不是指定草稿的普通编辑页", "version": "编辑器版本尚未验证",
    "identity": "账号或草稿 ID 与编辑器不符", "state": "无法确认草稿处于正常编辑状态",
    "count": "无法确认完整篇数", "order": "无法核实篇目、顺序或独立模型",
    "type": "不支持的图文类型或历史版本", "component": "发现未核实的跳转字段",
    "title": "目录标题与篇目模型不符", "active": "无法核实当前编辑区",
}


def _all_empty(value: object) -> bool:
    """递归确认「整个结构没有任何内容」：空串/空列表/空对象/空字典套空值。

    只对已识别的跳转组件调用。真正藏了链接的字段必然是非空字符串（或
    带参数的地址），所以能通过这里就说明确实没有跳转目标。
    """
    if value is None or value is False:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, int | float):
        return not value
    if isinstance(value, dict):
        return all(_all_empty(v) for v in value.values())
    if isinstance(value, list | tuple):
        return all(_all_empty(v) for v in value)
    return False


def _empty_component(key: str, value: object) -> bool:
    if key in {"free_content", "share_copyright_url"}:
        return value == ""
    if key == "footer_common_shops":
        return value == []
    if value == "" or value is None or value == {}:
        return True
    # 2026-11-30 实测：真实编辑器把这些「未使用」的跳转字段填成已知的空壳，
    # 例如 rumor_refutation={"extra_rumor": []}、more_read_info={"article_list": []}、
    # advert_info={"back_transition": ""}。旧逻辑把这些空壳当「未核实组件」拦掉，
    # 结果所有真实稿都发不出去。改为：已识别的跳转字段只要求整个结构为空，
    # 出现任何非空内容（尤其地址）仍然拦截。
    if isinstance(value, str) and key in {"appmsg_album_info", "pay_album_info"}:
        try:
            value = json.loads(value)
        except ValueError:
            return False
    return _all_empty(value)


def _checked_item(pair: dict) -> EditorItem:
    saved, model = pair["saved"], pair["model"]
    for values, required in ((saved, _SAVED_NAV), (model, _MODEL_NAV)):
        if any(not isinstance(values.get(k), str) for k in _FIELDS):
            raise SnapshotError("缺少标题、摘要、正文、作者或阅读原文")
        if any(k not in values for k in required):
            raise SnapshotError("跳转字段缺失")
        if any(not _empty_component(k, values[k]) for k in (*_SAVED_NAV, *_MODEL_NAV) if k in values):
            raise SnapshotError("存在未核实的跳转组件或附加正文")
    item = EditorItem(**{k: model[k] for k in _FIELDS})
    if not item.title.strip() or not item.content.strip():
        raise SnapshotError("标题或正文为空")
    if EditorItem(**{k: saved[k] for k in _FIELDS}).comparison() != item.comparison():
        raise SnapshotError("初始稿与实际篇目模型不一致")
    if str(model.get("source_url_checked")) != ("1" if item.source_url else "0"):
        raise SnapshotError("阅读原文状态与篇目模型不符")
    return item


def read_snapshot(page: Page, acct: MPAccount, appmsgid: str) -> EditorSnapshot:
    """同一次页面读取取得完整快照；异常只暴露可行动的固定文案。"""
    try:
        raw = page.evaluate(_READ_JS, [MP, list(EDITOR_VERSIONS), _EDITOR_SCRIPT_HOST,
                                       _EDITOR_SCRIPT_MARK, str(acct.bizuin or ""),
                                       appmsgid, SEL_BODY, _FIELDS, (*_SAVED_NAV, *_MODEL_NAV), _COVERS])
        if reason := raw.get("reason"):
            prefix = f"第 {raw['index'] + 1} 篇：" if raw["index"] >= 0 else ""
            raise SnapshotError(prefix + _REASONS[reason])
        version = str(raw.get("version") or "")
        if version not in EDITOR_VERSIONS:
            # 构建号每发版就变，不能拦；记一行便于复盘时知道当时的编辑器版本。
            _log(f"  · 只读编辑器出现未记录的构建号 {version}（结构核对通过）")
        items = []
        for i, pair in enumerate(raw["items"], 1):
            try:
                items.append(_checked_item(pair))
            except (LinkError, SnapshotError) as exc:
                raise SnapshotError(f"第 {i} 篇：{exc}") from None
        index, active = raw["index"], raw["active"]
        item = items[index]
        try:
            matches = (active["title"] == item.title.strip() and active["digest"] == item.digest
                       and active["author"] == item.author and active["checked"] == bool(item.source_url)
                       and active["source"] == item.source_url
                       and canonical_body(active["body"]) == canonical_body(item.content))
        except LinkError as exc:
            raise SnapshotError(f"第 {index + 1} 篇：正文：{exc}") from None
        if not matches:
            raise SnapshotError(f"第 {index + 1} 篇：当前编辑区与已保存篇目不一致")
        return EditorSnapshot(int(acct.id or 0), appmsgid, raw["data_seq"], tuple(items),
                              index, active["body"], active["titleHtml"])
    except SnapshotError:
        raise
    except Exception:  # noqa: BLE001 - 浏览器、解析器异常可能含正文或登录 URL
        raise SnapshotError("无法读取完整编辑器快照") from None
