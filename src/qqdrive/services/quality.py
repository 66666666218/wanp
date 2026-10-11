"""频道质量评分。

**为什么需要**：规模验证暴露了巨大噪声 —— 同一个"夸克网盘资源馆"含线索率 77%，
而 68 个泛关键词搜来的频道平均只有 18%。**搜到什么就采什么，等于把大半配额
浪费在非资源号上。**

判据（都是可解释的比率，不是拍脑袋的权重）：

    link_rate      含资源线索的帖子占比      ← 主判据：这个号是不是在发资源
    resolved_rate  线索里已变成可用分享链的比例 ← 质量判据：发的东西还活着吗
    sample_ratio   样本充足度（20 条封顶）    ← 置信度：小样本不可信

⚠️ **`resolved_rate` 的分母是「已尝试解析的线索」，不是全部线索。**
    `pending`（还没轮到解析）与 `env_error`（环境故障）**都不算失败** ——
    否则"还没试过"会被读成"试过且失败"，把好频道误判成低质。
    （同型错误在 redian 那边叫"把失败伪装成没有数据"，2026-10-11 本模块踩过一次。）

评级只做**粗分档**（A/B/C/D），因为下游要拿它做"采不采"的开关，
不需要更细的刻度 —— 更细反而会被小样本噪声带偏。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import Enum

from qqdrive.store.repository import Store

#: 样本少于此数不给评级（避免"1 条帖子里正好有链接"就评 A）
MIN_SAMPLE = 5
#: 样本充足度的封顶值
FULL_SAMPLE = 20
#: 至少要尝试解析过这么多条，才有资格用解析成功率去降档
MIN_ATTEMPTED = 5


class Grade(str, Enum):
    """频道质量分档。"""

    A = "A"          # 强资源号：可以直接作为主要采集目标
    B = "B"          # 有资源，但密度一般
    C = "C"          # 偶有资源，噪声大
    D = "D"          # 基本不发资源，建议停采
    UNKNOWN = "?"    # 样本不足，不下结论

    @property
    def label(self) -> str:
        return {
            "A": "强资源号", "B": "资源号", "C": "低密度",
            "D": "非资源号", "?": "样本不足",
        }[self.value]


@dataclass(slots=True)
class ChannelQuality:
    """一个频道的质量画像。"""

    guild_id: str
    name: str = ""
    feeds: int = 0
    feeds_with_link: int = 0
    links: int = 0
    links_attempted: int = 0      # 已尝试过解析的线索数（分母）
    links_resolved: int = 0
    link_rate: float = 0.0        # 含线索帖占比
    resolved_rate: float = 0.0    # 已解析 / 已尝试（**不含 pending**）
    sample_ratio: float = 0.0     # 样本充足度
    grade: Grade = Grade.UNKNOWN
    reason: str = ""

    @property
    def is_resource_channel(self) -> bool:
        """值不值得继续采。"""
        return self.grade in (Grade.A, Grade.B)

    def as_dict(self) -> dict:
        return {
            "guild_id": self.guild_id, "name": self.name,
            "feeds": self.feeds, "feeds_with_link": self.feeds_with_link,
            "link_rate": round(self.link_rate, 4),
            "links": self.links, "links_attempted": self.links_attempted,
            "links_resolved": self.links_resolved,
            "resolved_rate": round(self.resolved_rate, 4),
            "sample_ratio": round(self.sample_ratio, 4),
            "grade": self.grade.value, "grade_label": self.grade.label,
            "is_resource_channel": self.is_resource_channel,
            "reason": self.reason,
        }


def rate_channel(guild_id: str, name: str, feeds: int, feeds_with_link: int,
                 links: int, links_attempted: int,
                 links_resolved: int) -> ChannelQuality:
    """纯函数：从计数算出评级。便于单测。"""
    q = ChannelQuality(guild_id=guild_id, name=name, feeds=feeds,
                       feeds_with_link=feeds_with_link, links=links,
                       links_attempted=links_attempted,
                       links_resolved=links_resolved)

    if feeds <= 0:
        q.reason = "没有采到帖子"
        return q

    q.link_rate = feeds_with_link / feeds
    # 分母是**已尝试**数 —— pending 不算失败
    q.resolved_rate = (links_resolved / links_attempted) if links_attempted else 0.0
    q.sample_ratio = min(1.0, feeds / FULL_SAMPLE)

    if feeds < MIN_SAMPLE:
        q.grade = Grade.UNKNOWN
        q.reason = f"样本仅 {feeds} 条（少于 {MIN_SAMPLE}），不足以评级"
        return q

    # 主判据：含线索率
    if q.link_rate >= 0.5:
        q.grade = Grade.A
    elif q.link_rate >= 0.2:
        q.grade = Grade.B
    elif q.link_rate >= 0.05:
        q.grade = Grade.C
    else:
        q.grade = Grade.D

    # 降档规则：发了链接但**已尝试的**基本都解析不出来 → 链接是死的或格式异常。
    # ⚠️ 必须要求足够的**已尝试**样本，否则"还没轮到解析"会被误判成"解析失败"。
    if (q.grade in (Grade.A, Grade.B) and q.links_attempted >= MIN_ATTEMPTED
            and q.resolved_rate < 0.3):
        q.grade = Grade.C
        q.reason = (f"含线索率高但已尝试的 {q.links_attempted} 条里仅 "
                    f"{q.links_resolved} 条解析成功，疑似死链或异常格式")

    if not q.reason:
        if q.links_attempted:
            q.reason = (f"含线索率 {q.link_rate:.0%}，"
                        f"已尝试解析 {q.links_attempted} 条、成功 {q.links_resolved} 条")
        else:
            q.reason = f"含线索率 {q.link_rate:.0%}（尚未尝试解析）"
    return q


def rank_channels(store: Store, *, min_feeds: int = 0) -> list[ChannelQuality]:
    """给本地全部频道评级，按质量排序。"""
    rows = store._conn.execute(  # noqa: SLF001 —— 聚合查询留在这里比塞进 repository 更清晰
        """
        SELECT c.guild_id AS gid, c.name AS name,
               (SELECT COUNT(*) FROM feed f WHERE f.guild_id = c.guild_id) AS feeds,
               (SELECT COUNT(DISTINCT r.feed_id) FROM resource_link r
                 WHERE r.guild_id = c.guild_id) AS feeds_with_link,
               (SELECT COUNT(*) FROM resource_link r WHERE r.guild_id = c.guild_id) AS links,
               (SELECT COUNT(*) FROM resource_link r WHERE r.guild_id = c.guild_id
                 AND r.resolve_status IN ('ok','expired','failed','candidate')) AS attempted,
               (SELECT COUNT(*) FROM resource_link r
                 WHERE r.guild_id = c.guild_id AND r.resolve_status = 'ok') AS resolved
        FROM channel c
        """
    ).fetchall()

    out = [rate_channel(r["gid"], r["name"] or "", r["feeds"] or 0,
                        r["feeds_with_link"] or 0, r["links"] or 0,
                        r["attempted"] or 0, r["resolved"] or 0)
           for r in rows]
    out = [q for q in out if q.feeds >= min_feeds]
    # 有价值的排前面；同档按含线索率、再看帖子量
    order = {Grade.A: 0, Grade.B: 1, Grade.UNKNOWN: 2, Grade.C: 3, Grade.D: 4}
    out.sort(key=lambda q: (order[q.grade], -q.link_rate, -q.feeds))
    return out


def summarize(qualities: list[ChannelQuality]) -> dict[str, object]:
    """整体概览：各档有多少个频道、多少帖子。"""
    import collections
    by_grade: collections.Counter[str] = collections.Counter(q.grade.value for q in qualities)
    feeds_by_grade: collections.Counter[str] = collections.Counter()
    for q in qualities:
        feeds_by_grade[q.grade.value] += q.feeds
    return {
        "channels": len(qualities),
        "by_grade": dict(by_grade),
        "feeds_by_grade": dict(feeds_by_grade),
        "resource_channels": sum(1 for q in qualities if q.is_resource_channel),
    }


__all__ = ["Grade", "ChannelQuality", "rate_channel", "rank_channels", "summarize",
           "MIN_SAMPLE", "FULL_SAMPLE"]
