"""发表用的保守链接解析。同篇白名单必须匹配完整的直达分享目标。"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from lxml import etree, html

# 只支持已知的直达分享页，不使用域名作白名单，也不解析短链或跟随重定向。
_SHARE_PARAMS = {
    "pan.quark.cn": frozenset(),
    "pan.baidu.com": frozenset({"pwd"}),
    "pan.xunlei.com": frozenset({"pwd"}),
}
_SHARE_PATH = re.compile(r"/s/[A-Za-z0-9_-]+")
_QUERY_PARAM = re.compile(r"([A-Za-z][A-Za-z0-9_]*)=[A-Za-z0-9_-]+")
_LOCAL_ANCHOR = re.compile(r"#[A-Za-z0-9_.:-]*")
# 不截断 URL 的非 ASCII 后缀，避免误认「我方分享码 + 其它路径」是我方链接。
_TEXT_TAIL = r"[^\s<>\"'`{}]*"
_URL_TEXT = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://|(?:https?|ftp|javascript|data|mailto|tel|weixin|file):|//)"
    + _TEXT_TAIL
    + r"|(?<![a-z0-9_./@%+-])(?:"
      r"(?:[\w-]+\.)+(?:xn--[a-z0-9-]+|[a-z]{2,63}|[^\W\x00-\x7f]{2,})"
      r"|(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9])|\[[0-9a-f:]*:[0-9a-f:.]*\])"
    + _TEXT_TAIL,
)
_ENCODED = re.compile(r"%[0-9a-fA-F]{2}")
_INVISIBLE_TEXT = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff"))
_FULLWIDTH_ASCII = str.maketrans({0xFF01 + i: 0x21 + i for i in range(94)})
_HOST_CHAR = r"[a-z0-9ａ-ｚＡ-Ｚ０-９]"
_HOST_DOT = re.compile(rf"(?<={_HOST_CHAR})[。｡](?={_HOST_CHAR})", re.I)
# 标点后紧跟路径、参数等字符时不能在此截断，否则会把不同目标误当成白名单里的前缀。
_TEXT_BOUNDARY = re.compile(
    r"[。｡；！？、（）【】《》“”](?![a-z0-9./?#%:@=&_+ａ-ｚＡ-Ｚ０-９．／？＃％：＠＝＆＿＋-])",
    re.I,
)

_BLOCK_TAGS = frozenset("""
    address article aside blockquote caption dd div dl dt figcaption figure footer h1 h2 h3 h4
    h5 h6 header hr li main ol p pre section table tbody td th thead tr ul
""".split())
# 模型侧保存的草稿在图片标签后常留一个换行；编辑器渲染后会去掉。只把紧跟图片的
# 「纯空白换行」当排版差异归一化，真正的文字或结构仍逐字节比较。
_PW_SEPARATORS = _BLOCK_TAGS | {"img"}
_PASSIVE_TAGS = _BLOCK_TAGS | frozenset("""
    a abbr b br cite code del em i img ins mark s small span strong sub sup u wbr
    mp-style-type
""".split())
# 行内元素：2026-12-02 实测（`wx.version` 29252160）编辑器会把列表项里「文字 +
# 行内元素」的连续片段包进无属性 `<section>`，模型侧没有这层。归一化只认「内容
# 全是行内元素」的壳；壳里出现块级、图片或锚链接时原样保留，仍被比较拦下。
_INLINE_TAGS = frozenset("""
    abbr b br cite code del em i ins mark s small span strong sub sup u wbr
""".split())
_COMMON_ATTRS = frozenset({"id", "class", "style", "lang", "dir", "title", "aria-label", "align"})
_IMAGE_ATTRS = frozenset("""
    alt src width height loading decoding referrerpolicy draggable data-src data-w data-ratio
    data-type data-s data-imgfileid data-galleryid data-cropselx1 data-cropselx2 data-cropsely1
    data-cropsely2 data-backw data-backh data-width data-height data-original-style
