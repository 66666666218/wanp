"""频道 ↔ 资源匹配分析。

回答"**哪个频道适合发什么资源**"，只用数据，不靠猜。

两个输入：

    频道的**内容画像**  —— 这个频道平时都在发什么类别（从已采集的标题里统计）
    资源的**类别**      —— 我们手上这条资源属于什么

输出是一张**匹配矩阵**：每个频道在各类别上的分布，以及"这个频道的主打类别是什么"。

## 匹配口径

    score = 频道在该类别上的帖数占比（0~1）
          × 该频道的质量分（含线索率）

两者都高，才说明"这个频道常发这类资源、而且真的在发资源"。
只看其中一个会被噪声带偏：低质频道也可能碰巧发过几条某类资源。
"""

from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field
from typing import Any

from qqdrive.models.entities import Feed
from qqdrive.store.repository import Store

#: 类别 → 关键词（命中即归类，按顺序优先）
CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("韩剧", ("韩剧", "韩国", "泡菜")),
    ("美剧", ("美剧", "美国", "欧美剧", "英美")),
    ("日剧", ("日剧", "日本")),
    ("港台剧", ("港剧", "TVB", "台剧", "粤语")),
    ("国产剧", ("国产", "国产剧", "内地剧", "央视")),
    ("短剧", ("短剧", "竖屏", "微短剧")),
    ("动漫", ("动漫", "动画", "番剧", "国漫", "日漫", "漫画", "剧场版")),
    ("综艺", ("综艺", "真人秀", "脱口秀", "访谈")),
    ("电影", ("电影", "院线", "大片", "影院")),
    ("有声书", ("有声", "听书", "演播", "播讲", "评书", "广播剧")),
    ("小说", ("小说", "网文", "TXT", "txt", "电子书", "书籍", "PDF", "pdf")),
    ("学习资料", ("学习", "教程", "课程", "考研", "四六级", "考试", "资料",
                  "网课", "真题", "笔记")),
    ("游戏", ("游戏", "手游", "端游", "Galgame", "galgame", "破解", "存档")),
    ("壁纸", ("壁纸", "写真", "摄影", "图片")),
    ("音乐", ("音乐", "DJ", "歌曲", "无损", "FLAC", "flac")),
)

#: 规格/通用词，分类时要先剔除，否则"4K"之类会干扰
_NOISE = ("4K", "1080P", "720P", "2K", "HDR", "DV", "杜比", "高码", "超清", "高清",
          "国语", "中字", "中文字幕", "内封", "内嵌", "简中", "繁中", "双语", "完结",
          "全集", "更新", "分享", "网盘", "夸克", "百度", "迅雷", "资源")


def classify_content(text: str) -> str:
    """判断一段文本属于哪个资源类别。判不出返回「其他」。

    ⚠️ **实测结论：帖子标题基本判不出类别**（76% 落到"其他"）。
    资源标题通常只有剧名（`闪电侠`、`诡秘之主`），类别词根本不在文本里；
    把正文也算进去也只从 76% 降到 70%。**不要指望这个函数做精确分类。**
    """
    t = text or ""
    for name, kws in CATEGORY_RULES:
        for kw in kws:
            if kw in t:
                return name
    return "其他"


#: 频道名 → 定位。**实测频道名比帖子标题信息量大得多**，是更可靠的信号。
CHANNEL_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("动漫", ("动漫", "二次元", "番剧", "国漫", "漫画")),
    ("短剧", ("短剧",)),
    ("学习资料", ("学习", "考研", "四六级", "考试", "资料分享", "网课", "题库")),
    ("有声书", ("有声", "听书", "评书")),
    ("小说", ("小说", "网文", "TXT", "电子书", "书籍")),
    ("影视", ("影视", "电影", "电视剧", "追剧", "剧集", "4k专区", "4K专区", "资源馆")),
    ("网盘综合", ("网盘", "云盘", "资源分享", "资源库", "资源共享", "资源站")),
    ("游戏", ("游戏", "手游", "Galgame")),
    ("软件", ("软件", "工具", "破解")),
)


def classify_channel(name: str) -> str:
    """从**频道名**判断这个频道的定位。

    这是本项目实际可用的频道分类信号 —— 帖子标题判不出来，但频道名写得明明白白
    （`四六级资料分享`、`红果短剧免费看`、`二次元动漫资源库`）。
    """
    n = (name or "").strip()
    if not n:
        return "未分类"
    low = n.lower()
    for label, kws in CHANNEL_RULES:
        for kw in kws:
            if kw.lower() in low:
                return label
    return "未分类"


@dataclass(slots=True)
class ChannelAffinity:
    """一个频道的内容倾向。"""

    guild_id: str
    name: str = ""
    feeds: int = 0
    with_link: int = 0
    #: 各类别帖数
    dist: dict[str, int] = field(default_factory=dict)
    #: 主打类别（帖数最多且占比 ≥ 阈值）
    primary: str = ""
    primary_ratio: float = 0.0
    link_rate: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "guild_id": self.guild_id, "name": self.name,
            "feeds": self.feeds, "with_link": self.with_link,
            "link_rate": round(self.link_rate, 3),
            "primary": self.primary,
            "primary_ratio": round(self.primary_ratio, 3),
            "dist": dict(sorted(self.dist.items(), key=lambda kv: -kv[1])),
        }


