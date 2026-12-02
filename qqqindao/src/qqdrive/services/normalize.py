"""响应归一化：把两种通道的**不同结构**统一成领域实体。

⚠️ 这是本项目最容易出错的地方 —— 两个通道返回的形状**不一样**：

| | MCP（纯协议） | CLI（子进程） |
| --- | --- | --- |
| 命名 | **camelCase** | snake_case |
| 列表正文 | `feeds[].contents.contents[]` **完整** | `feeds[].content_snippet` **截断** |
| `feedType` | ✅ 有 | ❌ 无 |
| 链接 | ✅ `urlContent.url` **列表里就有** | ❌ 被丢弃，需另取详情 |

**实测结论（2026-10-11）**：MCP 的**列表接口已包含全部所需数据**，
因此纯协议路径下**不需要二次详情调用** —— 这既简化了流程，也省掉 N 次配额。

两条路径都必须支持：MCP 是主，CLI 是降级。
"""

from __future__ import annotations

from typing import Any

from qqdrive.analyzer import richtext
from qqdrive.analyzer.kouling import ASCII_TOKEN_RE, find_cjk_tokens
from qqdrive.analyzer.pan import find_pan_urls
from qqdrive.models.entities import (
    LINK_KIND_COMMENT,
    LINK_KIND_HYPERLINK,
    LINK_KIND_KOUling,
    LINK_KIND_PLAIN_URL,
    Board,
    Channel,
    Feed,
    ResourceLink,
)

# --- 频道 / 版块 ---
#
# ⚠️ 这几个接口的**云端原始形状**与 CLI 简化后的完全不同，且**字段是 base64**：
#     search-guild-content  → tabContentResult.resultItems[{id, name(base64)}]
#     get-guild-channel-list→ guildInfoList[{guildId, channelList[{channelId, channelName(base64)}]}]
#     get-my-join-guild-info→ 只有 {bytesCookie}（是翻页游标，不是频道列表）
# MCP 给的是原始数据，**解码与扁平化是 CLI 干的活** —— 纯协议必须自己做。


def decode_b64(text: Any) -> str:
    """云端部分字段是 base64 编码的文本（如频道名）。解不开就原样返回。"""
    s = str(text or "")
    if not s:
        return ""
    import base64
    import binascii
    try:
        raw = base64.b64decode(s, validate=True)
        decoded = raw.decode("utf-8")
        # 只在解出来像人话时才采用，避免把普通 ASCII 误解
        if decoded and not decoded.isascii():
            return decoded
        return decoded or s
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return s


def normalize_channel_search(data: dict[str, Any]) -> list[Channel]:
    """归一化频道搜索结果。兼容原始形状与 CLI 扁平形状。"""
    out: list[Channel] = []

    # CLI 扁平形状
    for c in data.get("channels") or []:
        gid = str(c.get("guild_id") or "")
        if gid:
            out.append(Channel(guild_id=gid, name=str(c.get("name") or ""),
                               profile=str(c.get("profile") or ""),
                               member_count=int(c.get("member_count") or 0),
                               guild_number=str(c.get("guild_number") or ""),
                               share_url=str(c.get("share_url") or "")))
    if out:
        return out

    # 云端原始形状
    items = ((data.get("tabContentResult") or {}).get("resultItems")) or []
    for it in items:
        gid = str(it.get("id") or "")
        if gid:
            out.append(Channel(guild_id=gid, name=decode_b64(it.get("name")),
                               profile=decode_b64(it.get("subTitle") or it.get("summary"))))
    return out


def normalize_my_guilds(data: dict[str, Any]) -> list[Channel]:
    """归一化「我加入的频道」（`get-my-join-guild-info`）。

    ⚠️ 字段**全是 base64**（`bytesGuildName` / `bytesGuildNumber` / `bytesProfile`），
    不 decode 出来就是一串乱码。
    """
    out: list[Channel] = []
    for it in data.get("msgRspSortGuilds") or []:
        gid = str(it.get("uint64GuildId") or "")
        if not gid:
            continue
        info = it.get("msgGuildInfo") or {}
        out.append(Channel(
            guild_id=gid,
            name=decode_b64(info.get("bytesGuildName")),
            profile=decode_b64(info.get("bytesProfile")),
            member_count=int(info.get("uint32MemberNum") or 0),
            guild_number=decode_b64(info.get("bytesGuildNumber")),
            joined=True,
        ))
    return out


