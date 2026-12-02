"""MCP 实参构造：把本项目统一的 snake_case 入参，转成网关真正要的形状。

**为什么需要这一层**（都是实测踩出来的）：

1. **工具名不一定等于命令名**
   `search-guild-feeds` → `get_search_guild_feed`；`get-notices` → `get_interact_notice`
2. **CLI 会自动补一堆默认参数，纯协议不补**
   如 `get_guild_feeds` 少了 `sortOption` 就**只回 `feedAttachInfo`，没有 feeds**
3. **参数名大小写不规则**
   `keyword` → **`keyWord`**（大写 W）；`guild_id` → `guildIds: [...]`（复数 + 数组）
4. **嵌套结构**：`channelSign` / `tab` / `filter` 等

> 本模块的全部形状都来自 CLI 的 debug 日志（`mcp request body`），非猜测。
"""

from __future__ import annotations

from typing import Any, Callable

#: 命令名 → MCP 工具名（不在此表中的按 kebab→snake 规则推导）
MCP_TOOL_OVERRIDES: dict[str, str] = {
    "search-guild-feeds": "get_search_guild_feed",
    "get-notices": "get_interact_notice",
}

#: 我的调用会提供的**频道信息字段过滤**（照抄 CLI 的值）
_GUILD_INFO_FILTER = {
    "filter": {
        "uint32CreateTime": 1, "uint32FaceSeq": 1, "uint32GuildName": 1,
        "uint32GuildNumber": 1, "uint32MemberNum": 1, "uint32Profile": 1,
    },
    "userFilter": {"uint32Role": 1},
}


def mcp_tool_name(action: str) -> str:
    """命令名 → MCP 工具名。"""
    return MCP_TOOL_OVERRIDES.get(action, action.replace("-", "_"))


# --- 逐个命令的实参构造 ---


def _my_join_guild_info(a: dict) -> dict:
    return {"bytesCookie": "", "filter": _GUILD_INFO_FILTER}


def _guild_info(a: dict) -> dict:
    return {
        "filter": {"info": {"uint32CreateTime": 1, "uint32FaceSeq": 1,
                            "uint32GuildName": 1, "uint32GuildNumber": 1,
                            "uint32MemberNum": 1, "uint32Profile": 1}},
        "reqGuildInfos": [{"guildId": str(a.get("guild_id") or "")}],
    }


def _guild_channel_list(a: dict) -> dict:
    # 注意是**复数数组**
    return {"guildIds": [str(a.get("guild_id") or "")]}


def _search_guild_content(a: dict) -> dict:
    return {
        "keyWord": str(a.get("keyword") or a.get("key_word") or ""),
        "tab": {"tabMask": "3"},
        "channelConditionFilter": {"rankType": "CHANNEL_RANK_TYPE_SMART"},
        "disableCorrectionQuery": False,
        "sessionInfo": "",
    }


def _guild_feeds(a: dict) -> dict:
    out: dict[str, Any] = {
        "guildId": str(a.get("guild_id") or ""),
        "getType": int(a.get("get_type") or 2),
        "count": int(a.get("count") or 20),
        "sortOption": int(a.get("sort_option") or 1),   # ★ 少了它会没有 feeds
    }
    if a.get("feed_attach_info"):
        out["feedAttachInfo"] = a["feed_attach_info"]
    return out


def _feed_detail(a: dict) -> dict:
    out = {"feedId": str(a.get("feed_id") or "")}
    if a.get("guild_id"):
        out["guildId"] = str(a["guild_id"])
    if a.get("channel_id"):
        out["channelId"] = str(a["channel_id"])
    return out


def _feed_comments(a: dict) -> dict:
    return {
        "feedId": str(a.get("feed_id") or ""),
        "channelSign": {"guild_id": str(a.get("guild_id") or ""),
                        "channel_id": str(a.get("channel_id") or "0")},
        "listNum": int(a.get("list_num") or 20),
        "rankingType": 0,
        "render_sticker": True,
        "replyListNum": 1,
    }


def _search_guild_feeds(a: dict) -> dict:
    return {
        "guildId": str(a.get("guild_id") or ""),
        "query": str(a.get("query") or a.get("keyword") or ""),
        "searchType": {"feedType": 0, "type": 2},
    }


def _join_guild(a: dict) -> dict:
    """加入频道。

    ⚠️ 字段是 **`uint64GuildId`** 不是 `guildId`（2026-10-12 实测踩过）。
    写成 `guildId` 会被服务端 schema 挡回来，报：

        requestBody validate failed:
        Error at "/uint64GuildId": property "uint64GuildId" is missing

    这个接口的参数命名**跟 `get-guild-info` 不一样** —— 后者在 `reqGuildInfos[]`
    里用的是裸 `guildId`。同一个网关里两种写法并存，别照着隔壁抄。
    """
    out: dict[str, Any] = {"uint64GuildId": str(a.get("guild_id") or "")}
    if a.get("join_guild_comment"):
        out["joinGuildComment"] = str(a["join_guild_comment"])
    if a.get("join_guild_answers"):
        out["joinGuildAnswers"] = a["join_guild_answers"]
    return out


