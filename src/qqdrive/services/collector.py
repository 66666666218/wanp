"""采集编排。

职责：**把频道的内容搬进本地库**。只管"取回来 + 落库"，不做分析、不做解析。

两级采集策略（实测校正后的版本）：

    纯协议（MCP）：**列表接口就带完整正文与链接** → 一次调用搞定，无需详情
    CLI 降级：    列表是截断摘要 → 必须对每条补一次详情

分页令牌的字段名两个通道不同（`feedAttachInfo` vs `feed_attach_info`），
且**翻页时必须保持 `get_type` 一致**（游标与排序模式绑定）。令牌**原样透传，不跨命令复用**。
"""

from __future__ import annotations

import time
from typing import Any

from qqdrive.channels.base import BaseChannelClient
from qqdrive.core.errors import QQDriveError, RateLimitError
from qqdrive.models.entities import Board, Channel, CollectRun, Feed
from qqdrive.services.normalize import (
    extract_links,
    extract_links_from_comments,
    normalize_comments,
    normalize_boards,
    normalize_channel_search,
    normalize_feed_detail,
    normalize_feeds,
)
from qqdrive.store.repository import Store

#: 分页令牌在两个通道里的键名（顺序即优先级）
_ATTACH_KEYS = ("feedAttachInfo", "feed_attach_info")
_FINISH_KEYS = ("isFinish", "has_more")


