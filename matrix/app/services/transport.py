# -*- coding: utf-8 -*-
"""发布通道选择(协议路 / 平台开放接口)。

## 为什么要有这一层
`publish_transport` 是**整号切换**,不是按号分流。原因不是洁癖:微博官方公告明确,
「非法调用开放平台接口、微博各端私有业务接口」会**终止开发者资格并冻结应用**。
同一个应用底下既走协议路又走开放接口,等于让整个应用陪着一起去死。
所以这里的返回值只有两种,没有"混合模式"。

## 两条路的调用面不一样,不能硬套一个接口
| | 协议适配器 `adapters` | 开放通道 `channels` |
|---|---|---|
| 发布 | `publish(acc, title, body, target=)` | `publish(acc, title, body, url=)` |
| 巡检 | `probe(url, cookie, account)` → 3 元组 | `check_alive(acc, post_id)` → 2 元组 |

所以**不做统一抽象**:硬包一个"万能接口"会把差异藏起来,而差异正是出错的地方。
调用点各自按通道分支,差异写在明面上(见 `publisher` / `survival`)。

## 一条纪律
通道不可用时**不许静默回落到协议路**。回落就是混合模式,而且是最坏的那种 ——
用户以为在走官方接口,实际还在打私有接口,应用在裸奔。
"""
from __future__ import annotations

from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

PROTOCOL = "protocol"
OPEN = "open"

#: 发布权限档。四档里 `auto` 不是"一种档位",是"没设过,按通道能力推断"。
AUTO = "auto"
FULL = "full"      # 直接发表
DRAFT = "draft"    # 只能建草稿,人点发表
NONE = "none"      # 平台不允许这个号发布(典型:未实名)

RIGHTS = (FULL, DRAFT, NONE)

#: 给人看的档位名。告警与看板都直接用这一份,不许各处自己拼文案
RIGHT_CN = {
    FULL: "可直接发布",
    DRAFT: "仅草稿(需人点发表)",
    NONE: "不可发布",
    AUTO: "按通道自动",
}


def transport_of(st: Settings | None = None) -> str:
    st = st or get_settings()
    val = (getattr(st, "publish_transport", PROTOCOL) or PROTOCOL).strip().lower()
    if val not in (PROTOCOL, OPEN):
        logger.warning("publish_transport=%r 不认识,按 protocol 处理", val)
        return PROTOCOL
    return val


def is_open(st: Settings | None = None) -> bool:
    return transport_of(st) == OPEN


def open_channel(platform: str):
    """取开放通道。平台没有对应通道时返回 `None`(由调用方给出**明确**错误)。"""
    from app.channels.base import get_channel

    try:
        return get_channel(platform)
    except KeyError:
        return None


def no_channel_error(platform: str) -> str:
    """通道缺失时的错误串。

    ★ 前缀 `transport:` 是给 `publisher` 认的:这一类失败**不是账号的病**,
      不写进账号状态机(和 `env:` 同一条纪律 —— 罚错号和放过坏号一样贵)。
    """
    return f"transport:no_open_channel:{platform}"


# ---------------------------------------------------------------- 发布权限档

def publish_right_of(acc, channel=None) -> str:
    """这个号**允许怎么发**。返回 `full` / `draft` / `none`。

    ★ 为什么要有账号级判定,而不是只看 `Channel.can_publish`:
      `can_publish` 是**应用/平台**的资质(这个接口批没批下来);
      "这个号实名了没有、有没有被限制发布" 是**账号**的属性。
      同一个微博应用下挂两个号,一个已实名一个未实名 —— 通道能力一模一样,
      能不能发却不同。只按通道判,未实名的号会被当成"能发",
      发一次失败一次,还顺手把账号状态机打脏(罚错号)。

    ★ `auto` 的推断只在**没有显式设置**时生效,且必须尊重"通道有没有草稿能力":
      通道 `can_publish=False` 而 `can_draft=False` 时推成 `none` ——
      这种平台没有中间形态,不要假装能降级。
    """
    raw = (getattr(acc, "publish_right", AUTO) or AUTO).strip().lower()
    if raw in RIGHTS:
        return raw
    if raw != AUTO:
        logger.warning("publish_right=%r 不认识,按 auto 处理", raw)
    if channel is None:
        # 协议路没有"草稿/权限"概念:能登录就能发
        return FULL
    if getattr(channel, "can_publish", True):
        return FULL
    if getattr(channel, "can_draft", False):
        return DRAFT
    return NONE


def no_right_error(platform: str, right: str = NONE) -> str:
    """权限档不允许发时的错误串。前缀同样是 `transport:`(不计账号)。"""
    return f"transport:no_publish_right:{platform}:{right}"


def right_of_transport(st: Settings | None = None) -> str:
    """给看板用:当前整机走的是哪条路(人话)。"""
    return "开放接口" if is_open(st) else "协议路"
