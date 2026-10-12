"""资源线索解析编排。

把 `ResourceLink` 变成**可用的分享链接**：

    超链接 / 明文 URL  → 分类是不是网盘链 → 是则直接置 `ok`
    口令（ASCII/中文） → 走本机签名服务 → utoken/v2/parse → pwd_id → 拼分享链

三态纪律（照抄 redian）：

    * `env_error`（签名服务没起/网络失败）→ **不得判死**，保持 pending 下轮再试；
    * `expired`（服务端受理但无分享码）→ 口令过期，终态但**可标注**；
    * `failed`（服务端明确拒绝）→ 终态。

⚠️ 把"环境故障"写成"没有口令"，会让一次抖动把整批线索**永久判死**。

## 直链必须先分类，别一律算"成功"（2026-10-12 实测）

明文链接**不都是网盘**。实测 422 条"解析成功"的直链里只有 **161 条**真是夸克分享链，
其余是 `m.q.qq.com`(63)、`pd.qq.com`(54，频道自己的分享短链)、`pan.baidu.com`(42)、
`y.music.163.com`(9)、`image.guangzi.qq.com`(8) 这类，还有 120 条**根本不是 URL**。

一律标 `ok` 的后果：台账面上的"可用资源"虚高 2.6 倍，而真正的池子（按网盘域名筛）
被噪声挤得看不见。所以现在**先过 `PAN_URL_PATTERNS` 分类**，不是网盘链的标
`not_pan`（终态），不再冒充成功。

## 没有签名服务时就别拿口令去撞

`resolve_pending` 在 `signer is None` 时**只处理直链** —— 口令那条路必然全 `env_error`，
把每轮的配额（`limit`）耗在注定失败的尝试上，等于直链一直轮不到。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from qqdrive.analyzer.kouling import (
    QuarkSignClient,
    find_candidates,
    parse_candidate,
)
from qqdrive.analyzer.pan import PAN_URL_PATTERNS
from qqdrive.models.entities import (
    LINK_KIND_COMMENT,
    LINK_KIND_HYPERLINK,
    LINK_KIND_KOUling,
    LINK_KIND_PLAIN_URL,
    RESOLVE_CANDIDATE,
    RESOLVE_ENV_ERROR,
    RESOLVE_EXPIRED,
    RESOLVE_FAILED,
    RESOLVE_NOT_PAN,
    RESOLVE_OK,
    ResourceLink,
)
from qqdrive.store.repository import Store


def classify_pan(url: str) -> str:
    """明文链接 → 网盘类型（不是网盘分享链返回空串）。"""
    text = url or ""
    for pan_type, pattern in PAN_URL_PATTERNS:
        if pattern.search(text):
            return pan_type
    return ""

#: 分享链接模板（按网盘类型）
SHARE_URL_TEMPLATES = {
    "quark": "https://pan.quark.cn/s/{pwd_id}",
}

#: 能直接当分享链用的 kind（本身就是 URL）
_DIRECT_KINDS = {LINK_KIND_HYPERLINK, LINK_KIND_PLAIN_URL}
#: 需要走口令解析的 kind —— **必须包含评论口令**，
#: 否则从评论里抽出来的那批会永远卡在 pending（实测漏过 55 条）。
_KOUling_KINDS = {LINK_KIND_KOUling, LINK_KIND_COMMENT}

#: 没有签名服务时，一轮最多处理多少条直链。
#: 纯本地操作，给得宽；留个上限只是防"某个 bug 让它转不动"。
DIRECT_BATCH_CAP = 5000


@dataclass(slots=True)
class ResolveStats:
    """一轮解析的统计（对外可见，便于判断链路健康度）。"""

    processed: int = 0
    ok: int = 0
    expired: int = 0
    failed: int = 0
    env_error: int = 0
    skipped: int = 0
    #: 明文链接但**不是网盘分享链**（终态，不算失败也不算成功）
    not_pan: int = 0
    #: 因没有签名服务而**本轮跳过**的口令条数（留在 pending，服务起来再来）
    skipped_kouling: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "processed": self.processed, "ok": self.ok, "expired": self.expired,
            "failed": self.failed, "env_error": self.env_error, "skipped": self.skipped,
            "not_pan": self.not_pan, "skipped_kouling": self.skipped_kouling,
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

        # ⚠️ **没有签名服务时就别拿口令去撞**：那条路必然全 `env_error`，
        #    把每轮的 `limit` 耗在注定失败的尝试上，等于直链一直轮不到。
        #    口令留在 pending，等服务起来自然会再被捡走。
        kinds = set(_DIRECT_KINDS)
        if self._signer is not None:
            kinds |= _KOUling_KINDS

        all_links = self._store.list_links(guild_id=guild_id)
        if self._signer is None:
            stats.skipped_kouling = sum(
                1 for l in all_links
                if l.kind in _KOUling_KINDS and l.resolve_status in wanted)
        links = [l for l in all_links
                 if l.kind in kinds and l.resolve_status in wanted]

        # ⚠️ `limit` 只该限制**要走网络**的活儿。
        #   直链解析是纯本地操作（分类 + 拼串），花的是 CPU 不是配额 ——
        #   拿 300 的配额去卡它，3000 条待处理直链要排十轮才轮到完，
        #   而"新鲜血液"正是靠它。所以没有签名服务时**不设上限**（留个保险丝）。
        if self._signer is not None:
            links = links[:limit]
        else:
            links = links[:DIRECT_BATCH_CAP]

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
            elif updated.resolve_status == RESOLVE_NOT_PAN:
                stats.not_pan += 1
            else:
                stats.failed += 1
        return stats

    async def _resolve_one(self, link: ResourceLink) -> ResourceLink | None:
        # 1) 明文链接 —— **必须先分类**：不都是网盘（见模块 docstring）
        if link.kind in _DIRECT_KINDS:
            pan = classify_pan(link.raw)
            link.resolved_at = int(time.time())
            if not pan:
                link.resolve_status = RESOLVE_NOT_PAN
                link.resolve_reason = "不是网盘分享链（频道分享/音乐/图片/短链等）"
                return link
            link.resolve_status = RESOLVE_OK
            link.share_url = link.raw
            link.pan_type = pan
            link.pwd_id = _extract_pwd_id(link.raw)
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
