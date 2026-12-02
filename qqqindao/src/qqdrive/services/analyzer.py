"""分析器：回答「**别人是怎么发帖的**」。

纯规则驱动，**不依赖 LLM** —— LLM 只作为可选的语义增强层（见 `agent/llm.py`）。
这样保证：没有 API key 也能跑出完整结论，且结论可复现。

七个维度：
    时间  发帖时段分布、峰值
    类型  短贴/长贴占比
    标题  长度、高频词、模板前缀
    正文  长度分布
    媒体  带图率
    链接  承载方式分布、网盘类型、可解析率
    作者  独立作者数、集中度
"""

from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field
from typing import Any

from qqdrive.analyzer.pan import pan_label
from qqdrive.models.entities import (
    RESOLVE_OK,
    Feed,
    ResourceLink,
)
from qqdrive.store.repository import Store

#: 标题高频词表（命中即计数）
TITLE_KEYWORDS = (
    "全集", "合集", "完结", "更新", "4K", "1080P", "高清", "国语", "中字",
    "免费", "分享", "资源", "短剧", "电视剧", "电影", "动漫", "小说", "教程",
    "综艺", "有声", "壁纸", "书籍", "PDF",
)

_BRACKET_PREFIX_RE = re.compile(r"^\s*([《【\[（(][^》】\]）)]{1,14}[》】\]）)])")


@dataclass(slots=True)
class LinkProfile:
    """链接承载与解析的画像。"""

    total: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)
    by_pan: dict[str, int] = field(default_factory=dict)
    resolved: int = 0
    resolvable_ratio: float = 0.0
    posts_with_link: int = 0
    posts_total: int = 0

    @property
    def pan_labels(self) -> dict[str, int]:
        return {pan_label(k): v for k, v in self.by_pan.items()}


@dataclass(slots=True)
class ChannelProfile:
    """频道画像。"""

    guild_id: str
    guild_name: str = ""
    feeds_total: int = 0
    time_span: tuple[int, int] | None = None
    feed_type_dist: dict[str, int] = field(default_factory=dict)
    title_len_median: int = 0
    title_keywords: dict[str, int] = field(default_factory=dict)
    title_prefixes: list[tuple[str, int]] = field(default_factory=list)
    content_len_median: int = 0
    with_image_ratio: float = 0.0
    peak_hours: list[tuple[int, int]] = field(default_factory=list)
    authors_total: int = 0
    top_authors: list[tuple[str, int]] = field(default_factory=list)
    author_concentration: float = 0.0
    engagement: dict[str, float] = field(default_factory=dict)
    links: LinkProfile = field(default_factory=LinkProfile)
    insights: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "guild_id": self.guild_id, "guild_name": self.guild_name,
            "feeds_total": self.feeds_total,
            "feed_type_dist": self.feed_type_dist,
            "title_len_median": self.title_len_median,
            "title_keywords": self.title_keywords,
            "title_prefixes": self.title_prefixes,
            "content_len_median": self.content_len_median,
            "with_image_ratio": round(self.with_image_ratio, 4),
            "peak_hours": self.peak_hours,
            "authors_total": self.authors_total,
            "top_authors": self.top_authors,
            "author_concentration": round(self.author_concentration, 4),
            "engagement": {k: round(v, 2) for k, v in self.engagement.items()},
            "links": {
                "total": self.links.total, "by_kind": self.links.by_kind,
                "by_pan": self.links.pan_labels,
                "resolved": self.links.resolved,
                "resolvable_ratio": round(self.links.resolvable_ratio, 4),
                "posts_with_link": self.links.posts_with_link,
                "posts_total": self.links.posts_total,
            },
            "insights": self.insights,
        }


def analyze_guild(store: Store, guild_id: str) -> ChannelProfile:
    """对本地已采集的数据做画像分析。"""
    feeds = store.list_feeds(guild_id=guild_id)
    links = store.list_links(guild_id=guild_id)
    channel = store.get_channel(guild_id)

    p = ChannelProfile(guild_id=guild_id,
                       guild_name=(channel.name if channel else ""))
    p.feeds_total = len(feeds)
    if not feeds:
        p.insights.append("本地库没有该频道的帖子，请先执行采集。")
        return p

    _fill_time(p, feeds)
    _fill_type(p, feeds)
    _fill_text(p, feeds)
    _fill_authors(p, feeds)
    _fill_engagement(p, feeds)
    _fill_links(p, feeds, links)
    _derive_insights(p)
    return p


# --- 各维度 ---


