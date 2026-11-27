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
_PASSIVE_TAGS = _BLOCK_TAGS | frozenset("""
    a abbr b br cite code del em i img ins mark s small span strong sub sup u wbr
""".split())
_COMMON_ATTRS = frozenset({"id", "class", "style", "lang", "dir", "title", "aria-label", "align"})
_IMAGE_ATTRS = frozenset("""
    alt src width height loading decoding referrerpolicy draggable data-src data-w data-ratio
    data-type data-s data-imgfileid data-galleryid data-cropselx1 data-cropselx2 data-cropsely1
    data-cropsely2 data-backw data-backh data-width data-height data-original-style
""".split())
_TAG_ATTRS = {
    "a": frozenset({"href", "name", "target", "rel"}),
    "img": _IMAGE_ATTRS,
    "ol": frozenset({"start"}),
    "li": frozenset({"value"}),
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan", "scope"}),
}
_COMPONENT_CLASS = re.compile(r"weapp|mini[-_]?program|appmsg[-_]?link|link[-_]?card", re.I)
_ACTIVE_STYLE = re.compile(r"\\|@|\b(?:url|expression|attr)\s*\(|behavior\s*:", re.I)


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


def _body_root(content: str, attr_check: Callable[[str, str, str], None] | None = None
               ) -> etree._Element:
    try:
        if "\x00" in content:
            raise LinkError("HTML 含空字符")
        guard = _FragmentGuard(attr_check)
        guard.feed(content)
        guard.close()
        parser = html.HTMLParser(recover=False, no_network=True)
        return html.fragment_fromstring(content, create_parent="div", parser=parser)
    except LinkError:
        raise
    except (AssertionError, ValueError, etree.LxmlError):
        raise LinkError("HTML 结构无法核实") from None


def canonical_body(content: str) -> str:
    """比较格式等价的正文：只统一 HTML 序列化和块之间的排版空白。"""
    root = _body_root(content)
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        attrs = sorted(node.attrib.items())
        node.attrib.clear()
        node.attrib.update(attrs)
        if (len(node) and node[0].tag in _BLOCK_TAGS
                and node.text is not None and not node.text.strip() and "\n" in node.text):
            node.text = None
        if (node.tag in _BLOCK_TAGS and node.tail is not None and not node.tail.strip()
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