def _notices(a: dict) -> dict:
    return {"guildId": str(a.get("guild_id") or "0"),
            "pageNum": int(a.get("page_num") or 20)}


def _publish_feed(a: dict) -> dict:
    """发表帖子。

    实测（2026-10-11，从 CLI 的 debug 日志抄出）：`publish_feed` 的实参是
    **三层结构**，正文要塞进一个 JSON 字符串里：

        { "client_content": {},
          "feed": {"channelInfo": {"sign": {channel_id, guild_id}},
                   "poster": {"id": ""}},
          "jsonFeed": "<JSON 字符串>" }

    最容易错的是 `jsonFeed` 是**字符串**不是对象 —— 传对象会被拒。
    """
    import json as _json
    import time as _time
    import uuid as _uuid

    guild_id = str(a.get("guild_id") or "")
    channel_id = str(a.get("channel_id") or "")
    title = str(a.get("title") or "")
    content = str(a.get("content") or "")
    feed_type = int(a.get("feed_type") or (2 if title else 1))
    lines = [x for x in content.split("\n")] or [""]

    sign = {"channel_id": channel_id, "channel_type": 0, "guild_id": guild_id}

    # 正文片段：每行一个 type=1 的文本段
    segments = [{"pattern_id": "", "text_content": {"text": ln}, "type": 1}
                for ln in lines]

    # 富文本块（排版用）：一个空块 + 每个正文行一块
    now_ms = int(_time.time() * 1000)
    blocks: list[dict[str, Any]] = [
        {"data": [{"children": [], "text": "", "type": 1}],
         "id": str(_uuid.uuid4()).upper(), "type": "blockParagraph"}
    ]
    for i, ln in enumerate(lines):
        blocks.append({
            "data": [{"props": {"fontWeight": 400, "italic": False, "underline": False},
                      "text": ln, "type": 1}],
            "id": str(now_ms + i), "props": {"textAlignment": 0},
            "type": "blockParagraph",
        })

    json_feed: dict[str, Any] = {
        "at_users": None,
        "channelInfo": {"is_square": True, "name": "", "sign": sign},
        "client_task_id": str(_uuid.uuid4()).upper(),
        "contents": {"contents": segments},
        "createTime": 0,
        "createTimeNs": 0,
        "feed_risk_info": {"declaration_type": 0, "iconUrl": "", "risk_content": ""},
        "feed_source_type": 0,
        "feed_type": feed_type,
        "files": [],
        "id": "",
        "images": None,
        "media_lock_count": 0,
        "patternInfo": _json.dumps(blocks, ensure_ascii=False),
        "poi": {"ad_info": {"adcode": 0, "city": "", "district": "", "province": ""},
                "address": "", "location": {"lat": 0, "lng": 0}, "name": ""},
        "poster": {"icon": {"iconUrl": ""}, "id": "", "nick": ""},
        "recommend_channels": [],
        "tagInfos": [],
        "third_bar": {"button_scheme": "", "content_scheme": "", "id": ""},
        "title": {"contents": [{"pattern_id": "", "text_content": {"text": title},
                                "type": 1}]} if title else {"contents": []},
        "topic_contents": [],
        "videos": None,
    }

    return {
        "client_content": {},
        "feed": {"channelInfo": {"sign": {"channel_id": channel_id,
                                          "guild_id": guild_id}},
                 "poster": {"id": ""}},
        "jsonFeed": _json.dumps(json_feed, ensure_ascii=False),
    }


#: 命令名 → 构造器（未登记的走通用 camelCase 转换）
_BUILDERS: dict[str, Callable[[dict], dict]] = {
    "get-my-join-guild-info": _my_join_guild_info,
    "get-guild-info": _guild_info,
    "get-guild-channel-list": _guild_channel_list,
    "search-guild-content": _search_guild_content,
    "get-guild-feeds": _guild_feeds,
    "get-feed-detail": _feed_detail,
    "get-feed-comments": _feed_comments,
    "search-guild-feeds": _search_guild_feeds,
    "get-notices": _notices,
    "publish-feed": _publish_feed,
    "join-guild": _join_guild,
}


def build_mcp_args(action: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """命令名 + 本项目入参 → MCP 实参。"""
    builder = _BUILDERS.get(action)
    if builder is not None:
        return builder(arguments)
    return _to_camel_keys(arguments)


def _to_camel_keys(value: Any) -> Any:
    """通用兜底：snake_case → camelCase。"""
    if isinstance(value, dict):
        return {_camel(k): _to_camel_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_camel_keys(v) for v in value]
    return value


def _camel(name: str) -> str:
    if "_" not in name:
        return name
    head, *rest = name.split("_")
    return head + "".join(p[:1].upper() + p[1:] for p in rest)