""".split())
_TAG_ATTRS = {
    "a": frozenset({"href", "name", "target", "rel"}),
    # `contenteditable` 由编辑器渲染层添加，不代表跳转；`_attr` 只放行这一个值。
    "img": _IMAGE_ATTRS | {"contenteditable"},
    "ol": frozenset({"start"}),
    "li": frozenset({"value"}),
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan", "scope"}),
    # 2026-12-01 实测（`wx.version` 97475096）：新版编辑器的「样式类型」标记，
    # 只在 `data-value` 里放一个数字枚举（实测为 `0`）。它不是跳转组件；值必须
    # 是纯数字，出现其它属性或非数字值仍按未核实组件拦截。
    "mp-style-type": frozenset({"data-value"}),
    # `leaf=""` 同样是编辑器渲染标记（模型侧有、编辑区侧已剥掉），只认空值。
    "span": frozenset({"leaf"}),
}
_COMPONENT_CLASS = re.compile(r"weapp|mini[-_]?program|appmsg[-_]?link|link[-_]?card", re.I)
_ACTIVE_STYLE = re.compile(r"\\|@|\b(?:url|expression|attr)\s*\(|behavior\s*:", re.I)
# 2026-11-30 实测：新版微信编辑器（`wx.version=20638040`）的 ProseMirror 会用
# `<section>/<article>/<header>/<footer>/<figure>` 等 HTML5 容器排版。libxml2
# 的 HTML 解析器**不认这些标签**（`HTML_UNKNOWN_TAG`），严格模式直接报
# `Tag section invalid`，导致所有真实稿被「HTML 结构无法核实」拦死。
# 只放过「标签名落在已知安全集合里的 HTML_UNKNOWN_TAG」：节点会被原样保留，
# 白名单之外的未知标签仍然拦截；其它任何解析错误（晦涩嵌套、非法属性、
# 非法声明）也照旧拦截。
_LXML_UNKNOWN_TAG = {"UNKNOWN_TAG", "HTML_UNKNOWN_TAG"}
# 2026-11-30 实测：新版 ProseMirror 编辑器会把图片「渲染」成带纯排版标记的表单：
# 外层包一个无属性 `<span>`、img 加 `contenteditable=false` 与 `rich_pages wxw-img`
# 等编辑器专用 class，再补一张 `ProseMirror-separator` 占位图和
# `ProseMirror-trailingBreak` 占位 `<br>`；列表还会补 `list-paddingleft-*`。
# 这些都只是编辑器渲染层，模型侧（`data.multi_item`）没有，字节比较必然失败。
# 它们是**已知**的渲染标记：先对原始结构跑完整审查（`LinkAudit.body`），
# 再只对这些标记做归一化；出现未知标记、未知属性、改了文字的包裹仍然拦截。
_PM_MARK_IMG_CLASS = "ProseMirror-separator"
_PM_MARK_BR_CLASSES = frozenset({"ProseMirror-trailingBreak"})
# 编辑器会给图片/列表补上这些纯样式 class；只认这些，别的 class 原样保留。
_PM_EDITOR_CLASS = re.compile(
    r"^(?:rich_pages|wxw-img|list-paddingleft-\d+|ProseMirror-separator"
    r"|ProseMirror-trailingBreak)$")


def _is_pm_marker(node: etree._Element) -> bool:
    """编辑器补的占位节点：只有空 alt 且没有实际地址的 separator 图、占位 br。"""
    if not isinstance(node.tag, str) or len(node) or (node.text or "").strip():
        return False
    cls = (node.get("class") or "").split()
    if node.tag == "img":
        return (_PM_MARK_IMG_CLASS in cls and not node.get("src")
                and set(node.attrib) <= {"class", "alt", "src"})
    if node.tag == "br":
        return bool(cls) and set(cls) <= _PM_MARK_BR_CLASSES and set(node.attrib) <= {"class"}
    return False


def _is_style_marker(node: etree._Element) -> bool:
    """新版编辑器的 `<mp-style-type data-value="数字">` 纯样式标记，不含任何内容。"""
    return (isinstance(node.tag, str) and node.tag == "mp-style-type" and not len(node)
            and not (node.text or "").strip()
            and set(node.attrib) <= {"data-value"}
            and re.fullmatch(r"[0-9]{1,4}", node.get("data-value") or "") is not None)


def _unwrap_style_marker(node: etree._Element) -> None:
    """剥掉样式标记：宿主块**文本为空且无其它子节点**时连宿主块一起丢。

    2026-12-01 实测（7 号 `100000238`，`wx.version` 97475096）：模型末尾是一个
    `<p style="text-align:center"><mp-style-type data-value="0"></mp-style-type></p>`，
    编辑器渲染时整段消失。只丢「剥完确实什么都没剩」的纯样式块；块里还有文字、
    图片、链接或其它元素时只剥标记，剩下的内容照旧参与比较。
    """
    parent = node.getparent()
    if parent is None:
        return
    if (not (parent.text or "").strip() and len(parent) == 1
            and isinstance(parent.tag, str) and parent.tag in _BLOCK_TAGS
            and not (node.tail or "").strip()):
        _drop_placeholder(parent)
        return
    _drop_placeholder(node)


class LinkError(ValueError):
    """错误只带字段和固定原因，不附实际地址或正文。"""


def _share_identity(raw: str, *, text: bool) -> tuple[str, str, str, str, str] | None:
    if raw.startswith("//"):
        raw = "https:" + raw  # 微信图文页面为 HTTPS；保留其它显式协议。
    elif text and "://" not in raw and ":" not in raw.split("/", 1)[0]:
        raw = "https://" + raw
    if not raw.isascii() or re.search(r"[\s\\\x00-\x1f\x7f]", raw):
        return None
    try:
        url = urlsplit(raw)
    except ValueError:
        return None
    host = url.netloc.lower()
    if (url.scheme not in {"http", "https"} or host not in _SHARE_PARAMS
            or not _SHARE_PATH.fullmatch(url.path)):
        return None
    if url.fragment or "?" in raw and not url.query:
        return None
    if url.query:
        seen: set[str] = set()
        for entry in url.query.split("&"):
            part = _QUERY_PARAM.fullmatch(entry)
            if not part or part[1] in seen or part[1] not in _SHARE_PARAMS[host]:
                return None
            seen.add(part[1])
    # 保留路径及查询原样；空片段和没有片段也不混用。
    return url.scheme, host, url.path, url.query, "#" if "#" in raw else ""


def _text_targets(text: str) -> Iterator[str]:
    # 这只用于显示文字，不改动实际 href。每层解码前的地址也必须通过审查。
    for _ in range(4):
        text = unescape(text).translate(_INVISIBLE_TEXT)
        text = _HOST_DOT.sub(".", text)
        text = _TEXT_BOUNDARY.sub(" ", text).translate(_FULLWIDTH_ASCII)
        yield from (m[0] for m in _URL_TEXT.finditer(text))
        decoded = unescape(text)
        if _ENCODED.search(decoded):
            decoded = unquote(decoded)
        if decoded == text:
            return
        text = decoded
    raise LinkError("无法核实多层编码文字")


def _allowed(owned: Iterable[str]) -> set[tuple[str, str, str, str, str]]:
    # redian 有「地址 (提取码…)」的历史写法。只读每条记录开头的 URL，
    # 不把报错、注释或其它位置碰巧出现的地址变成可信来源。
    out = set()
    for line in owned:
        if not isinstance(line, str) or not line.strip():
            continue
        raw = unescape(line.strip()).translate(_FULLWIDTH_ASCII).split(maxsplit=1)[0]
        ident = _share_identity(raw, text=True)
        if ident:
            out.add(ident)
    return out


class _FragmentGuard(HTMLParser):
    """检查片段解析可能丢弃的标签、属性及声明。"""

    def __init__(self, attr_check: Callable[[str, str, str], None] | None) -> None:
        super().__init__()
        self.attr_check = attr_check

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _PASSIVE_TAGS or len({key for key, _ in attrs}) != len(attrs):
            raise LinkError("有未核实的导航组件或重复属性")
        if self.attr_check is not None:
            for key, value in attrs:
                self.attr_check(tag, key, value or "")

    def handle_endtag(self, tag: str) -> None:
        if tag not in _PASSIVE_TAGS:
            raise LinkError("有未核实的导航组件")

    def handle_decl(self, decl: str) -> None:
        raise LinkError("有未核实的 HTML 声明")

    def unknown_decl(self, data: str) -> None:
        raise LinkError("有未核实的 HTML 声明")

    def handle_pi(self, data: str) -> None:
        raise LinkError("有未核实的 HTML 指令")


def _known_tag_errors(log: list) -> bool:
    """解析错误日志里，除「已知白名单标签不被 libxml2 认识」外没有别的问题。"""
    known = _PASSIVE_TAGS - {"br", "hr", "img", "wbr"}
    unknown = re.compile(r"^Tag (\S+) invalid$")
    for entry in log:
        if entry.type_name in _LXML_UNKNOWN_TAG:
            m = unknown.match(str(entry.message).strip())
            if m and m[1] in known:
                continue
        return False
    return True


def _body_root(content: str, attr_check: Callable[[str, str, str], None] | None = None
               ) -> etree._Element:
    try:
        if "\x00" in content:
            raise LinkError("HTML 含空字符")
        guard = _FragmentGuard(attr_check)
        guard.feed(content)
        guard.close()
        # 严格解析先跑一遍，保留旧行为对结构完整性的要求。
        strict_log: list = []
        try:
            strict_parser = html.HTMLParser(recover=False, no_network=True)
            root = html.fragment_fromstring(content, create_parent="div", parser=strict_parser)
            strict_log = list(strict_parser.error_log)
        except etree.LxmlError:
            # 若严格模式失败，用容错模式重建；只放过已知标签未被识别这一种告警，
            # 其余错误（错嵌套、重复属性、CDATA/PI/DOCTYPE 等）仍拦截。
            safe = html.HTMLParser(recover=True, no_network=True)
            root = html.fragment_fromstring(content, create_parent="div", parser=safe)
            if not _known_tag_errors(list(safe.error_log)):
                raise
            strict_log = list(safe.error_log)
        if not _known_tag_errors(strict_log):
            raise LinkError("HTML 结构无法核实")
        return root
    except LinkError:
        raise
    except (AssertionError, ValueError, etree.LxmlError):
        raise LinkError("HTML 结构无法核实") from None


def _drop_placeholder(node: etree._Element) -> None:
    """把纯占位节点从父节点移除，保留它的 tail 文本。

    2026-12-01 实测（7 号 `100000238`，`wx.version` 97475096）：模型侧用
    `<span leaf="">文字</span>` 包住每段文字，编辑区侧是裸文字。剥壳必须像
    `drop_tree()` 一样把内部文字按原位置重新接回父节点（文字在中间时接在
    `parent.text`、在子节点之后时接在前一个子节点的 `tail`），否则比对会错位。
    """
    parent = node.getparent()
    if parent is None:
        return
    idx = parent.index(node)
    tail = node.tail or ""
    parent.remove(node)
    if idx > 0:
        prev = parent[idx - 1]
        prev.tail = (prev.tail or "") + tail
    else:
        parent.text = (parent.text or "") + tail


def _strip_pm_markers(root: etree._Element) -> None:
    """去掉编辑器渲染层的已知标记：占位图/br、单独包图的无属性 span、
    `contenteditable=false` 与 `rich_pages wxw-img`/`list-paddingleft-*` class。

    只动**已确认**的渲染标记；任何一处不符（未知属性、span 里有文字或其它元素、
    图片带 `a` 外壳等）就原样保留，之后仍会被逐字节比较拦下。
    """
    # 先处理占位节点和包裹层，再统一清 class，避免迭代顺序影响结果。
    for node in list(root.iter()):
        if isinstance(node.tag, str) and node.tag in {"img", "br"} and _is_pm_marker(node):
            _drop_placeholder(node)
        elif _is_style_marker(node):
            # 只剥纯数字的样式标记；带其它属性或非数字值原样保留，仍会被比较拦下。
            _unwrap_style_marker(node)
    # 2026-12-01 实测（7 号 `100000238`，`wx.version` 97475096；`_READ_JS` 已在读取
    # 时对编辑区剥掉 `leaf=""`）：模型末尾有一个只含
    # `<mp-style-type data-value="0">` 的空段 `<p>`，编辑器渲染时把整段丢掉。
    # 上一步剥掉标记后，只剩一个「无文字、无子节点」的空块。编辑器丢的是整个块，
    # 所以这里丢「`<p>` + 只有 `style` 属性 + 无文字、无子节点、无其它属性」的
    # 纯样式空段；带 class/id/data-* 或含属性不认识的空块仍会留下差异。
    for node in list(root.iter()):
        if (isinstance(node.tag, str) and node.tag == "p" and not len(node)
                and not (node.text or "").strip() and set(node.attrib) == {"style"}):
            _drop_placeholder(node)
    for node in list(root.iter()):
        if isinstance(node.tag, str) and node.tag == "span":
            # 2026-12-01 实测（7 号 `100000238`，`wx.version` 97475096）：模型侧
            # 用 `<span leaf="">文字</span>` 包住每段文字，编辑区侧是裸文字
            # （`_READ_JS` 只剥掉 `leaf` 属性再摊平纯文字 span，见其上注释）。
            # 这里做同样的事：只认「带空 `leaf` 属性、没有其它属性、没有子元素」
            # 的纯文字 span（无 `leaf` 的 span 编辑器不会摊平，不能在此吞掉），把
            # 文字按原位置接回父节点。span 里混了图片、链接或其它元素时原样保留，
            # 仍会被比较拦下。
            if (not len(node) and node.get("leaf") == ""
                    and not (set(node.attrib) - {"leaf"})):
                parent = node.getparent()
                if parent is not None:
                    idx = parent.index(node)
                    text = (node.text or "") + (node.tail or "")
                    parent.remove(node)
                    if idx > 0:
                        prev = parent[idx - 1]
                        prev.tail = (prev.tail or "") + text
                    else:
                        parent.text = (parent.text or "") + text
                    continue
            kids = list(node)
            # 2026-12-01 实测（16 号 `100000136`，7 号 `100000238`）：连续两张图会被
            # 塞进**同一个**无属性 span（`<span><img/><img/></span>`），模型侧是两张
            # 并列 img。7 号还实测到 `<span leaf=""><img/></span>`：图片装在纯文字
            # 标记壳里。只剥「子节点全是 img、文字与各 img 的 tail 全为空白、除空
            # `leaf` 外无其它属性」的壳；span 里混了文字、锚链接或其它元素时原样
            # 保留，仍会被比较拦下。
            if (kids and all(isinstance(k.tag, str) and k.tag == "img" for k in kids)
                    and not (node.text or "").strip()
                    and not any((k.tail or "").strip() for k in kids)
                    and not (set(node.attrib) - {"leaf"})):
                parent = node.getparent()
                if parent is not None:
                    pos = parent.index(node)
                    first = kids[0]
                    first.text = (node.text or "") + (first.text or "")
                    kids[-1].tail = (kids[-1].tail or "") + (node.tail or "")
                    parent.remove(node)
                    for i, kid in enumerate(kids):
                        parent.insert(pos + i, kid)
    # 2026-11-30 实测：新编辑器把每个块容器的内容再包一层**无属性**的
    # `<section>`（`<li>` 和 `<blockquote>` 都实测出现过；12 个列表项正好多出
    # 228 字节 = 19×12）。只剥「唯一子节点、无属性、子节点不是行内元素」的这一
    # 层；带属性或混排的 section 原样保留，仍会被比较拦下。2026-12-02 实测
    # 29252160 的 `<li><section>适合<strong>…</strong>的人…</section></li>` 也
    # 只满足这一条，但开头文字属于父节点而不是第一个行内元素，所以含行内子元素
    # 的这种交给下面那段单独处理。
    for node in list(root.iter()):
        if not isinstance(node.tag, str) or node.tag not in {"li", "blockquote"}:
            continue
        if len(node) != 1:
            continue
        sec = node[0]
        if not isinstance(sec.tag, str) or sec.tag != "section" or sec.attrib:
            continue
        kids = list(sec)
        if any(isinstance(k.tag, str) and k.tag in _INLINE_TAGS for k in kids):
            continue
        if kids:
            kids[0].text = (sec.text or "") + (kids[0].text or "")
            idx = node.index(sec)
            node.remove(sec)
            for i, kid in enumerate(kids):
                node.insert(idx + i, kid)
            kids[-1].tail = (kids[-1].tail or "") + (sec.tail or "")
        else:
            node.text = (node.text or "") + (sec.text or "")
            node.remove(sec)
    # 2026-12-02 实测（7 号 `100000247`，16 号 `100000162`，`wx.version` 29252160）：
    # 新编辑器在列表项里把「一段行内内容」包进**同级**的无属性 `<section>`。
    # 实测两种形态：`<li><strong>要点</strong><section>续行文字</section></li>`（纯文字
    # 壳）和 `<li><section>适合<strong>…</strong>的人</section></li>`（文字+行内元素
    # 混排）。模型侧这两种都没有那层 section。只剥「`li`/`blockquote` 直接子节点、
    # 零属性、内容是纯文字 + 行内元素」的这一种，且必须按**左侧兄弟的实际内容**
    # 选接法：左侧已有行内元素时，模型侧那段文字本来就是它的 tail，要接回 tail；
    # 左侧是裸文字时，模型侧那段文字是父节点文字，编辑器再把它包进 span（span 壳
    # 会被上一步剥掉），所以接回父节点文字。子节点按原位置逐个插回，末尾文字接到
    # 最后一个子节点的 tail。带属性、含块级/图片、出现在其它容器里的 section 一律
    # 原样保留，仍会被逐字比较拦下。正文审查跑在归一化之前（`LinkAudit.body` 用
    # 原始 HTML），所以壳里的外链照旧会被拦。
    for node in list(root.iter()):
        if not isinstance(node.tag, str) or node.tag not in {"li", "blockquote"}:
            continue
        for sec in [c for c in node if isinstance(c.tag, str) and c.tag == "section"]:
            if sec.attrib or any(not (isinstance(k.tag, str) and k.tag in _INLINE_TAGS)
                                 for k in sec):
                continue
            idx = node.index(sec)
            lead, trail, kids = sec.text or "", sec.tail or "", list(sec)
            prev = node[idx - 1] if idx > 0 else None
            if prev is not None and isinstance(prev.tag, str):
                prev.tail = (prev.tail or "") + lead
            else:
                node.text = (node.text or "") + lead
            node.remove(sec)
            for i, kid in enumerate(kids):
                sec.remove(kid)
                node.insert(idx + i, kid)
            if not trail:
                continue
            if kids:
                kids[-1].tail = (kids[-1].tail or "") + trail
            elif prev is not None:
                prev.tail = (prev.tail or "") + trail
            else:
                node.text = (node.text or "") + trail
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        if node.get("contenteditable") == "false":
            del node.attrib["contenteditable"]
        # 编辑器把 `data-src` 镜像成 `src`；只在模型侧原本没有 src 时视为渲染镜像，
        # 两侧都有的（图片可能带 `src`）目录仍按原样比较。
        if node.tag == "img":
            ds, src = node.get("data-src"), node.get("src")
            if ds and src == ds:
                del node.attrib["src"]
        if "class" in node.attrib:
            cls = node.get("class", "").split()
            own = [c for c in cls if not _PM_EDITOR_CLASS.match(c)]
            if own:
                node.attrib["class"] = " ".join(own)
            else:
                del node.attrib["class"]


def canonical_body(content: str) -> str:
    """比较格式等价的正文：只统一 HTML 序列化、编辑器渲染标记和块之间排版空白。"""
    root = _body_root(content)
    _strip_pm_markers(root)
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        attrs = sorted(node.attrib.items())
        node.attrib.clear()
        node.attrib.update(attrs)
        if (len(node) and node[0].tag in _BLOCK_TAGS
                and node.text is not None and not node.text.strip() and "\n" in node.text):
            node.text = None
        if (node.tag in _PW_SEPARATORS and node.tail is not None and not node.tail.strip()
                and "\n" in node.tail):
            node.tail = None
    return html.tostring(root, encoding="unicode", method="html")


class LinkAudit:
    def __init__(self, owned: Iterable[str] | None) -> None:
        self.allowed = _allowed(owned or ())

    def _target(self, value: str, field: str, *, text: bool) -> None:
        ident = _share_identity(value, text=text)
        if ident not in self.allowed:
            reason = ("不在本篇我方链接白名单" if ident and self.allowed
                      else "无法确认是本篇我方直达分享链接")
            raise LinkError(f"{field}：{reason}")

    def text(self, value: str, field: str) -> None:
        try:
            targets = set(_text_targets(value))
        except LinkError as exc:
            raise LinkError(f"{field}：{exc}") from None
        for target in sorted(targets):
            self._target(target, field, text=True)

    def destination(self, value: str, field: str, *, anchor: bool = False) -> None:
        if anchor and _LOCAL_ANCHOR.fullmatch(value):
            return
        self._target(value, field, text=False)

    def _attr(self, tag: str, key: str, value: str) -> None:
        if key not in _COMMON_ATTRS and key not in _TAG_ATTRS.get(tag, ()):
            raise LinkError("有未核实的导航属性或组件")
        if key == "href":
            self.destination(value, "跳转地址", anchor=True)
        elif key in {"alt", "title", "aria-label"}:
            self.text(value, "显示文字")
        elif ((key in {"style", "data-original-style"} and _ACTIVE_STYLE.search(value))
              or (key == "class" and _COMPONENT_CLASS.search(value))):
            raise LinkError("有未核实的导航样式或组件")
        elif key in {"src", "data-src"}:
            try:
                if urlsplit(value).scheme in {"", "http", "https"}:
                    return  # 普通图片资源，不是读者跳转地址。
            except ValueError:
                pass
            raise LinkError("有未核实的图片资源属性")
        elif key == "data-value" and tag == "mp-style-type":
            if re.fullmatch(r"[0-9]{1,4}", value) is None:
                raise LinkError("有未核实的样式类型标记")
            return
        elif key == "leaf" and tag == "span" and value != "":
            raise LinkError("有未核实的编辑属性")
        elif key == "contenteditable" and value != "false":
            raise LinkError("有未核实的编辑属性")

    def body(self, content: str, *, field: str = "正文") -> None:
        try:
            root = _body_root(content, self._attr)
            words: list[str] = []
            self._walk(root, words)
            self.text("".join(words), "显示文字")
        except LinkError as exc:
            raise LinkError(f"{field}：{exc}") from None

    def _walk(self, node: etree._Element, words: list[str]) -> None:
        if isinstance(node, etree._Comment):
            return
        tag = node.tag
        if not isinstance(tag, str) or tag not in _PASSIVE_TAGS:
            raise LinkError("有未核实的导航组件")
        for key, value in node.attrib.items():
            self._attr(tag, key, value)
        split = tag in _BLOCK_TAGS or tag in {"br", "img"}
        if split:
            words.append(" ")
        words.append(node.text or "")
        for child in node:
            self._walk(child, words)
            words.append(child.tail or "")
        if split:
            words.append(" ")