def normalize_boards(data: dict[str, Any], guild_id: str) -> list[Board]:
    """归一化版块列表。兼容原始嵌套形状与 CLI 扁平形状。"""
    out: list[Board] = []

    for b in data.get("channels") or []:
        cid = str(b.get("channel_id") or "")
        if cid:
            out.append(Board(guild_id=str(b.get("guild_id") or guild_id),
                             channel_id=cid, name=decode_b64(b.get("name")
                                                             or b.get("channel_name"))))
    if out:
        return out

    for gi in data.get("guildInfoList") or []:
        gid = str(gi.get("guildId") or guild_id)
        for ch in gi.get("channelList") or []:
            cid = str(ch.get("channelId") or "")
            if cid:
                out.append(Board(guild_id=gid, channel_id=cid,
                                 name=decode_b64(ch.get("channelName"))))
    return out


# --- 评论（第四种承载方式）---
#
# ⚠️ 实测（2026-10-11）：不少频道**正文只写"自取⬇️"，资源口令藏在评论里**，
# 而且评论的 `content` 是 **base64 编码的 protobuf**，解出来才是人话：
#
#     我用夸克网盘给你分享了「D 斗」，点击链接或复制整段内容，打开「夸克APP」即可获取。
#     /~07f63apjcb~:/
#
# 资源名还被刻意打断（`H‑火‑柴‑盒‑.`、`C.此.处.通.往.星.`）以规避检测。

_PRINTABLE_RE = None


def decode_comment_content(content: Any) -> str:
    """解开评论 `content`：base64 → 去掉控制字节的可读文本。

    解不开就按原样返回 —— 有些通道的评论本来就是明文。
    """
    global _PRINTABLE_RE
    if _PRINTABLE_RE is None:
        import re
        _PRINTABLE_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]+")

    s = str(content or "")
    if not s:
        return ""
    import base64
    import binascii
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        return s                      # 不是 base64 → 本来就是明文
    text = raw.decode("utf-8", "ignore")
    if not text:
        return s
    return _PRINTABLE_RE.sub(" ", text).strip()


def normalize_comments(data: dict[str, Any]) -> list[dict[str, Any]]:
    """归一化评论响应。兼容 `vecComment` 与 CLI 扁平形状。"""
    items = data.get("vecComment")
    if items is None:
        items = data.get("comments") or []
    if isinstance(items, dict):
        items = [items]
    out: list[dict[str, Any]] = []
    for c in items:
        if not isinstance(c, dict):
            continue
        out.append({
            "comment_id": str(c.get("id") or ""),
            "text": decode_comment_content(c.get("content")),
            "create_time": int(str(c.get("createTime") or 0) or 0),
            "author": str((c.get("postUser") or {}).get("nick") or ""),
        })
    return out


def extract_links_from_comments(comments: list[dict[str, Any]],
                                feed: Feed) -> list[ResourceLink]:
    """从评论里抽资源线索（口令为主）。

    这是**正文没线索时**的兜底 —— 正是那些被判"非资源号"的频道真正的资源所在。
    """
    links: list[ResourceLink] = []
    seen: set[str] = set()
    for c in comments:
        text = str(c.get("text") or "")
        if not text:
            continue
        for m in ASCII_TOKEN_RE.finditer(text):
            key = m.group(0)
            if key in seen:
                continue
            seen.add(key)
            links.append(ResourceLink(feed_id=feed.feed_id, guild_id=feed.guild_id,
                                      kind=LINK_KIND_COMMENT, pan_type="unknown_token",
                                      display_text="评论口令", raw=key))
        for token in find_cjk_tokens(text):
            if token in seen:
                continue
            seen.add(token)
            links.append(ResourceLink(feed_id=feed.feed_id, guild_id=feed.guild_id,
                                      kind=LINK_KIND_COMMENT, pan_type="unknown_token",
                                      display_text="评论口令", raw=token))
    return links


# --- 列表/详情响应 → Feed ---


def normalize_feeds(data: dict[str, Any]) -> list[Feed]:
    """归一化列表响应（自动识别 MCP / CLI 形状）。"""
    raw_feeds = data.get("feeds") or []
    out: list[Feed] = []
    for rf in raw_feeds:
        if not isinstance(rf, dict):
            continue
        feed = _normalize_mcp_feed(rf) if _is_mcp_feed(rf) else _normalize_cli_feed(rf)
        if feed:
            out.append(feed)
    return out


def normalize_feed_detail(data: dict[str, Any]) -> Feed | None:
    """归一化详情响应。"""
    feed = data.get("feed") or data
    if not isinstance(feed, dict):
        return None
    return _normalize_mcp_feed(feed) if _is_mcp_feed(feed) else _normalize_cli_feed(feed)


