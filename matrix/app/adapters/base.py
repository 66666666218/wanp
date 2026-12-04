# -*- coding: utf-8 -*-
"""平台适配器抽象基类(L1)。

★ 加第四个平台(如小红书)的成本 = 实现本基类 + 在 `PLATFORMS` 注册,
  上层(L2 能力层 / L3 业务层)**一行都不用改**。

## 路线差异(见开发文档第 8 节)
- 贴吧:**全协议**(aiotieba),采集与发帖都不开浏览器
- 微博:**全协议**。发布走 `m.weibo.cn/api/statuses/update`(XSRF 令牌换签名墙,
  第五轮审查 2026-10 调研确认可行,M7 真号验证)
- 知乎:协议采集 + **Playwright 发布**。发布接口要 x-zse-96 签名 —— 它绑死
  App 端 libencrypt.so 逆向,知乎一更新算法就全挂且没有稳定报错信号;
  浏览器里 JS 自己算签名反而更稳。**只有知乎这一个动作用浏览器。**
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.infra.context import RequestContext


@dataclass
class PublishResult:
    ok: bool
    url: str = ""
    tid: str = ""
    #: 结构化错误类型,给 AccountHub.from_error 做状态映射
    error: str = ""
    #: 是否需要人介入(扫码/过验证)
    needs_human: bool = False


@dataclass
class WarmAction:
    """一个养号动作。由 Warmer 按概率抽取后交给适配器执行。

    ★ `target` / `forum` / `payload` 是**三种不同的东西**,别混用:
      - `forum`  = 吧名 / 话题名(`follow` 用)
      - `target` = 帖子 ID / 回答 ID / 微博 mid 或 mblogid(`browse` / `page` /
        `like` / `comment` / `comments` / `profile` / `collect` 用;
        `collect` 的微博 mblogid 由适配器内部 statuses/show 换数字 mid)
      - `payload`= 关键词(`search` 用)

    混用的后果:贴吧 `follow_forum(吧名)` 拿到 tid 会失败,而
    `get_posts(tid)` 拿到吧名会 `ValueError` —— 两种失败看起来一模一样,
    排查时根本分不清是"参数取错了"还是"被风控了"。
    """
    # browse/sign/like/follow/comment/search/page/comments/profile/collect
    # (comments/profile = 贴吧专属;collect = 微博专属,见各适配器 warm_catalog)
    kind: str
    target: str = ""
    payload: str = ""
    forum: str = ""
    #: ★ `browse` 用的**完整 URL**(2026-10-18)。为什么 target 不够:
    #:   `target` 是裸 id,而知乎的回答 id 和专栏 id **都是 19 位数字** ——
    #:   光看 id 拼不出网页地址(拼错就是 404)。而浏览必须知道"是回答还是
    #:   专栏":`api/v4/articles/{id}` 协议 403 走不通,只能按形状走浏览器。
    #:   贴吧 `get_posts` 只吃 tid,所以 target 照旧,两个字段各管一段。
    url: str = ""


class PlatformAdapter(ABC):
    platform: str = ""

    # ---------------- 指纹 + 出口(P0-4 / P0-5) ----------------

    @staticmethod
    def ctx(account=None, mobile: bool = False, xhr: bool = False,
            referer: str = "") -> "RequestContext":
        """★ L1 取请求上下文的**唯一入口**。

        适配器里**不许**出现硬编码 UA,也**不许**发不带代理的请求 ——
        否则"四者同源"和"一号一 IP"两条铁律都是纸上的。
        `account=None` = 匿名(采集/游客探针)。
        `xhr=True` = 这次请求是接口/AJAX(发帖、点赞、关注),用 AJAX 头集。
        """
        from app.infra.egress import request_context

        return request_context(account, mobile=mobile, xhr=xhr, referer=referer)

    # ---------------- 采集 ----------------

    @abstractmethod
    def search(self, keywords: list[str], cookie: str = "",
               limit: int = 20, account=None, pages: int = 1,
               rn: int = 20) -> list[dict]:
        """采集。返回**统一记录形状**:

        ★ `account` 传进来时,采集请求走**该号的指纹与出口**
          (带登录态的请求必须与存档同源,见 P0-5)。传 None = 匿名。
        ★ `pages` / `rn` 是采集强度(`collect_pages` / `collect_rn`)。
          贴吧 `rn` 上限 50,>50 服务端会退化成 10 条;知乎没有翻页,
          用 `limit` 控制单次条数。
        `{platform, uid, name, url, snippet, pan_link, pan_links, metrics,
          keyword, publish_at}`

        ★ 硬失败**必须抛异常**,绝不返回空列表冒充"没搜到"(否则"平台挂了"
        会被读成"今天没人发资源")。
        """

    # ---------------- 发布 ----------------

    @abstractmethod
    def publish(self, account, title: str, body: str,
                target: str = "") -> PublishResult:
        """发帖。**只负责发**,门禁在 Publisher(6.8)。"""

    @abstractmethod
    def comment(self, account, tid: str, text: str,
                url_hint: str = "") -> PublishResult:
        """回帖 / 评论(Auto-Bump 用)。

        `url_hint`:发帖时存下的真实 URL。有些平台单看 id 分不出目标形状
        (知乎回答/文章都是 19 位纯数字),而 URL 里写着 —— 已知信息优先,
        别再去问一个可能被风控拦下的判别接口。
        """

    # ---------------- 养号 ----------------

    @abstractmethod
    def warm(self, account, action: WarmAction) -> bool:
        """执行一个养号动作。失败返回 False(由 Warmer 决定是否熔断)。"""

    def warm_catalog(self) -> dict[str, str]:
        """该平台支持的养号动作 → 说明。供控制台展示。"""
        return {}

    #: ★ `page`(翻页)动作的 target 必须是哪种 URL 形态(2026-10-22)。
    #:   非空 = 只收 `origin_url` 里含这段路径的帖子;None = 任何 tid 都行。
    #:   知乎必须填 `"/answer/"`:它的 `_page` 打的是
    #:   `api/v4/answers/{id}/comments`,专栏 id(`/p/{id}`)打上去必 404,
    #:   每轮白丢一个养号动作。
    #:   ⚠️ 判据是 **URL 路径段**,不是 id 长度 —— 19 位雪花 id 在回答和专栏
    #:   里都有,长度这个一维特征完全没有判别力(第 ㊱ 条)。
    #:   ★ 这条**平台知识**归适配器,不归 Warmer(后者不该知道知乎的 URL 长相)。
    PAGE_TARGET_PATH: str | None = None

    # ---------------- 存活 / 签到 ----------------

    @abstractmethod
    def check_alive(self, url: str, cookie: str = "",
                    account=None) -> tuple[bool, str]:
        """帖子是否存活。返回 `(alive, death_reason)`。

        ★ `account` 传进来才能带上该号的指纹与出口 —— 三个实现一直都吃着
          这个参数,是 ABC 签名漏写(签名以契约为准)。
        """

    def probe(self, url: str, cookie: str = "",
              account=None) -> tuple[bool, str, dict | None]:
        """★ 存活探测 + 效果快照,**能一次拿全的平台就一次拿全**(M1 PostMetric)。

        返回 `(alive, death_reason, metrics)`;`metrics` =
        `{"views": int, "replies": int, "likes": int}`,`None` = 该平台没接
        指标采集(或探测失败)—— **调用方必须容忍 None**:那是"没数据",
        不是"没互动"(判词接一个取不到的信号,比不接更糟)。

        默认实现包一层 `check_alive`(metrics=None)。平台覆写时守两条纪律:
        1. **取指标不许把存活探测带崩**:指标是巡检的副产物,探测失败仍按
           `probe_failed` 处置,绝不因为取指标失败把帖子判死;
        2. **别为指标多发请求**:贴吧 `get_posts` 的响应里 `Posts.thread`
           就带 view/reply/agree(2026-10-17 匿名实证),探测那一次请求已经
           带回来了,再发一次纯属放大请求量(与 `_probe_empty` 同纪律)。
        """
        alive, reason = self.check_alive(url, cookie=cookie, account=account)
        return alive, reason, None

    def sign(self, account) -> bool:
        """签到。知乎/微博无签到,默认 no-op。"""
        return True

    def whoami(self, account) -> dict:
        """★ 用当前凭据问平台"我是谁",核验**登录态 + 真实身份**。

        返回 `{"ok": bool, "uid": str, "name": str, "why": str}`。

        ★ 为什么必须有它:只看"cookie 里有没有登录字段"是不够的 ——
        2026-10-18 实测扫两次同一个知乎 App,拿到两套**完全不同**的 cookie
        (都带 z_c0、都算"登录成功"),但 `/api/v4/me` 返回的是同一个 uid。
        没有这一层,系统会把一个号当成两个号去跑矩阵:同 IP、同 UA、同
        一个人在两个档案里互相抢额度 —— 而隔离体检一条都报不出来。

        ★ 未接的平台返回 `ok=False` + 说明原因(**不假报 uid**)。
        """
        return {"ok": False, "uid": "", "name": "",
                "why": f"{self.platform or '该平台'}未接身份核验"}

    def follow(self, account, target: str) -> bool:
        """关注吧 / 话题 / 用户。"""
        return False


#: 注册中心。新平台在这里登记即可被上层发现
PLATFORMS: dict[str, type[PlatformAdapter]] = {}


def register(cls: type[PlatformAdapter]) -> type[PlatformAdapter]:
    PLATFORMS[cls.platform] = cls
    return cls


def get_adapter(platform: str) -> PlatformAdapter:
    """取适配器。★ 按需 import —— 装饰器只有模块被加载时才会注册。"""
    if platform not in PLATFORMS:
        import importlib

        try:
            importlib.import_module(f"app.adapters.{platform}")
        except ImportError:
            pass
    if platform not in PLATFORMS:
        raise KeyError(f"未注册的平台适配器: {platform}(已注册: {list(PLATFORMS)})")
    return PLATFORMS[platform]()
