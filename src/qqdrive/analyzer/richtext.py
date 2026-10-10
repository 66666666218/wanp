"""正文富文本解析（**必须走纯协议**）。

关键结论（2026-10-11 实测）：

    CLI 的简化输出只给 displayText（如"夸克网盘分享"），**丢掉 href**；
    而 MCP 原始响应的 feed.contents.contents[] 里完整保留了：

        {"type": 3,                      # 3 = URL
         "patternId": "2",
         "urlContent": {"displayText": "夸克网盘分享",
                        "type": 10,      # 10 = 夸克网盘专用链接类型
                        "url": "https://pan.quark.cn/s/58de868a4965"}}

    实测同一批样本：CLI 通道测得 0% 含链接，纯协议测得 **40%**。

另：**标题里的链接是服务端主动降级的** —— title.contents 里直接是
"…链接：[链接] " 的纯文本，没有 type=3 元素，任何通道都拿不到。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 内容类型
SEG_TEXT = 1
SEG_AT = 2
SEG_URL = 3
SEG_EMOJI = 4
SEG_ICON = 7
SEG_TOPIC = 8

TYPE_NAMES = {
    SEG_TEXT: "text", SEG_AT: "at", SEG_URL: "url",
    SEG_EMOJI: "emoji", SEG_ICON: "icon", SEG_TOPIC: "topic",
}

#: urlContent.type → 网盘类型（实测 10 = 夸克）
URL_TYPE_PAN = {
    10: "quark",
}


@dataclass(frozen=True, slots=True)
class Segment:
    """正文里的一个内容片段。"""

    kind: str                 # text / at / url / emoji / icon / topic
    text: str = ""            # 文本内容或展示文字
    url: str | None = None     # 仅 kind=url
    pan_type: str = "unknown"  # 仅 kind=url
    url_type: int | None = None  # urlContent.type 原始值
    user_id: str | None = None   # 仅 kind=at
    topic_name: str | None = None  # 仅 kind=topic


@dataclass(slots=True)
class RichText:
    """一条帖子的正文解析结果。"""

    segments: list[Segment] = field(default_factory=list)

    @property
    def text(self) -> str:
        """还原为纯文本（url 段用 displayText 占位）。"""
        return "".join(s.text for s in self.segments)

    @property
    def urls(self) -> list[Segment]:
        """全部超链接片段。"""
        return [s for s in self.segments if s.kind == "url" and s.url]

    @property
    def pan_urls(self) -> list[Segment]:
        """识别出网盘类型的链接。"""
        return [s for s in self.urls if s.pan_type != "unknown"]

    @property
    def at_users(self) -> list[str]:
        return [s.user_id for s in self.segments if s.kind == "at" and s.user_id]

    @property
    def topics(self) -> list[str]:
        return [s.topic_name for s in self.segments if s.kind == "topic" and s.topic_name]


def parse_richtext(node: Any) -> RichText:
    """解析 MCP 响应里的 contents 结构。

    Args:
        node: `feed.contents`（含 `contents` 数组）或直接是 `contents` 数组。

    Returns:
        RichText: 解析后的片段列表。
    """
    items = _as_items(node)
    rt = RichText()
    for item in items:
        if not isinstance(item, dict):
            continue
        rt.segments.append(_parse_segment(item))
    return rt


def _as_items(node: Any) -> list[Any]:
    if isinstance(node, list):
        return node
    if isinstance(node, dict):
        inner = node.get("contents")
        if isinstance(inner, list):
            return inner
    return []


def _parse_segment(item: dict[str, Any]) -> Segment:
    seg_type = item.get("type")

    if seg_type == SEG_URL:
        uc = item.get("urlContent") or {}
        url_type = uc.get("type")
        return Segment(
            kind="url",
            text=str(uc.get("displayText") or uc.get("url") or ""),
            url=uc.get("url"),
            pan_type=URL_TYPE_PAN.get(url_type, _guess_pan(uc.get("url"))),
            url_type=url_type,
        )

    if seg_type == SEG_AT:
        ac = item.get("atContent") or {}
        user = ac.get("user") or {}
        return Segment(kind="at", text=str(user.get("nick") or ""),
                       user_id=str(user.get("id") or "") or None)

    if seg_type == SEG_TOPIC:
        tc = item.get("topicContent") or {}
        name = tc.get("topicName") or ""
        return Segment(kind="topic", text=f"#{name}" if name else "",
                       topic_name=str(name) or None)

    if seg_type == SEG_EMOJI:
        ec = item.get("emojiContent") or {}
        return Segment(kind="emoji", text=str(ec.get("name") or ""))

    if seg_type == SEG_ICON:
        return Segment(kind="icon", text="")

    # 默认按文本处理
    tc = item.get("textContent") or {}
    return Segment(kind=TYPE_NAMES.get(seg_type, "text"), text=str(tc.get("text") or ""))


def _guess_pan(url: Any) -> str:
    """从 URL 粗判网盘类型（urlContent.type 未知时的兜底）。"""
    s = str(url or "").lower()
    for key, pan in (("quark", "quark"), ("baidu", "baidu"), ("ali", "aliyun"),
                     ("115", "115"), ("123", "123"), ("189", "tianyi"),
                     ("uc.cn", "uc"), ("xunlei", "xunlei")):
        if key in s:
            return pan
    return "unknown"


def extract_from_feed(feed: dict[str, Any]) -> RichText:
    """从 feed 详情对象中提取正文富文本。"""
    return parse_richtext(feed.get("contents"))