def _is_mcp_feed(rf: dict[str, Any]) -> bool:
    """MCP 形状的特征：`contents.contents` / `poster` / 主键叫 `id`。"""
    return "poster" in rf or "contents" in rf or ("id" in rf and "feed_id" not in rf)


def _normalize_mcp_feed(rf: dict[str, Any]) -> Feed | None:
    feed_id = str(rf.get("id") or "").strip()
    if not feed_id:
        return None

    title_rt = richtext.parse_richtext(rf.get("title"))
    body_rt = richtext.parse_richtext(rf.get("contents"))
    info = rf.get("channelInfo") or {}
    sign = info.get("sign") or {}
    poster = rf.get("poster") or {}
    images = rf.get("images") or []

    try:
        ct = int(str(rf.get("createTime") or 0))
    except ValueError:
        ct = 0

    return Feed(
        feed_id=feed_id,
        guild_id=str(sign.get("guildId") or ""),
        author=str(poster.get("nick") or ""),
        author_id=str(poster.get("id") or ""),
        title=title_rt.text.strip(),
        content=body_rt.text,
        feed_type=int(rf.get("feedType") or 0),
        channel_id=str(sign.get("channelId") or ""),
        channel_name=str(info.get("name") or ""),
        images=len(images) if isinstance(images, list) else 0,
        create_time=ct,
        # MCP 列表已含完整数据，视为已取详情
        detail_fetched=True,
        raw=rf,
    )


def _normalize_cli_feed(rf: dict[str, Any]) -> Feed | None:
    feed_id = str(rf.get("feed_id") or "").strip()
    if not feed_id:
        return None
    try:
        ct = int(rf.get("create_time_raw") or 0)
    except (TypeError, ValueError):
        ct = 0
    return Feed(
        feed_id=feed_id,
        guild_id=str(rf.get("guild_id") or ""),
        author=str(rf.get("author") or ""),
        author_id=str(rf.get("author_id") or ""),
        title=str(rf.get("title") or ""),
        content=str(rf.get("content") or rf.get("content_snippet") or ""),
        feed_type=int(rf.get("feed_type") or 0),
        channel_id=str(rf.get("channel_id") or ""),
        channel_name=str(rf.get("channel_name") or ""),
        images=len(rf.get("images") or []),
        comment_count=int(rf.get("comment_count") or 0),
        prefer_count=int(rf.get("prefer_count") or 0),
        create_time=ct,
        create_time_str=str(rf.get("create_time") or ""),
        share_url=str(rf.get("share_url") or ""),
        # CLI 列表是截断摘要 → 仍需详情
        detail_fetched=bool(rf.get("content")),
        raw=rf,
    )


# --- Feed → 资源线索 ---


def extract_links(feed: Feed) -> list[ResourceLink]:
    """从帖子里抽取全部资源线索。

    三类来源，按可靠性排序：
      1. **正文超链接** —— MCP 的 `urlContent.url`，最可靠（实测占 40%）
      2. **网盘明文 URL** —— 正文里直接写的链接
      3. **口令** —— ASCII `/~TOKEN~:/` 或中文串（需带引导词）
    """
    links: list[ResourceLink] = []
    seen: set[str] = set()

    def add(kind: str, raw: str, pan_type: str = "unknown", display: str = "") -> None:
        key = f"{kind}|{raw}"
        if key in seen or not raw:
            return
        seen.add(key)
        links.append(ResourceLink(feed_id=feed.feed_id, guild_id=feed.guild_id,
                                  kind=kind, pan_type=pan_type, display_text=display, raw=raw))

    # 1) 正文超链接
    for seg in richtext.extract_from_feed(feed.raw).urls:
        href = str(seg.url or "")
        if href:
            add(LINK_KIND_HYPERLINK, href, seg.pan_type or "unknown", seg.text)

    # 2) 明文网盘 URL（正文里直接写的）
    text = f"{feed.title}\n{feed.content}"
    for hit in find_pan_urls(text):
        add(LINK_KIND_PLAIN_URL, hit.value, hit.pan_type)

    # 3) 口令
    for m in ASCII_TOKEN_RE.finditer(text):
        add(LINK_KIND_KOUling, m.group(0), "unknown_token")
    # 中文口令：只取**锚定过引导词**的串（否则会把普通标题整段收进来）
    for token in find_cjk_tokens(text):
        add(LINK_KIND_KOUling, token, "unknown_token")
    return links
