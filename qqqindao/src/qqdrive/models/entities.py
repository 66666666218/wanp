"""领域实体。

只描述「是什么」，不含持久化细节（持久化在 `store/`）与业务编排（在 `services/`）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any

# --- 解析状态（贯穿采集 → 解析 → 分析）---

LINK_KIND_HYPERLINK = "hyperlink"    # 正文里的超链接（urlContent.url）
LINK_KIND_KOUling = "kouling"        # 口令（ASCII 或中文）
LINK_KIND_PLAIN_URL = "plain_url"    # 正文里的明文网盘 URL
#: 评论区的口令。**实测第四种承载方式**（2026-10-11）：
#: 不少频道正文只写"自取⬇️"，资源口令藏在评论里，且评论 content 是 **base64 编码**。
#: 典型形态：`我用夸克网盘给你分享了「D 斗」，…  /~07f63apjcb~:/`
LINK_KIND_COMMENT = "comment_kouling"

RESOLVE_PENDING = "pending"          # 待解析
RESOLVE_OK = "ok"                    # 解析成功，拿到 pwd_id
RESOLVE_EXPIRED = "expired"          # 服务端受理但无分享码（口令过期）
RESOLVE_CANDIDATE = "candidate"      # 看着像口令但未解析（还有救）
RESOLVE_NOT_A_KOUling = "not_a_kouling"
RESOLVE_NOT_PAN = "not_pan"          # 明文链接，但**不是网盘分享链**（终态）
RESOLVE_FAILED = "failed"            # 确定失败（服务端拒绝）
RESOLVE_ENV_ERROR = "env_error"      # 环境故障（不可据此判死）


@dataclass(slots=True)
class Channel:
    """腾讯频道。"""

    guild_id: str
    name: str = ""
    profile: str = ""
    member_count: int = 0
    guild_number: str = ""
    share_url: str = ""
    joined: bool = False
    enabled: bool = True
    #: 上次加入失败的原因（空 = 没试过或成功过）。
    #: 留痕是为了**别把每天的入群额度烧在同一批满员频道上** ——
    #: 实测「夸克网盘影视4k专区」是"频道成员人数已达上限"，再试一万次也一样。
    join_error: str = ""
    last_collected_at: int | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))


@dataclass(slots=True)
class Board:
    """频道下的版块。"""

    guild_id: str
    channel_id: str
    name: str = ""


@dataclass(slots=True)
class Feed:
    """帖子。"""

    feed_id: str
    guild_id: str
    author: str = ""
    author_id: str = ""
    title: str = ""
    content: str = ""              # 纯文本正文（由 richtext 还原）
    feed_type: int = 0             # 1 短贴 / 2 长贴
    channel_id: str = ""
    channel_name: str = ""
    images: int = 0
    comment_count: int = 0
    prefer_count: int = 0
    create_time: int = 0           # Unix 秒
    create_time_str: str = ""
    share_url: str = ""
    detail_fetched: bool = False   # 是否已取过详情（两级采集的标记）
    collected_at: int = field(default_factory=lambda: int(time.time()))
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ResourceLink:
    """从帖子里抽取出的**一条**资源线索（可能是链接，也可能是口令）。"""

    feed_id: str
    guild_id: str
    kind: str                       # hyperlink / kouling / plain_url
    pan_type: str = "unknown"
    display_text: str = ""
    raw: str = ""                   # 原始片段（URL / 口令串）
    # --- 解析结果 ---
    resolve_status: str = RESOLVE_PENDING
    pwd_id: str = ""                # 夸克分享 id
    share_url: str = ""             # 最终可用的分享链接
    resolve_reason: str = ""
    resolved_at: int | None = None

    @property
    def dedup_key(self) -> str:
        """唯一键：同帖同串只留一条。"""
        return f"{self.feed_id}|{self.kind}|{self.raw}"


@dataclass(slots=True)
class CollectRun:
    """一次采集运行的记录（用于量化配额与限流）。"""

    guild_id: str
    id: int = 0
    started_at: int = field(default_factory=lambda: int(time.time()))
    finished_at: int | None = None
    list_requests: int = 0
    detail_requests: int = 0
    comment_requests: int = 0
    feeds_new: int = 0
    feeds_updated: int = 0
    rate_limited: int = 0           # 命中 retCode 153 的次数
    errors: list[str] = field(default_factory=list)

    @property
    def duration_s(self) -> float:
        return (self.finished_at or int(time.time())) - self.started_at

    def summary(self) -> dict[str, Any]:
        return {
            "guild_id": self.guild_id,
            "duration_s": self.duration_s,
            "list_requests": self.list_requests,
            "detail_requests": self.detail_requests,
            "comment_requests": self.comment_requests,
            "feeds_new": self.feeds_new,
            "feeds_updated": self.feeds_updated,
            "rate_limited": self.rate_limited,
            "errors": self.errors[:5],
        }


def to_dict(obj: Any) -> dict[str, Any]:
    """dataclass → dict（供 JSON 输出）。"""
    return asdict(obj)