def _fill_time(p: ChannelProfile, feeds: list[Feed]) -> None:
    ts = [f.create_time for f in feeds if f.create_time]
    if not ts:
        return
    p.time_span = (min(ts), max(ts))
    hours = collections.Counter(_hour_of(t) for t in ts)
    p.peak_hours = hours.most_common(5)


def _fill_type(p: ChannelProfile, feeds: list[Feed]) -> None:
    dist = collections.Counter(f.feed_type for f in feeds)
    p.feed_type_dist = {
        {1: "短贴", 2: "长贴"}.get(k, f"未知({k})"): v for k, v in dist.most_common()
    }


def _fill_text(p: ChannelProfile, feeds: list[Feed]) -> None:
    titles = [f.title for f in feeds if f.title.strip()]
    if titles:
        lens = sorted(len(t) for t in titles)
        p.title_len_median = lens[len(lens) // 2]
        kw = collections.Counter()
        for t in titles:
            for w in TITLE_KEYWORDS:
                if w in t:
                    kw[w] += 1
        p.title_keywords = dict(kw.most_common(10))
        pref = collections.Counter()
        for t in titles:
            m = _BRACKET_PREFIX_RE.match(t)
            if m:
                pref[m.group(1)] += 1
        p.title_prefixes = pref.most_common(6)

    bodies = sorted(len(f.content) for f in feeds)
    p.content_len_median = bodies[len(bodies) // 2] if bodies else 0
    p.with_image_ratio = sum(1 for f in feeds if f.images) / len(feeds)


def _fill_authors(p: ChannelProfile, feeds: list[Feed]) -> None:
    authors = collections.Counter(f.author or f.author_id or "(未知)" for f in feeds)
    p.authors_total = len(authors)
    p.top_authors = authors.most_common(5)
    p.author_concentration = (authors.most_common(1)[0][1] / len(feeds)) if feeds else 0.0


def _fill_engagement(p: ChannelProfile, feeds: list[Feed]) -> None:
    n = len(feeds)
    p.engagement = {
        "prefer_total": sum(f.prefer_count for f in feeds),
        "comment_total": sum(f.comment_count for f in feeds),
        "prefer_avg": sum(f.prefer_count for f in feeds) / n,
        "comment_avg": sum(f.comment_count for f in feeds) / n,
    }


def _fill_links(p: ChannelProfile, feeds: list[Feed],
                links: list[ResourceLink]) -> None:
    lp = p.links
    lp.total = len(links)
    lp.posts_total = len(feeds)
    lp.by_kind = dict(collections.Counter(l.kind for l in links))
    lp.by_pan = dict(collections.Counter(l.pan_type for l in links))
    lp.resolved = sum(1 for l in links if l.resolve_status == RESOLVE_OK)
    lp.resolvable_ratio = (lp.resolved / lp.total) if lp.total else 0.0
    lp.posts_with_link = len({l.feed_id for l in links})


def _derive_insights(p: ChannelProfile) -> None:
    """把统计结论转成一句句人话。"""
    if p.feed_type_dist:
        top = max(p.feed_type_dist.items(), key=lambda kv: kv[1])
        ratio = top[1] / max(1, p.feeds_total)
        p.insights.append(f"帖子以「{top[0]}」为主，占 {ratio:.0%}。")

    if p.peak_hours:
        h, c = p.peak_hours[0]
        p.insights.append(f"发布高峰在 {h:02d} 时（{c} 条）。")

    if p.author_concentration >= 0.3:
        name, cnt = p.top_authors[0]
        p.insights.append(
            f"作者高度集中：Top1「{name}」发了 {cnt} 条，占 {p.author_concentration:.0%}"
            " —— 更像单人批量运营，而非社区。")

    e = p.engagement
    if e.get("prefer_avg", 1) < 1 and e.get("comment_avg", 1) < 1:
        p.insights.append("互动极低（平均点赞/评论均不足 1）—— 该频道是分发渠道，不是交流社区。")

    lp = p.links
    if lp.posts_total:
        p.insights.append(
            f"{lp.posts_with_link}/{lp.posts_total} 条帖子含资源线索，"
            f"其中 {lp.resolved} 条已解析成可用分享链接"
            f"（可解析率 {lp.resolvable_ratio:.0%}）。")
    if lp.by_pan:
        top_pan = max(lp.by_pan.items(), key=lambda kv: kv[1])
        p.insights.append(f"主用网盘：{pan_label(top_pan[0])}（{top_pan[1]} 条线索）。")


def _hour_of(ts: int) -> int:
    import datetime
    try:
        return datetime.datetime.fromtimestamp(ts).hour
    except (OverflowError, OSError, ValueError):
        return -1
