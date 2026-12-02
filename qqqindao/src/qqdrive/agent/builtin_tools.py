"""内置工具集。

全部**只读**：采集/解析对平台而言也只是读。写操作一律不注册。
"""

from __future__ import annotations

from typing import Any

from qqdrive.agent.context import AgentContext
from qqdrive.agent.tools import ToolRegistry
from qqdrive.models.entities import RESOLVE_OK
from qqdrive.services.analyzer import analyze_guild
from qqdrive.services.reporter import render_markdown


def build_registry() -> ToolRegistry:
    """构造内置工具注册表。"""
    reg = ToolRegistry()

    # --- 频道发现 ---

    @reg.tool("search_channels", "按关键词搜索腾讯频道并登记到本地库",
              {"keyword": {"type": "string", "required": True, "desc": "搜索关键词"}},
              cost=2)
    async def search_channels(ctx: AgentContext, keyword: str) -> list[dict[str, Any]]:
        chans = await ctx.collector.discover_channels(keyword)
        return [{"guild_id": c.guild_id, "name": c.name, "profile": c.profile,
                 "member_count": c.member_count, "joined": c.joined} for c in chans]

    @reg.tool("list_channels", "列出本地已登记的频道")
    async def list_channels(ctx: AgentContext) -> list[dict[str, Any]]:
        return [{"guild_id": c.guild_id, "name": c.name, "member_count": c.member_count,
                 "feeds": len(ctx.store.list_feeds(guild_id=c.guild_id)),
                 "last_collected_at": c.last_collected_at}
                for c in ctx.store.list_channels()]

    @reg.tool("list_boards", "列出频道的版块（子频道）",
              {"guild_id": {"type": "string", "required": True, "desc": "频道 ID"}})
    async def list_boards(ctx: AgentContext, guild_id: str) -> list[dict[str, Any]]:
        boards = await ctx.collector.refresh_boards(guild_id)
        return [{"channel_id": b.channel_id, "name": b.name} for b in boards]

    # --- 采集 ---

    @reg.tool("collect_feeds", "采集频道的帖子（含正文与资源链接）并落库",
              {"guild_id": {"type": "string", "required": True, "desc": "频道 ID"},
               "pages": {"type": "integer", "desc": "翻页数，默认 3"},
               "get_type": {"type": "integer", "desc": "1=热门 2=最新，默认 2"}},
              cost=5)
    async def collect_feeds(ctx: AgentContext, guild_id: str, pages: int = 3,
                            get_type: int = 2) -> dict[str, Any]:
        run = await ctx.collector.collect_guild(guild_id, pages=int(pages),
                                                get_type=int(get_type))
        return run.summary()

    @reg.tool("backfill_comments",
              "对正文没有资源线索的帖子补取评论（不少频道的口令藏在评论里）",
              {"guild_id": {"type": "string", "required": True, "desc": "频道 ID"},
               "limit": {"type": "integer", "desc": "最多补多少条，默认 100"}},
              cost=10)
    async def backfill_comments(ctx: AgentContext, guild_id: str,
                                limit: int = 100) -> dict[str, Any]:
        run = await ctx.collector.backfill_comments(guild_id, limit=int(limit))
        return run.summary()

    # --- 解析 ---

    @reg.tool("resolve_links", "把待解析的资源线索（口令等）解析成可用的分享链接",
              {"guild_id": {"type": "string", "desc": "限定频道，留空则全部"},
               "limit": {"type": "integer", "desc": "本批最多处理多少条，默认 100"}},
              cost=5)
    async def resolve_links(ctx: AgentContext, guild_id: str = "",
                            limit: int = 100) -> dict[str, Any]:
        stats = await ctx.resolver.resolve_pending(
            guild_id=guild_id or None, limit=int(limit))
        return stats.as_dict()

    # --- 查询 ---

    @reg.tool("query_links", "查询资源线索（可按解析状态过滤）",
              {"guild_id": {"type": "string", "desc": "频道 ID，可留空"},
               "status": {"type": "string", "desc": "ok/expired/candidate/pending"},
               "limit": {"type": "integer", "desc": "默认 50"}})
    async def query_links(ctx: AgentContext, guild_id: str = "", status: str = "",
                          limit: int = 50) -> list[dict[str, Any]]:
        links = ctx.store.list_links(status=status or None,
                                     guild_id=guild_id or None, limit=int(limit))
        return [{"feed_id": l.feed_id, "kind": l.kind, "pan_type": l.pan_type,
                 "status": l.resolve_status, "share_url": l.share_url,
                 "raw": l.raw[:60]} for l in links]

    @reg.tool("query_feeds", "查询帖子",
              {"guild_id": {"type": "string", "desc": "频道 ID，可留空"},
               "limit": {"type": "integer", "desc": "默认 20"}})
    async def query_feeds(ctx: AgentContext, guild_id: str = "",
                          limit: int = 20) -> list[dict[str, Any]]:
        feeds = ctx.store.list_feeds(guild_id=guild_id or None, limit=int(limit))
        return [{"feed_id": f.feed_id, "author": f.author, "title": f.title[:60],
                 "feed_type": f.feed_type, "images": f.images} for f in feeds]

    # --- 分析 ---

    @reg.tool("analyze_channel", "对已采集的数据做频道画像（发帖套路分析）",
              {"guild_id": {"type": "string", "required": True, "desc": "频道 ID"}})
    async def analyze_channel(ctx: AgentContext, guild_id: str) -> dict[str, Any]:
        return analyze_guild(ctx.store, guild_id).as_dict()

    @reg.tool("analyze_formats",
              "分析频道的发帖形式：大家都在用什么模板（按多少不同作者在用排序）",
              {"guild_id": {"type": "string", "required": True, "desc": "频道 ID"}})
    async def analyze_formats_tool(ctx: AgentContext, guild_id: str) -> dict[str, Any]:
        from qqdrive.services.format_analysis import analyze_formats
        return analyze_formats(ctx.store, guild_id).as_dict()

    @reg.tool("build_report", "生成该频道的 Markdown 画像报告",
              {"guild_id": {"type": "string", "required": True, "desc": "频道 ID"}})
    async def build_report(ctx: AgentContext, guild_id: str) -> str:
        profile = analyze_guild(ctx.store, guild_id)
        resolved = [l for l in ctx.store.list_links(guild_id=guild_id, status=RESOLVE_OK)]
        return render_markdown(
            profile,
            raw_links=[{"pan_type": l.pan_type, "share_url": l.share_url,
                        "feed_id": l.feed_id} for l in resolved])

    # --- 频道质量 ---

    @reg.tool("rank_channels",
              "给本地频道按质量评级（A=强资源号 … D=非资源号），用于决定采谁")
    async def rank_channels_tool(ctx: AgentContext) -> dict[str, Any]:
        from qqdrive.services.quality import rank_channels, summarize
        qs = rank_channels(ctx.store)
        return {
            "summary": summarize(qs),
            "top": [q.as_dict() for q in qs[:15]],
        }

    # --- 运维 ---

    @reg.tool("rate_probe", "查看平台限流情况（用于判断配额）",
              {"hours": {"type": "integer", "desc": "统计窗口小时数，默认 24"}})
    async def rate_probe(ctx: AgentContext, hours: int = 24) -> dict[str, Any]:
        return ctx.store.rate_probe(hours=int(hours))

    return reg