class Collector:
    """帖子采集器。"""

    def __init__(self, store: Store, client: BaseChannelClient) -> None:
        self._store = store
        self._client = client

    # --- 频道与版块 ---

    async def discover_channels(self, keyword: str) -> list[Channel]:
        """按关键词搜索频道并登记到本地库。"""
        data = await self._client.call("search-guild-content",
                                       {"keyword": keyword, "scope": "channel"})
        out = normalize_channel_search(data)
        for ch in out:
            self._store.upsert_channel(ch)
        return out

    async def refresh_boards(self, guild_id: str) -> list[Board]:
        """拉取并保存版块列表。"""
        data = await self._client.call("get-guild-channel-list", {"guild_id": guild_id})
        boards = normalize_boards(data, guild_id)
        self._store.upsert_boards(boards)
        return boards

    # --- 帖子 ---

    async def collect_guild(self, guild_id: str, *, pages: int = 3, get_type: int = 2,
                            page_size: int = 20, with_comments: bool = False,
                            max_comment_fetches: int = 30) -> CollectRun:
        """采集一个频道的帖子。

        Args:
            guild_id: 频道 ID。
            pages: 最多翻多少页。
            get_type: 1=热门 2=最新。
            page_size: 每页数量。
            with_comments: 是否对**正文没有线索**的帖子补取评论。
                实测不少频道把口令藏在评论里（正文只写"自取⬇️"），
                不取评论会把这批资源整批漏掉。
            max_comment_fetches: 单次运行最多补多少条评论（控制配额消耗）。

        Returns:
            CollectRun: 本次运行的量化记录（含限流次数）。
        """
        run = self._store.start_run(guild_id)
        attach: str | None = None
        all_feeds: list[Feed] = []

        for page in range(1, pages + 1):
            args: dict[str, Any] = {"guild_id": guild_id, "get_type": get_type,
                                    "count": page_size}
            if attach:
                args["feed_attach_info"] = attach
            try:
                data = await self._client.call("get-guild-feeds", args)
            except RateLimitError as exc:
                run.rate_limited += 1
                run.errors.append(f"page{page} 限流: {exc}")
                break
            except QQDriveError as exc:
                run.errors.append(f"page{page} 失败: {type(exc).__name__}: {exc}")
                break

            run.list_requests += 1
            feeds = normalize_feeds(data)
            if not feeds:
                break

            written = await self._persist(feeds, run)
            all_feeds.extend(feeds)

            # 纯协议路径列表已含详情；CLI 路径需要补详情
            if any(not f.detail_fetched for f in feeds):
                await self._fill_details(guild_id, feeds, run)

            attach = _pick(data, _ATTACH_KEYS)
            finished = _pick(data, _FINISH_KEYS)
            if not attach or finished in (False, 0, "0"):
                break
            if page < pages:
                await self._pause()
            del written

        if with_comments:
            await self._fill_comments(guild_id, all_feeds, run,
                                      limit=max_comment_fetches)

        self._store.mark_collected(guild_id)
        self._store.finish_run(run)
        return run

    async def backfill_comments(self, guild_id: str, *, limit: int = 200,
                                run: CollectRun | None = None) -> CollectRun:
        """对**已入库、正文没有线索**的帖子补取评论。

        与 `collect_guild(with_comments=True)` 的区别：这个不重新采集帖子，
        只对着已有的库补评论 —— 省配额，也便于按频道分批推进。

        为什么单独成一个阶段：平台限流是**约 25 次/分钟的窗口配额**，
        补评论会成倍消耗请求数，必须能独立控制节奏与批量。
        """
        run = run or self._store.start_run(guild_id)
        feeds = self._store.list_feeds(guild_id=guild_id)
        linked = {l.feed_id for l in self._store.list_links(guild_id=guild_id)}
        targets = [f for f in feeds if f.feed_id not in linked][:limit]

        for f in targets:
            try:
                data = await self._client.call(
                    "get-feed-comments", {"feed_id": f.feed_id, "guild_id": guild_id})
            except RateLimitError as exc:
                run.rate_limited += 1
                run.errors.append(f"comments {f.feed_id} 限流: {exc}")
                break
            except QQDriveError as exc:
                run.errors.append(f"comments {f.feed_id} 失败: {exc}")
                continue
            run.comment_requests += 1
            links = extract_links_from_comments(normalize_comments(data), f)
            if links:
                self._store.upsert_links(links)
            await self._pause()

        self._store.finish_run(run)
        return run

    async def _fill_comments(self, guild_id: str, feeds: list[Feed],
                             run: CollectRun, *, limit: int) -> None:
        """对**正文没有线索**的帖子补取评论（`自取⬇️` 那类频道的资源在这里）。"""
        linked = {l.feed_id for l in self._store.list_links(guild_id=guild_id)}
        targets = [f for f in feeds if f.feed_id not in linked][:limit]
        if not targets:
            return

        for f in targets:
            try:
                data = await self._client.call(
                    "get-feed-comments", {"feed_id": f.feed_id, "guild_id": guild_id})
            except RateLimitError as exc:
                run.rate_limited += 1
                run.errors.append(f"comments {f.feed_id} 限流: {exc}")
                break
            except QQDriveError as exc:
                run.errors.append(f"comments {f.feed_id} 失败: {exc}")
                continue
            run.comment_requests += 1
            links = extract_links_from_comments(normalize_comments(data), f)
            if links:
                self._store.upsert_links(links)
            await self._pause()

    async def _persist(self, feeds: list[Feed], run: CollectRun) -> int:
        new, updated = self._store.upsert_feeds(feeds)
        run.feeds_new += new
        run.feeds_updated += updated
        links = []
        for f in feeds:
            links.extend(extract_links(f))
        if links:
            self._store.upsert_links(links)
        return new + updated

    async def _fill_details(self, guild_id: str, feeds: list[Feed],
                            run: CollectRun) -> None:
        """CLI 降级路径：逐条补详情（纯协议路径不会走到这里）。"""
        for f in feeds:
            if f.detail_fetched:
                continue
            try:
                detail = await self._client.call(
                    "get-feed-detail", {"feed_id": f.feed_id, "guild_id": guild_id})
            except RateLimitError as exc:
                run.rate_limited += 1
                run.errors.append(f"detail {f.feed_id} 限流: {exc}")
                break
            except QQDriveError as exc:
                run.errors.append(f"detail {f.feed_id} 失败: {exc}")
                continue
            run.detail_requests += 1
            full = normalize_feed_detail(detail)
            if full:
                self._persist([full], run)
            await self._pause()

    @staticmethod
    async def _pause() -> None:
        """页间轻量间隔（真正的限速在通道层的令牌桶）。"""
        import asyncio
        await asyncio.sleep(0.5)


def _pick(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in data:
            return data[k]
    return None


def now_ts() -> int:
    return int(time.time())