#: 判定"主打类别"的最低占比 —— 低于它说明这个频道内容杂，没有单一主打
PRIMARY_MIN_RATIO = 0.25
#: 少于这么多帖子不给结论
MIN_FEEDS = 10


def channel_affinity(store: Store, guild_id: str) -> ChannelAffinity:
    """算一个频道的内容画像。"""
    feeds = store.list_feeds(guild_id=guild_id)
    ch = store.get_channel(guild_id)
    aff = ChannelAffinity(guild_id=guild_id, name=(ch.name if ch else ""),
                          feeds=len(feeds))
    if not feeds:
        return aff

    linked = {l.feed_id for l in store.list_links(guild_id=guild_id)}
    aff.with_link = sum(1 for f in feeds if f.feed_id in linked)
    aff.link_rate = aff.with_link / aff.feeds

    dist = collections.Counter(classify_content(f.title) for f in feeds)
    aff.dist = dict(dist)

    if feeds:
        top, cnt = dist.most_common(1)[0]
        ratio = cnt / len(feeds)
        if ratio >= PRIMARY_MIN_RATIO and len(feeds) >= MIN_FEEDS:
            aff.primary = top
            aff.primary_ratio = ratio
        else:
            aff.primary = "内容杂（无主打）"
            aff.primary_ratio = ratio
    return aff


@dataclass(slots=True)
class Match:
    """一条"频道 ↔ 资源类别"的匹配建议。"""

    guild_id: str
    channel_name: str
    category: str
    category_posts: int      # 该频道在这个类别上的帖数
    category_ratio: float    # 占比
    link_rate: float         # 该频道质量
    score: float             # = category_ratio × link_rate

    def as_dict(self) -> dict[str, Any]:
        return {
            "guild_id": self.guild_id, "channel": self.channel_name,
            "category": self.category, "category_posts": self.category_posts,
            "category_ratio": round(self.category_ratio, 3),
            "link_rate": round(self.link_rate, 3),
            "score": round(self.score, 3),
        }


def build_match_table(store: Store, guild_ids: list[str]) -> dict[str, Any]:
    """频道 ↔ 资源 匹配表。

    **主轴是「频道定位」而不是「资源类别」** —— 实测资源类别判不出来（76% 落到"其他"），
    但频道名写得明明白白。所以这张表回答的是：

        这个频道是干什么的？质量如何？适合发什么？

    每个频道给出：定位、含线索率、以及在它自己帖子里的类别分布（作为次要参考）。
    """
    catalog = _group_by_channel(store, guild_ids)
    by_position: dict[str, list[dict[str, Any]]] = {}
    for c in catalog:
        by_position.setdefault(c["position"], []).append(c)
    return {
        "channels": len(guild_ids),
        "by_position": by_position,
        "catalog": catalog,
    }


def _group_by_channel(store: Store, guild_ids: list[str]) -> list[dict[str, Any]]:
    out = []
    for gid in guild_ids:
        aff = channel_affinity(store, gid)
        if aff.feeds <= 0:
            continue
        best = sorted(aff.dist.items(), key=lambda kv: -kv[1])[:3]
        out.append({
            "guild_id": gid, "name": aff.name, "feeds": aff.feeds,
            "link_rate": round(aff.link_rate, 3),
            # 主轴：频道名判出的定位
            "position": classify_channel(aff.name),
            # 次要参考：帖子标题里的类别分布（多数会是"其他"，仅供佐证）
            "top_categories": [{"category": c, "posts": n,
                                "ratio": round(n / aff.feeds, 3)} for c, n in best],
        })
    out.sort(key=lambda x: -x["link_rate"])
    return out


def suggest_targets(store: Store, resource_title: str, guild_ids: list[str], *,
                    top: int = 5) -> dict[str, Any]:
    """给定一条资源，推荐合适的频道。

    ⚠️ 资源类别**大概率判不出来**（标题只有剧名）。所以策略是：

        能判出类别 → 优先推同定位的频道
        判不出     → 推「网盘综合」定位的频道（它们是泛资源号，什么都发）

    两种情况都**按频道质量（含线索率）排序** —— 发到高质量号里才有人看。
    """
    cat = classify_content(resource_title)
    catalog = _group_by_channel(store, guild_ids)

    exact = [c for c in catalog if c["position"] == cat]
    generic = [c for c in catalog if c["position"] == "网盘综合"]
    picks = exact or generic
    return {
        "resource": (resource_title or "")[:60],
        "classified_as": cat,
        "matched_by": "类别精确匹配" if exact else "兜底：网盘综合号",
        "candidates": picks[:top],
    }
