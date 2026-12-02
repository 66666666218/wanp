# -*- coding: utf-8 -*-
"""官方开放接口通道(L1)。

## 为什么单开一层,不塞进 `app/adapters/`
`adapters/` 那一层的历史包袱是**协议路**——它关心 cookie、签名、指纹、出口。
官方接口完全不需要这些东西:它只认 `access_token`,出口 IP 甚至可以固定成一个。

把两者塞在一起会出事:
- `PlatformAdapter.ctx()` 是"取指纹 + 出口"的唯一入口,官方接口用它纯属浪费,
  而且会让"这个号到底走哪条路"变得不可判(第 ㊱ 条:一维特征没有判别力);
- 状态映射不同:协议路失败常见"被限流/被降权",官方接口失败常见"token 过期/
  额度用尽/内容审核不过" —— 用同一套 `ERROR_MAP` 会把后者全归成前者。

⇒ 分层是**语义分层**,不是目录洁癖。

## 与 adapters 的共用部分
只有 `PublishResult` 这一个 DTO。故意复用而不是各定一套:Publisher 要同时
消费两条路的结果,两套类型会让它分叉成两份几乎一样的代码。

## 注册
和 `adapters.PLATFORMS` 一样按需 import —— 装饰器只在模块被加载时注册。
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from app.adapters.base import PublishResult

__all__ = ["Channel", "PublishResult", "CHANNELS", "register", "get_channel"]


class Channel(ABC):
    """一个平台官方接口通道。"""

    #: 平台标识,与 `adapters` 共用同一套取值(tieba/weibo/zhihu/...)
    platform: str = ""

    #: 这一层固定为 "open",留个字段是为了日志/看板能一眼分辨走的哪条路
    transport: str = "open"

    #: 能不能**直接发**。
    #: ★ `False` 不是"坏了",是账号资质决定的降级形态 —— 典型:未认证的公众号
    #:   有草稿权限、没有发表权限(实测个人订阅号 `draft/add` 200、
    #:   `freepublish/submit` 恒 48001)。这种情况只能"API 建草稿 + 人工点发表"。
    can_publish: bool = True

    #: 能不能建草稿。`can_publish=False` 时必须为 `True`,否则这条通道毫无用处。
    can_draft: bool = False

    #: 能不能评论(顶帖)。`False` = 该平台开放接口没有评论能力,或还没接。
    #: ★ 与 `can_publish` 分开的理由:发布与评论在开放平台里是**两个 Scope**,
    #:   普通权限默认给发布,**评论常常要单独申请**。混成一个开关会让
    #:   "能发不能评"的号被判成"通道没接",顶帖被无声跳过。
    can_comment: bool = False

    def comment(self, account, post_id: str, text: str) -> PublishResult:
        """在**自己已发的帖子**下面回一条(顶帖)。

        ★ 只接受 `post_id`:评论的对象必须是我们发的帖。开放接口里
          "评论任意微博"是另一个权限面(互动/营销类),拿它做引流是
          平台明确打击的行为,不在本层能力内。
        """
        raise NotImplementedError(f"{self.platform} 通道未实现评论")

    def save_draft(self, account, title: str, body: str,
                   url: str = "") -> PublishResult:
        """降级路径:只建草稿,不发表。

        ★ 为什么这条不算"发帖成功":草稿在平台上**对外不可见**,统计口径里
          必须分开。把它记成成功会让"已发 N 条"变成假账,也会让策略层以为
          这个号的转化率很高。
        """
        raise NotImplementedError(f"{self.platform} 通道未实现草稿")

    @abstractmethod
    def publish(self, account, title: str, body: str,
                url: str = "") -> PublishResult:
        """发一条内容。

        `url`:要附带的链接(网盘/落地页)。**空串表示纯文字**。
        各平台对"带链"的处理差别很大(微博 `statuses/share` 会把链接收进
        `url` 字段而不是塞进正文),所以链接必须是**独立参数**,
        不许调用方自己拼进 `body` —— 拼进去就变成了"正文含外链",
        那是另一套风控规则。

        ★ 只负责发。门禁(日限/静默时段/去重)在 Publisher,不在这层。
        """

    # ---------------- 存活 ----------------

    def check_alive(self, account, post_id: str) -> tuple[bool, str]:
        """帖子是否还在。返回 `(alive, death_reason)`。

        默认实现返回 `(True, "")` —— **没接的平台不许假装"已死"**:
        误判死亡会触发补发,补发才是真的浪费额度。
        """
        return True, ""

    # ---------------- 身份 ----------------

    def whoami(self, account) -> dict:
        """问平台"这个 token 是谁的"。返回 `{"ok", "uid", "name", "why"}`。

        ★ 官方接口比协议路更需要它:`access_token` 可能被另一个号的授权覆盖,
        发出去的内容就挂到别人名下了 —— 而这件事在响应里完全看不出来。
        """
        return {"ok": False, "uid": "", "name": "", "why": "未接"}


#: 注册中心。键是平台名。
CHANNELS: dict[str, type[Channel]] = {}


def register(cls: type[Channel]) -> type[Channel]:
    CHANNELS[cls.platform] = cls
    return cls


def get_channel(platform: str) -> Channel:
    """取通道实例。按需 import,和 `adapters.get_adapter` 同一条约定。"""
    if platform not in CHANNELS:
        import importlib

        try:
            importlib.import_module(f"app.channels.{platform}_open")
        except ImportError:
            pass
    if platform not in CHANNELS:
        raise KeyError(f"未注册的官方通道: {platform}(已注册: {list(CHANNELS)})")
    return CHANNELS[platform]()
