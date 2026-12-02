"""命令注册表：kebab 命令名 → (domain, MCP 工具名, 风险等级)。

命名约定（实测确认）：
    CLI flag        --guild-id          kebab-case
    CLI stdin JSON  {"guild_id": ...}   snake_case
    MCP arguments   {"guildId": ...}    camelCase      ← 发往网关时用这个
    MCP 响应          camelCase，CLI 再转成 snake_case 输出
本模块内部一律使用 kebab-case 作为 action 标识。
"""

from __future__ import annotations

from dataclasses import dataclass

READ = "read"
WRITE = "write"
HIGH_RISK = "high-risk-write"


@dataclass(frozen=True, slots=True)
class Action:
    name: str          # kebab-case，如 get-guild-feeds
    domain: str        # feed / manage
    mcp_tool: str      # snake_case，如 get_guild_feeds
    risk: str          # read / write / high-risk-write
    summary: str = ""
    #: 调用时必须补的默认参数（snake_case）。
    #: ⚠️ CLI 会自动补这些，**纯协议直调必须自己带上** ——
    #: 实测漏掉 `sort_option` 时 `get_guild_feeds` 只回 `feedAttachInfo`，**没有 feeds**。
    defaults: tuple[tuple[str, object], ...] = ()

    def resolve(self, arguments: dict) -> dict:
        """合并默认参数（调用方传的优先）。"""
        merged = dict(self.defaults)
        merged.update(arguments)
        return merged


def _mk(name: str, domain: str, risk: str, summary: str = "",
        defaults: tuple[tuple[str, object], ...] = ()) -> Action:
    return Action(name=name, domain=domain, mcp_tool=name.replace("-", "_"),
                  risk=risk, summary=summary, defaults=defaults)


# --- feed 域 ---
_FEED = [
    _mk("get-guild-feeds", "feed", READ, "获取腾讯频道主页帖子",
        defaults=(("sort_option", 1),)),
    _mk("get-channel-timeline-feeds", "feed", READ, "获取版块帖子列表"),
    _mk("get-feed-detail", "feed", READ, "查看帖子详情"),
    _mk("get-feed-comments", "feed", READ, "查看帖子评论"),
    _mk("search-guild-feeds", "feed", READ, "频道内搜索帖子"),
    _mk("get-feed-share-url", "feed", READ, "获取帖子分享短链"),
    _mk("get-notices", "feed", READ, "查看互动消息"),
    _mk("get-next-page-replies", "feed", READ, "评论回复分页"),
    _mk("publish-feed", "feed", WRITE, "发表帖子"),
    _mk("alter-feed", "feed", WRITE, "编辑帖子"),
    _mk("do-comment", "feed", WRITE, "发表/删除评论"),
    _mk("do-reply", "feed", WRITE, "发表/删除回复"),
    _mk("do-like", "feed", WRITE, "评论/回复点赞"),
    _mk("do-feed-prefer", "feed", WRITE, "帖子点赞/取消"),
    _mk("top-feed", "feed", WRITE, "帖子置顶/取消置顶"),
    _mk("set-feed-essence", "feed", WRITE, "设置/取消精华"),
    _mk("push-essence-feed", "feed", WRITE, "推送精华帖通知"),
    _mk("move-feed", "feed", WRITE, "移动帖子到其他版块"),
    _mk("del-feed", "feed", HIGH_RISK, "删除帖子"),
    _mk("delete-and-mute", "feed", HIGH_RISK, "搜帖删除并禁言"),
]

# --- manage 域 ---
_MANAGE = [
    _mk("get-my-join-guild-info", "manage", READ, "我加入的腾讯频道"),
    _mk("get-guild-info", "manage", READ, "腾讯频道资料"),
    _mk("get-guild-channel-list", "manage", READ, "版块列表"),
    _mk("search-guild-content", "manage", READ, "搜索频道/帖子/作者"),
    _mk("get-share-info", "manage", READ, "解析分享链接"),
    _mk("get-guild-share-url", "manage", READ, "频道分享短链"),
    _mk("get-user-info", "manage", READ, "用户资料"),
    _mk("get-guild-member-list", "manage", READ, "成员列表"),
    _mk("guild-member-search", "manage", READ, "按昵称搜索成员"),
    _mk("get-join-guild-setting", "manage", READ, "频道加入设置"),
    _mk("join-guild", "manage", WRITE, "加入腾讯频道"),
    _mk("leave-guild", "manage", HIGH_RISK, "退出腾讯频道"),
    _mk("create-channel", "manage", WRITE, "创建版块"),
    _mk("modify-channel", "manage", WRITE, "修改版块"),
    _mk("delete-channel", "manage", HIGH_RISK, "删除版块"),
    _mk("update-guild-info", "manage", WRITE, "修改频道名称/简介"),
    _mk("upload-guild-avatar", "manage", WRITE, "修改频道头像"),
    _mk("modify-guild-number", "manage", WRITE, "修改频道号"),
    _mk("get-guild-feeds-admin", "manage", READ, "（预留）"),
]

ACTIONS: dict[str, Action] = {a.name: a for a in (_FEED + _MANAGE)}


def get_action(name: str) -> Action:
    """按 kebab 名取命令定义；未注册时抛出明确异常。"""
    if name not in ACTIONS:
        raise KeyError(f"未注册的命令: {name}")
    return ACTIONS[name]


def read_actions() -> dict[str, Action]:
    """返回全部只读命令（Phase 1 只允许这些）。"""
    return {k: v for k, v in ACTIONS.items() if v.risk == READ}
