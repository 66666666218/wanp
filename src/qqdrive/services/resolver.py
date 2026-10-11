"""资源线索解析编排。

把 `ResourceLink` 变成**可用的分享链接**：

    超链接 / 明文 URL  → 本身就是分享链，直接置 `ok`
    口令（ASCII/中文） → 走本机签名服务 → utoken/v2/parse → pwd_id → 拼分享链

三态纪律（照抄 redian）：

    * `env_error`（签名服务没起/网络失败）→ **不得判死**，保持 pending 下轮再试；
    * `expired`（服务端受理但无分享码）→ 口令过期，终态但**可标注**；
    * `failed`（服务端明确拒绝）→ 终态。

⚠️ 把"环境故障"写成"没有口令"，会让一次抖动把整批线索**永久判死**。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from qqdrive.analyzer.kouling import (
    QuarkSignClient,
    find_candidates,
    parse_candidate,
)
from qqdrive.models.entities import (
    LINK_KIND_COMMENT,
    LINK_KIND_HYPERLINK,
    LINK_KIND_KOUling,
    LINK_KIND_PLAIN_URL,
    RESOLVE_CANDIDATE,
    RESOLVE_ENV_ERROR,
    RESOLVE_EXPIRED,
    RESOLVE_FAILED,
    RESOLVE_OK,
    ResourceLink,
)
from qqdrive.store.repository import Store

#: 分享链接模板（按网盘类型）
SHARE_URL_TEMPLATES = {
    "quark": "https://pan.quark.cn/s/{pwd_id}",
}

#: 能直接当分享链用的 kind（本身就是 URL）
_DIRECT_KINDS = {LINK_KIND_HYPERLINK, LINK_KIND_PLAIN_URL}
#: 需要走口令解析的 kind —— **必须包含评论口令**，
#: 否则从评论里抽出来的那批会永远卡在 pending（实测漏过 55 条）。
_KOUling_KINDS = {LINK_KIND_KOUling, LINK_KIND_COMMENT}


@dataclass(slots=True)
class ResolveStats:
    """一轮解析的统计（对外可见，便于判断链路健康度）。"""

    processed: int = 0
    ok: int = 0
    expired: int = 0
    failed: int = 0
    env_error: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "processed": self.processed, "ok": self.ok, "expired": self.expired,
            "failed": self.failed, "env_error": self.env_error, "skipped": self.skipped,
            "errors": self.errors[:5],
        }


class Resolver:
    """资源线索解析器。"""

    def __init__(self, store: Store, signer: QuarkSignClient | None = None) -> None:
        self._store = store
        self._signer = signer

    async def resolve_pending(self, *, guild_id: str | None = None,
                              limit: int = 100, retry_env_error: bool = True) -> ResolveStats:
        """解析待处理的线索。

        Args:
            retry_env_error: 是否**重试**之前因环境故障（签名服务没起）而中断的线索。
                这是必须的 —— `env_error` 的语义就是"稍后重试"，
                只捡 `pending` 会让它们在签名服务恢复后**永远留在原地**。
        """
        stats = ResolveStats()
        wanted = {"pending"} | ({"env_error"} if retry_env_error else set())
        links = [l for l in self._store.list_links(guild_id=guild_id)
                 if l.kind in _DIRECT_KINDS | _KOUling_KINDS
                 and l.resolve_status in wanted]
        links = links[:limit]

        for link in links:
            stats.processed += 1
            updated = await self._resolve_one(link)
            if updated is None:
                stats.skipped += 1
                continue
            self._store.upsert_links([updated])
            if updated.resolve_status == RESOLVE_OK:
                stats.ok += 1
            elif updated.resolve_status == RESOLVE_EXPIRED:
                stats.expired += 1
            elif updated.resolve_status == RESOLVE_ENV_ERROR:
                stats.env_error += 1
                stats.errors.append(updated.resolve_reason)
            else:
                stats.failed += 1
        return stats

    async def _resolve_one(self, link: ResourceLink) -> ResourceLink | None:
        # 1) 本身就是分享链
        if link.kind in _DIRECT_KINDS:
            link.resolve_status = RESOLVE_OK
            link.share_url = link.raw
            link.pwd_id = _extract_pwd_id(link.raw)
            link.resolved_at = int(time.time())
            return link

        # 2) 口令 → 签名服务（含评论里抽出的口令）
        if link.kind not in _KOUling_KINDS:
            return None
        if self._signer is None:
            link.resolve_status = RESOLVE_ENV_ERROR
            link.resolve_reason = "未配置签名服务，无法解析口令"
            return link

        cand = next((c for c in find_candidates(link.raw) if c.clipboard == link.raw), None)
        if cand is None:
            cands = find_candidates(link.raw)
            cand = cands[0] if cands else None
        if cand is None:
            link.resolve_status = RESOLVE_FAILED
            link.resolve_reason = "无法构造口令候选"
            link.resolved_at = int(time.time())
            return link

        result = await parse_candidate(cand, self._signer)
        link.resolved_at = int(time.time())
        link.resolve_reason = result.reason[:200]

        if result.ok:
            link.resolve_status = RESOLVE_OK
            link.pwd_id = result.pwd_id
            link.share_url = SHARE_URL_TEMPLATES["quark"].format(pwd_id=result.pwd_id)
        elif result.env_error:
            # ★ 不判死：保持 pending，下轮再试
            link.resolve_status = RESOLVE_ENV_ERROR
        elif result.expired:
            link.resolve_status = RESOLVE_EXPIRED
        elif "INVALID_UTOKEN" in result.reason:
            link.resolve_status = RESOLVE_CANDIDATE   # 看着像口令但服务端不认
        else:
            link.resolve_status = RESOLVE_FAILED
        return link


def _extract_pwd_id(url: str) -> str:
    """从分享链里抠 pwd_id（夸克形如 /s/<id>）。"""
    import re
    m = re.search(r"/s/([0-9a-zA-Z]+)", url or "")
    return m.group(1) if m else ""
