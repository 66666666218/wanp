# -*- coding: utf-8 -*-
"""微博适配器 —— **全协议**(采集 / 发布 / 养号 / 存活都不开浏览器)。

## 为什么发布也能走协议(第五轮审查的结论)
原计划 M7 用 Playwright 发布。2026-10 调研确认**纯协议可行**:
- 发帖 `POST weibo.com/ajax/statuses/update`,form 编码,字段 `content`
- 评论 `POST weibo.com/ajax/comments/create`,form 编码,字段 `id` + `comment`
- 两者的 CSRF 都是**头** `X-XSRF-TOKEN`,但值必须是**会话 jar 里当前那份**
  `XSRF-TOKEN`(见 `_post_json` 的注释:库里 cookie 串那份会漂移)
- 限流表现是 `ok:0` + errno 10022/10023,正好接我们的退避与状态机

★ 2026-11-10 二次实证(评论接口 + 令牌来源),两条都是抓包/矩阵试出来的:
  ① `m.weibo.cn/api/*` 这一套对**桌面域 cookie** 恒回 `errno=100006 请求非法`。
     发帖当初踩过一次,评论又踩了第二次(12:22 Auto-Bump 顶帖失败)。同病同药:
     换 `weibo.com/ajax/*`。**别在移动域接口上继续调参。**
  ② CSRF 令牌有**两份**:cookie 串里正则取到的是 m.weibo.cn 那套(24 字),
     会话 jar 里另有一份 PC 域认的。拿错那份 → `invalid csrf token`(403)。
     而 403 与"内容不能为空"(400)是完全不同的两件事,别混为一谈 ——
     用空内容打端点就能零副作用地分辨(见 tools/_weibo_comment_probe4.py)。

采集/养号仍走 m.weibo.cn(公开接口,游客可读,移动端画像一致);**写操作走 PC 域**。

★ 与知乎的差别:知乎发布要 x-zse-96 签名(绑死 App 端逆向,一更新就全挂),
所以知乎保持 Playwright;微博没有签名墙,协议化是净收益。
"""
from __future__ import annotations

import random
import time

from app.adapters.base import PlatformAdapter, PublishResult, WarmAction, register
from vendor._compat import get_logger

logger = get_logger(__name__)

#: ★ 微博话题补位(2026-11-09 机制复盘落地):官方 2026 机制调整后
#:   「正文不带话题的博文公域推荐接近 0」(纯图/一句话/无话题都被压),
#:   而带 3 个以上话题又会降权 —— 所以只补 1~2 个,已有 '#' 一个不加
#:   (内容方自己带过就尊重原样,别叠成话题堆)。
_WEIBO_TAG_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # ★ 2026-11-09 补词:素材《网课老师怎么选》正文只有"数学/英语/政治/
    #   专业课/网课/真题",一个"考研"都没写 → 落到兜底 #日常分享#,泛话题
    #   等于把内容丢进海里。受众词比平台名更可靠,按"科目+备考动作"补全。
    ("考研 初试 复试 复习 上岸 备考 二战 择校 押题 冲刺 强化 真题 "
     "网课 专业课 数学 英语 政治 肖四 肖八 张宇 汤家凤 武忠祥 唐迟 腿姐",
     ("#考研#", "#考研经验#")),
    ("片源 画质 电影 剧集 追剧", ("#电影#", "#追剧日常#")),
    ("小说 书单 完结 文荒", ("#小说推荐#", "#书单#")),
    ("设计 素材 笔刷 模板", ("#设计素材#", "#设计#")),
)


def _tags_for(text: str) -> str:
    """按内容猜 1~2 个微博话题;已有 '#' 则不加(返回空串)。"""
    if "#" in text or not text:
        return ""
    for kws, tags in _WEIBO_TAG_RULES:
        if any(k in text for k in kws.split()):
            tail = tags[0]
            if len(tags) > 1 and random.random() < 0.6:
                tail += " " + tags[1]
            return " " + tail
    return " #日常分享#"


@register
class WeiboAdapter(PlatformAdapter):
    platform = "weibo"

    #: 移动域 `st` 令牌缓存：cookie 尾段 → (取到的时间, st)。
    #: 只缓存 10 分钟 —— 它是会轮换的短令牌，缓存太久等于拿过期令牌去点赞。
    _ST_CACHE: dict[str, tuple[float, str]] = {}

    # ★ 养号 browse 素材声明(2026-11-02,修"微博 warm_level 永远 0"):
    #   微博的 browse 分支刷的是**首页/话题 feed**,不消费 target/url ——
    #   而 warmer 的通用闸默认 browse 要 tid+url 两份素材。微博源帖 URL
    #   是 `m.weibo.cn/status/RpqJ4hDSh` 短码形态,`_tid_of` 只认纯数字
    #   ⇒ 微博的 tid 池恒空 ⇒ browse 被降级成 search ⇒ search 在 SCORES
    #   里是 0 分 ⇒ warm_level 永远 0 ⇒ like(40 分门)永远解锁不了。
    #   声明空元组 = browse 不需要任何素材;贴吧/知乎不声明,走默认。
    BROWSE_NEEDS: tuple[str, ...] = ()

    def search(self, keywords: list[str], cookie: str = "",
               limit: int = 20, account=None, pages: int = 1,
               rn: int = 20) -> list[dict]:
        """`m.weibo.cn/api/container/getIndex`,**无签名**,要一枚 `SUB` cookie。"""
        from vendor.weibo_search import search

        # ★ 微博是移动端站,必须取**移动端** UA(拿桌面 UA 打 m.weibo.cn 是自曝)
        ctx = self.ctx(account, mobile=True)
        return search(keywords, cookie=cookie, pages=pages,
                      ua=ctx.ua, proxies=ctx.proxies)[:limit]

    # ---------------- 发布(全协议) ----------------

    def publish(self, account, title: str, body: str,
                target: str = "") -> PublishResult:
        """发一条微博(纯文本,不带图)。

        ★ 图片上传(`picupload.weibo.com`)留给以后 —— 网盘资源帖带截图是加分项,
        但先把纯文本链路跑通,图是锦上添花不是生死线。
        ★ 超话发帖需要 `topic_id`(Target 模型里没有),当前只发主页时间线。
        """
        ck = self._cookie(account)
        if not ck:
            return PublishResult(False, error="缺少 SUB cookie", needs_human=True)
        xsrf = self._xsrf(ck)
        if not xsrf:
            return PublishResult(
                False, error="cookie 缺少 XSRF-TOKEN,请从 m.weibo.cn 登录态"
                             "重新抓取完整 cookie", needs_human=True)
        # 微博没有标题字段:标题并进正文第一行(资帖钩子),正文接后面
        content = f"{title}\n{body}" if title else body
        # ★ 补 1~2 个话题(裸话题/无话题博文公域推荐≈0;≥3 个降权)
        content = content.rstrip() + _tags_for(content)
        # ★ 走 **PC 域** + form 编码(2026-11-10 浏览器抓包实证):
        #   旧实现打 `m.weibo.cn/api/statuses/update` 传 `content`+`st`,对任何
        #   内容都回 `errno=100006 请求非法` —— 这个号因此**一条都没发出去过**,
        #   而库里一直是 healthy。真机抓包看到的真实请求是:
        #     POST https://weibo.com/ajax/statuses/update
        #     application/x-www-form-urlencoded
        #     content=…&visible=0&share_id=&vote=&media=&fp=…
        #   字段名是 `content`(**不是 `text`,更不是 `st`**);`fp` 是设备指纹,
        #   实测**不带也能发**(去掉后仍返回 id),所以不伪造它。
        #   `st` 是 m.weibo.cn 那套 CSRF 表单字段,PC 域改用 `X-XSRF-TOKEN` 头。
        ctx = self.ctx(account, mobile=False, xhr=True)
        r = self._post_json(
            ctx, ck, xsrf, "https://weibo.com/ajax/statuses/update",
            {"content": content, "visible": "0", "share_id": "",
             "vote": "", "media": ""},
            referer="https://weibo.com/")
        if r is None:
            return PublishResult(False, error="微博发布请求异常")
        return self._to_result(r, "发布")

    def comment(self, account, tid: str, text: str,
                url_hint: str = "") -> PublishResult:
        """评论一条微博(Auto-Bump 顶帖也走这里)。

        ★ 2026-11-10:走 **PC 域**。原实现打 `m.weibo.cn/api/comments/create`
        传 `id`+`mid`+`content`,Auto-Bump 报 `请求非法(errno=100006)` ——
        与发帖当初一模一样的死法(桌面域会话打移动域接口)。真接口是
        `POST weibo.com/ajax/comments/create`,form 字段是 `comment`
        (**不是 `content`**,内容留空时平台的原话是「评论内容不能为空！」)。
        """
        ck = self._cookie(account)
        if not ck:
            return PublishResult(False, error="缺少 SUB cookie", needs_human=True)
        xsrf = self._xsrf(ck)
        if not xsrf:
            return PublishResult(
                False, error="cookie 缺少 XSRF-TOKEN,请从登录态重新抓取完整 cookie",
                needs_human=True)
        ctx = self.ctx(account, mobile=False, xhr=True)
        r = self._post_json(
            ctx, ck, xsrf, "https://weibo.com/ajax/comments/create",
            {"id": tid, "comment": text, "is_repost": "0"},
            referer=f"https://weibo.com/at/weibo")
        if r is None:
            return PublishResult(False, error="微博评论请求异常")
        return self._to_result(r, "评论", with_url=False)

    def repost(self, account, mid: str, text: str = "") -> PublishResult:
        """转发一条微博（2026-11-18 打通）。

        与评论同一个 PC 域家族，但**端点与字段都不同**（别再混用，混了会被
        当成"评论并转发"里的纯评论，转发本身不成立）：

            POST https://weibo.com/ajax/statuses/repost
            form: id=<mid> & comment=<转发语> & is_repost=1 & is_comment=0

        实测（#3 转自己的一条）：200，返回
        `{"statuses":{"id":5366709183846136,"text":"…","created_at":…}}`。
        ★ 判据 = 响应里有 `statuses.id`（新微博 id）；这接口出错同样回 200，
          只判状态码会把"没转出去"记成"转了"（与点赞 `ok:-100` 同一类坑）。
        """
        ck = self._cookie(account)
        if not ck:
            return PublishResult(False, error="缺少 SUB cookie", needs_human=True)
        xsrf = self._xsrf(ck)
        if not xsrf:
            return PublishResult(
                False, error="cookie 缺少 XSRF-TOKEN,请从登录态重新抓取完整 cookie",
                needs_human=True)
        mid = (mid or "").strip()
        if not mid.isdigit():
            return PublishResult(False, error=f"转发缺 mid(拿到 {mid!r})")
        ctx = self.ctx(account, mobile=False, xhr=True)
        data = self._post_json(
            ctx, ck, xsrf, "https://weibo.com/ajax/statuses/repost",
            {"id": mid, "comment": text or "", "is_repost": "1",
             "is_comment": "0"},
            referer=f"https://weibo.com/detail/{mid}")
        if data is None:
            return PublishResult(False, error="微博转发请求异常")
        new_id = str(((data or {}).get("statuses") or {}).get("id") or "")
        if not new_id:
            return PublishResult(
                False, error=f"微博转发未生成新微博:{str(data)[:200]}")
        logger.info("微博转发成功 mid=%s -> new_id=%s", mid, new_id)
        return PublishResult(True, tid=new_id,
                             url=f"https://m.weibo.cn/status/{new_id}")

    def favorite(self, account, mid: str) -> PublishResult:
        """收藏一条微博（2026-11-27 真号抓包实证）。

        收藏接口与点赞/转发**不同族别**,别互抄参数:

            POST https://weibo.com/ajax/statuses/createFavorites
            form: id=<数字 mid>
            header: X-XSRF-TOKEN（走 `_post_json` 的 jar 优先 + 自愈）

        抓包样本（#3 点他人微博的 ∨ → 收藏）:
            200 {"status":{...,"id":5369823418908910,"favorited":true,...},...}
        随后的 `GET /ajax/favorites/tags` 回 `ok:1 / fav_total_num`。

        ★ 判据 = `status.favorited is True`,**不是状态码 200**:
          与转发 `statuses.id` / 点赞 `ok` 同一类坑 —— 写接口出错也回 200。
          ★ mid 必须是数字 long（浏览器抓包里 form 就是数字 id）；
          字母数字混排的 mblogid 直接拒,不拿异常输入验通道。
        """
        ck = self._cookie(account)
        if not ck:
            return PublishResult(False, error="缺少 SUB cookie", needs_human=True)
        xsrf = self._xsrf(ck)
        if not xsrf:
            return PublishResult(
                False, error="cookie 缺少 XSRF-TOKEN,请从登录态重新抓取完整 cookie",
                needs_human=True)
        mid = (mid or "").strip()
        if not mid.isdigit():
            return PublishResult(False, error=f"收藏缺数字 mid(拿到 {mid!r})")
        ctx = self.ctx(account, mobile=False, xhr=True)
        data = self._post_json(
            ctx, ck, xsrf, "https://weibo.com/ajax/statuses/createFavorites",
            {"id": mid}, referer=f"https://weibo.com/detail/{mid}")
        if data is None:
            return PublishResult(False, error="微博收藏请求异常")
        status = (data or {}).get("status") or {}
        if status.get("favorited") is not True:
            return PublishResult(
                False, error=f"微博收藏未生效:{str(data)[:200]}")
        logger.info("微博收藏成功 mid=%s", mid)
        return PublishResult(True, tid=mid)

    def follow(self, account, target: str) -> bool:
        """关注用户 / 取消关注（2026-11-18 打通）。

        两个端点在微博侧**故意不对称**，写错任何一个都会失败：

            ｜动作  ｜路径                                  ｜参数        ｜
            ｜关注  ｜POST /ajax/friendships/create          ｜friend_uid ｜
            ｜取关  ｜POST /ajax/friendships/**destory**     ｜uid         ｜

        ★ 取关是 `destory`（微博自己的拼写错误）。写正确的 `destroy`
          返回 **HTML 404「你访问的地址不存在」** —— 这条坑很容易被读成
          "没有取关接口"，然后每次关注都变成不可撤销的写操作。
        ★ 关注只传 `uid` 会回 400「参数错误」；必须 `friend_uid`（可同时带 uid）。
        ★ 判据看响应体：成功返回被关注用户的 `id`/`screen_name`；
          失败是 `{"ok":0,"message":"…"}`（HTTP 仍可能是 200/400）。
        """
        uid = str(target or "").strip()
        if not uid.isdigit():
            logger.warning("微博关注缺 uid(target=%r),跳过", target)
            return False
        ck = self._cookie(account)
        if not ck:
            return False
        ctx = self.ctx(account, mobile=False, xhr=True)
        data = self._post_json(
            ctx, ck, self._xsrf(ck),
            "https://weibo.com/ajax/friendships/create",
            {"friend_uid": uid, "uid": uid},
            referer=f"https://weibo.com/u/{uid}")
        ok = bool(data) and not data.get("ok") == 0 and bool(
            (data or {}).get("id") or (data or {}).get("screen_name"))
        if not ok:
            logger.warning("微博关注失败 uid=%s 响应=%.160s", uid, str(data))
        return ok

    def unfollow(self, account, target: str) -> bool:
        """取消关注。端点拼写是 `destory`（见 `follow` 的说明）。"""
        uid = str(target or "").strip()
        if not uid.isdigit():
            return False
        ck = self._cookie(account)
        if not ck:
            return False
        ctx = self.ctx(account, mobile=False, xhr=True)
        data = self._post_json(
            ctx, ck, self._xsrf(ck),
            "https://weibo.com/ajax/friendships/destory",
            {"uid": uid}, referer=f"https://weibo.com/u/{uid}")
        ok = bool(data) and not data.get("ok") == 0 and bool(
            (data or {}).get("id") or (data or {}).get("screen_name"))
        if not ok:
            logger.warning("微博取关失败 uid=%s 响应=%.160s", uid, str(data))
        return ok

    # ---------------- 养号 ----------------

    def warm_catalog(self) -> dict[str, str]:
        """★ "page"(翻页)2026-10-17 白天工单接入:`_page()` 翻微博评论第 2-3 页
        (`api/comments/show?id={mid}&page=2|3`),公开 GET;tid 是采集
        origin_url 末段的微博 mid。

        ★ "follow"(关注)**2026-11-18 恢复**:10-22 摘掉它的两条理由现在都不成立。
        ① 字段错位已修 —— warmer 现在把 uid 放 `target`(`forum` 只给贴吧);
        ② "uid 没有来源"是**误判**:`source_posts.author_uid` 的采集率实测
           100%(weibo 205/205),而微博的 `author_uid` 就是数字 uid
           (`5997404933`),正好是 `friendships/create` 要的 `friend_uid`。
        以前以为"只有 mid",是只看 `origin_url` 没看这一列。
        """
        return {"browse": "刷首页/话题页(低危)", "search": "搜索(低危)",
                "page": "翻看微博评论第 2-3 页(低危)",
                "like": "点赞(中危)",
                "follow": "关注作者(中危,好友关系写操作)",
                # ★ 收藏(2026-11-27 真号抓包接线):私域写操作,不产生公开
                #   内容,风险与点赞同级。投放目标来自采集库(mblogid),
                #   warm() 内部用 statuses/show 换数字 mid 再调 favorite()。
                "collect": "收藏微博(中危,私域写操作)"}

    def warm(self, account, action: WarmAction) -> bool:
        ck = self._cookie(account)
        if not ck:
            return False
        # ★ 指纹与出口一律从存档取(移动端),不硬编码 UA(P0-5)。
        #   xhr=True:这些是 m.weibo.cn 的 AJAX 接口,头集必须是接口头
        ctx = self.ctx(account, mobile=True, xhr=True)
        # ★ cookie 交给会话的 CookieJar,头里不再手工拼(见 http.session_for)
        extra = {"MWeibo-Pwa": "1"}
        if action.kind == "browse":
            return self._browse(ctx, extra, cookie=ck)
        if action.kind == "search":
            return self._browse(ctx, extra, action.payload or action.target, cookie=ck)
        if action.kind == "page":
            # ★ 翻页(2026-10-17 白天工单):tid = 采集 origin_url 末段的 mid,
            #   翻的是那条微博的**评论第 2-3 页**(真人看完正文会接着翻评论)。
            #   缺 tid 显式跳过、不发请求 —— 与贴吧/知乎同一参数纪律。
            tid = str(action.target or "").strip()
            if not tid.isdigit():
                logger.warning("微博翻页缺 tid(target=%r),跳过", action.target)
                return False
            return self._page(ctx, extra, tid, cookie=ck)
        if action.kind == "like":
            return self._like(ctx, extra, action.target, cookie=ck)
        if action.kind == "follow":
            # ★ 读 `target`(数字 uid),**不是** `forum` —— 10-22 摘除 follow 的
            #   第 ① 条原因就是字段错位:warmer 塞 `forum`、这里读 `target`,
            #   打出去的是 `friendships/create?friend_uid=`(空),必失败。
            #   缺 uid 显式跳过、不发请求(与 page/like 同一参数纪律):
            #   `follow(account, "")` 只会白写一次失败日志。
            uid = str(action.target or "").strip()
            if not uid.isdigit():
                logger.warning("微博关注缺数字 uid(target=%r),跳过", action.target)
                return False
            return self.follow(account, uid)
        if action.kind == "collect":
            # ★ 收藏写接口只认数字 mid(2026-11-27 抓包实证),而采集库
            #   origin_url 全是 mblogid(RtjrYyX6n)。用**同一个公开读接口**
            #   statuses/show 把 mblogid 换成数字 mid —— 这不是盲探:
            #   抓包时浏览器 detail 页跳转拿到的就是它,且实测带 cookie
            #   200 / ok:1 / id=5369823418908910 与收藏报文里的 id 一致。
            #   解析不出来就跳过,不拿异常输入去撞写接口。
            raw = str(action.target or "").strip()
            if not raw:
                logger.warning("微博收藏缺 target,跳过")
                return False
            mid = raw if raw.isdigit() else self._resolve_mid(ctx, extra, raw, ck)
            if not mid:
                logger.warning("微博收藏解析不出数字 mid(mblogid=%r),跳过", raw)
                return False
            res = self.favorite(account, mid)
            return bool(res.ok)
        return False

    @staticmethod
    def _resolve_mid(ctx, extra: dict, mblogid: str, cookie: str = "") -> str:
        """mblogid → 数字 mid,走公开读接口 `statuses/show`。

        解析失败返回空串(不抛、不猜),由调用方决定跳过动作。微博读侧
        不受限,这里的**一次读**是收藏动作内在的一部分(浏览器点收藏前
        也先加载了详情页),不是额外的养号读请求。
        """
        from app.infra.http import request_via

        # ★ 2026-11-28 根因:statuses/show 必须有 Referer,否则回 403「不合法的请求」
        #   （上一轮误判成"代理出口被限流",其实是缺这个头）。这是该接口的必要头,
        #   属方法自身职责,不依赖调用方 extra 传 —— 合并而非替换,保留 MWeibo-Pwa。
        headers = dict(extra or {})
        headers.setdefault("Referer", "https://m.weibo.cn/")
        try:
            r = request_via(ctx, "GET", "https://m.weibo.cn/statuses/show",
                            cookie=cookie, params={"id": mblogid}, headers=headers)
            if r.status_code != 200:
                return ""
            d = r.json()
            if d.get("ok") != 1:
                return ""
            mid = str(((d.get("data") or {}).get("id") or ""))
            return mid if mid.isdigit() else ""
        except Exception as exc:  # noqa: BLE001 - 解析失败=跳过,不是账号问题
            logger.warning("微博 mblogid→mid 解析异常 %r: %s", mblogid, exc)
            return ""

    def _page(self, ctx, extra: dict, mid: str, cookie: str = "") -> bool:
        """翻看微博评论第 2-3 页(`api/comments/show`,公开 GET)。"""
        from app.infra.http import request_via

        try:
            r = request_via(ctx, "GET",
                            "https://m.weibo.cn/api/comments/show",
                            cookie=cookie,
                            params={"id": mid, "page": random.choice((2, 3))},
                            headers=extra)
            return r.status_code == 200
        except Exception as exc:  # noqa: BLE001
            logger.warning("微博翻页失败: %s", exc)
            return False

    def _browse(self, ctx, extra: dict, kw: str = "", cookie: str = "") -> bool:
        from app.infra.http import request_via

        try:
            cid = ("100103type=1&q=" + kw) if kw else "100103type=1"
            r = request_via(ctx, "GET",
                            "https://m.weibo.cn/api/container/getIndex",
                            cookie=cookie,
                            params={"containerid": cid, "page_type": "searchall",
                                    "page": 1},
                            headers=extra)
            return r.status_code == 200
        except Exception as exc:  # noqa: BLE001
            logger.warning("微博浏览失败: %s", exc)
            return False

    def _like(self, ctx, extra: dict, mid: str, cookie: str = "") -> bool:
        """给一条微博点赞 —— **移动域 + `st` 令牌**（2026-11-18 打通）。

        ★ 两个坑，都是实测出来的：
        1. **必须带 `st`**。`m.weibo.cn/api/attitudes/create` 少了它，要么
           `ok:-100` 要求登录、要么被当成非法请求；`st` 要从
           `GET m.weibo.cn/api/config` 的 `data.st` 现取（6 位短令牌，
           会轮换，不能缓存太久）。注意 config 里 `login` 必须是 true ——
           桌面域能发博 ≠ 移动域认这份 cookie，两者要分别确认。
        2. **成功判据是 `ok == 1`，不是 HTTP 200**。这个接口出错时照样回
           200 + `{"ok":-100,...}`，只看状态码会把"没赞上"记成"赞了"，
           养号分白涨、动作其实一次没生效（假成功比失败更贵）。
        """
        from app.infra.http import request_via

        # ★ 只认**数字 long mid**（2026-11-18，多份第三方实现独立确认）：
        #   点赞/转发/收藏这一类写接口都不接受字母数字混排的 `mblogid`
        #   （`Qyj0ifs0m` 那种，`getPost` 用它、写接口用它必失败）。
        #   我们的素材库里两种都有，不挡住就会排出"看着发了、其实没生效"的动作 ——
        #   而它同样回 200，只能靠日志里 `ok` 才能发现。
        mid = str(mid or "").strip()
        if not mid.isdigit():
            logger.warning("微博点赞要数字 mid,拿到 %r,跳过", mid)
            return False

        hdr = {"X-Requested-With": "XMLHttpRequest", "MWeibo-Pwa": "1",
               "Referer": f"https://m.weibo.cn/detail/{mid}",
               "Accept": "application/json, text/plain, */*"}
        hdr.update(extra or {})
        try:
            st = self._st_token(ctx, cookie)
            data = {"id": mid, "attitude": "heart"}
            if st:
                data["st"] = st
            r = request_via(ctx, "POST",
                            "https://m.weibo.cn/api/attitudes/create",
                            cookie=cookie, data=data, headers=hdr)
            if r.status_code != 200:
                logger.warning("微博点赞 HTTP %s: %s", r.status_code,
                               (r.text or "")[:120])
                return False
            body = r.json() or {}
            ok = int(body.get("ok") or 0)
            if ok != 1:
                # ok:-100 = 这份 cookie 在移动域不认（需重新登录）
                logger.warning("微博点赞被拒 ok=%s %s", ok,
                               str(body.get("url") or "")[:80])
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("微博点赞失败: %s", exc)
            return False

    def _st_token(self, ctx, cookie: str) -> str:
        """取移动域 `st` 令牌（短缓存 10 分钟，令牌会轮换）。"""
        from app.infra.http import request_via

        key = cookie[-24:] if cookie else ""
        now = time.time()
        hit = self._ST_CACHE.get(key)
        if hit and now - hit[0] < 600:
            return hit[1]
        try:
            r = request_via(ctx, "GET", "https://m.weibo.cn/api/config",
                            cookie=cookie,
                            headers={"X-Requested-With": "XMLHttpRequest",
                                     "Referer": "https://m.weibo.cn/"})
            data = (r.json() or {}).get("data") or {}
            st = str(data.get("st") or "")
            if data.get("login") is False:
                logger.warning("微博移动域未登录（这份 cookie 只在 PC 域有效）")
            if st:
                self._ST_CACHE[key] = (now, st)
            return st
        except Exception as exc:  # noqa: BLE001 - 取不到 st 也让请求发出去
            logger.warning("微博取 st 失败: %s", exc)
            return ""

    # ---------------- 存活 ----------------

    def probe(self, url: str, cookie: str = "",
              account=None) -> tuple[bool, str, dict | None]:
        """★ 存活 + 效果快照(M7 PostMetric,2026-10-26 夜审第 2 轮)。

        为什么以前微博永远拿不到指标:本类**没有覆写 `probe()`**,一直吃
        `base` 的默认实现(包一层 `check_alive`,metrics 恒 `None`)——
        `survival` 的 `_save_metric` 因此从来不落微博的快照,"M7 待接"
        的真实原因就在这里,不是数据回流层没写。

        指标走 `statuses/show?id=<mid>`（2026-11-27 起含 `views`）:与 `search()`
        同一套 AJAX 头集与 cookie 罐,采集侧已在真号上验证过。
        ★ 2026-11-27 修正"微博不公开浏览量"的旧判断：实测 `statuses/show`
        的 `data.reads` 就是**累计阅读数** —— 5 条真 mid 随帖龄递增
        （11-26:14 / 11-25:46 / 11-24:52 / 11-23:51 / 11-22:46），零新增请求。
        现在 metrics 带 `views`，回流判据仍只认 replies+likes（不受影响）。

        ★ 存活判据**仍以 `check_alive` 为准**:删帖后 `getIndex` 究竟回 `ok:0`
          还是 `ok:1` 且无 card,本项目**没有真号实证** —— 认不出形态就不许判死
          (与"探测失败 ≠ 存活""死链只认措辞明确"同一条口径)。所以只有
          "指标确实拿到了"才由这里直接判活(能返回指标本身就证明帖子在);
          拿不到就原样退回 `check_alive`,它那套 200/404 判据一字不动。
          代价只在异常/删除/风控这几条少数路径上多发一个请求(正常探活仍是 1 个)。
        """
        mid = str(url or "").rstrip("/").split("/")[-1].split("?")[0]
        if not mid.isdigit():
            alive, reason = self.check_alive(url, cookie=cookie, account=account)
            return alive, reason, None
        ctx = self.ctx(account, mobile=True, xhr=True)
        metrics = self._metrics_of(ctx, mid, cookie)
        if metrics is not None:
            return True, "", metrics
        alive, reason = self.check_alive(url, cookie=cookie, account=account)
        return alive, reason, None

    def _metrics_of(self, ctx, mid: str, cookie: str) -> dict | None:
        """取单条微博的互动快照。拿不到就返回 `None` —— **不许编 0**。

        返回 None 的每一种情形都必须区分得清"没数据"与"零互动":
        死帖的 0 互动不是真信号,编出来的 0 会污染回流判据。

        ★ 2026-11-23 修正接口:`container/getIndex?type=mid&value=<mid>`
          **已经废弃** —— 实测返回 `{"ok":0,"msg":"链接http://m.weibo.cn/
          api/container/getIndex无效","errno":404}`。而旧代码只看
          `status_code != 200` 就 return,于是**每一条微博都静默拿不到指标**
          (PostMetric 里微博 10 条全是 None,不是"没互动"是"根本没采到")。
          改用 `statuses/show?id=<mid>`:实测匿名 + 单次请求即 200/ok:1,
          不需要预热会话(所以不必为它维护 `_T_WM`)。
        """
        from app.infra.http import request_via

        try:
            r = request_via(ctx, "GET", "https://m.weibo.cn/statuses/show",
                            cookie=cookie,
                            params={"id": mid},
                            headers={"MWeibo-Pwa": "1",
                                     "Referer": f"https://m.weibo.cn/detail/{mid}"})
        except Exception as exc:  # noqa: BLE001
            # ★ 指标是巡检的副产物:取不到只留痕,绝不把存活判定带崩
            logger.warning("微博指标探测失败(不影响存活判定):%s", str(exc)[:80])
            return None
        if getattr(r, "status_code", 0) != 200:
            return None
        try:
            body = r.json() or {}
        except Exception:  # noqa: BLE001 - 返回的不是 JSON(风控页/空体)
            return None
        # ★ 两层信封:`{"ok":1,"data":{…mblog…}}` —— `ok` 在外层。
        if int(body.get("ok") or 0) != 1:
            return None
        mblog = self._mblog_of(body.get("data") or {})
        if not isinstance(mblog, dict):
            return None
        # ★ 2026-11-27: `reads` = 累计阅读数（已真号验证随帖龄递增，见 probe
        #   tools/_probe_metric_fields2.py）。旧代码注释说"微博不公开 views"
        #   是错的 —— 它一直在这个接口里，只是没人摘。
        metrics = {"replies": int(mblog.get("comments_count") or 0),
                   "likes": int(mblog.get("attitudes_count") or 0)}
        reads = mblog.get("reads")
        if reads is not None:
            try:
                metrics["views"] = int(reads)
            except (TypeError, ValueError):  # noqa: BLE001 - 字段变形就不指标
                pass
        return metrics

    @staticmethod
    def _mblog_of(data: dict) -> dict | None:
        """从响应里掏出 mblog。三种形态都要认(踩过两种)。

        - `statuses/show`:`data` **本身就是 mblog**,字段平铺(当前主路)
        - `getIndex` 单条:`data.mblog`
        - `getIndex` 列表:`data.cards[].mblog`
        """
        if isinstance(data.get("mblog"), dict):
            return data["mblog"]
        for card in data.get("cards") or []:
            if isinstance(card, dict) and isinstance(card.get("mblog"), dict):
                return card["mblog"]
        if "comments_count" in data or "attitudes_count" in data:
            return data
        return None

    def check_alive(self, url: str, cookie: str = "", account=None) -> tuple[bool, str]:
        """★ `account` 传进来才能带上该号的移动端指纹与出口。"""
        from app.infra.http import request_via

        if not url:
            return False, "no_url"
        ctx = self.ctx(account, mobile=True)
        try:
            r = request_via(ctx, "GET", url, cookie=cookie)
        except Exception as exc:  # noqa: BLE001
            # ★ 探测失败 ≠ 存活(与贴吧口径一致, Survival 只认 probe_failed)。
            #   吞成 (True, "") 的后果:网络/代理抖动时"接口挂了"被读成
            #   "帖子还在" → 死帖永远不死 → 聚集告警不响、目标位不关停、
            #   老虎机收到假成功。留痕是为了让人知道探测本身在失败。
            logger.warning("微博存活探测失败(不判死也不判活):%s", str(exc)[:80])
            return True, "probe_failed"

        code = int(getattr(r, "status_code", 0) or 0)
        if code in (404, 410):
            return False, "deleted"
        if code == 200:
            return True, ""
        # ★ 其余状态码一律**未知**,不许当活(2026-10-26 夜审第 5 轮):
        #   以前这里直接 `return True, ""` —— 403 风控 / 429 限流 / 5xx / 0
        #   全被读成"帖子还在"。这条和 probe 的 ok:0 回退叠在一起更危险:
        #   微博一被风控(403 页面),活帖死帖都判活,死帖永远不死。
        #   "认不出形态"的正确处置是 probe_failed(不判死、也不许当成功),
        #   与"探测失败 ≠ 存活""死链只认措辞明确"同一条口径。
        logger.warning("微博存活探测异常状态码 %s(不判死也不判活):%s",
                       code, str(url)[:80])
        return True, "probe_failed"

    # ---------------- 内部 ----------------

    @staticmethod
    def _xsrf(cookie: str) -> str:
        """从 cookie 里取 `XSRF-TOKEN`。取不到返回空串——**不许猜**。

        它同时出现在请求头 `X-XSRF-TOKEN` 和表单 `st` 里,是微博 AJAX 接口
        的 CSRF 令牌。没有它说明抓 cookie 时没登录干净,老实让人重抓。
        """
        import re

        m = re.search(r"XSRF-TOKEN=([^;\s]+)", cookie or "")
        return m.group(1) if m else ""

    def _post_json(self, ctx, ck: str, xsrf: str, url: str,
                   form: dict, referer: str) -> dict | None:
        """统一的 AJAX POST。返回响应 JSON(失败返回 None)。

        ★ CSRF 令牌**必须从会话 jar 现取**,不能用 `xsrf` 参数(库里的 cookie 串)
        直接当头上值。2026-11-10 矩阵实测(空内容打端点、零副作用):
            X-XSRF-TOKEN = 库串里的 24 字  → 403 `invalid csrf token`
            X-XSRF-TOKEN = jar 里的那份     → 400 `内容不能为空`(过了 CSRF)
        同一份 cookie 串里解析出的 jar 值就与正则取到的不同,cffi 的 CookieJar
        按域分开存,PC 域认的是另一份。`xsrf` 参数降级为**兜底**:jar 里没有
        (第一次建会话)才用它。

        ★ 2026-11-18 补一次重试:任务 66(21:53)回 `missing csrf token` 而账号
        状态完全正常 —— 半小时后同号同 cookie 打同一端点,空内容探测回
        `400 微博内容不能为空`(**过了 CSRF**)。也就是说令牌是**会瞬时失效**的:
        会话缓存里的那份可能已被服务端轮换/过期,而 jar 不会自己知道。
        正确做法不是判账号有病,而是 **GET 一次 `weibo.com/` 让服务端重下发
        Set-Cookie,再从新 jar 取令牌重发一次**。浏览器也是这么自愈的。
        这条错误以前落到 `unknown`(见 `account_hub.ERROR_MAP`),等于把一次
        可自愈的令牌问题记到账号头上 —— 正是"一次事件 ≠ 永久状态"要防的事。
        """
        from app.infra.http import request_via, session_for

        def _once(token: str) -> dict | None:
            # ★ cookie 走会话的 CookieJar(不手工拼 Cookie 头):会响应 Set-Cookie,
            #   且复用长连接。XSRF 是 CSRF **头**,浏览器也单独发,仍要带
            r = request_via(ctx, "POST", url, cookie=ck, data=form, headers={
                "MWeibo-Pwa": "1",
                "X-XSRF-TOKEN": token,
                "Referer": referer,
            })
            try:
                return r.json()
            except Exception:  # noqa: BLE001 - 非 JSON = 服务端给了 HTML 页
                return None

        try:
            s = session_for(ctx, ck)
            data = _once(self._jar_xsrf(s) or xsrf)
            if self._csrf_failed(data):
                token = self._refresh_xsrf(ctx, ck) or xsrf
                data = _once(token)
            return data
        except Exception as exc:  # noqa: BLE001
            logger.warning("微博 %s 失败: %s", url, exc)
            return None

    @staticmethod
    def _csrf_failed(data: dict | None) -> bool:
        """响应是不是 CSRF 令牌问题(而不是内容/账号问题)。

        `missing csrf token` / `invalid csrf token` 都算。**只认这两个词**:
        内容为空(`微博内容不能为空`)与限流(`10022/10023`)是别的病,误判成
        CSRF 会白刷一次会话、还把真正的失败原因盖掉。
        """
        if not isinstance(data, dict):
            return False
        msg = str(data.get("message") or data.get("msg") or "").lower()
        return "csrf token" in msg

    def _refresh_xsrf(self, ctx, ck: str) -> str:
        """GET 一次首页让服务端重下发 `XSRF-TOKEN`,返回新 jar 里的令牌。

        走同一个 `session_for`(key 含 cookie 指纹)⇒ 复用**同一个** CookieJar,
        `Set-Cookie` 会落进那份 jar,后面的重发就能取到新值。
        失败一律返回空串(交给调用方用旧值兜底),**不许因此抛** —— 刷新令牌
        是补救动作,补救不了也不能把原请求的失败信息弄丢。
        """
        from app.infra.http import request_via, session_for

        try:
            request_via(ctx, "GET", "https://weibo.com/", cookie=ck, timeout=10)
            return self._jar_xsrf(session_for(ctx, ck))
        except Exception as exc:  # noqa: BLE001
            logger.warning("微博 XSRF 刷新失败(继续用旧令牌): %s", exc)
            return ""

    @staticmethod
    def _jar_xsrf(session) -> str:
        """从会话 cookie jar 里取 `XSRF-TOKEN`(PC 域写操作认这份)。

        取不到返回空串 —— 交给调用方回退,**不许拿别的键冒充**(jar 里那个
        `X-CSRF-TOKEN` 52 字看着更像令牌,实测过了是错的)。
        """
        try:
            val = session.cookies.get("XSRF-TOKEN") or ""
            return str(val)
        except Exception:  # noqa: BLE001 - 读 jar 失败只该退化成兜底,不该炸
            return ""

    def _to_result(self, r: dict, what: str, *, with_url: bool = True) -> PublishResult:
        """微博 AJAX 响应 → PublishResult。

        ★ 限流文案必须**原样带出去**:`AccountHub.from_error` 靠关键词映射
        rate_limited,"操作频繁"被吞掉的话,状态机永远学不到这个号被限流了。

        `with_url=False` 用于评论:评论返回的 id 是**评论 id**,不是微博 mid,
        拼成 `m.weibo.cn/status/<id>` 会得到一个不存在的地址(踩过:日志里
        看着像帖子链接,点开 404)。
        """
        if r.get("ok") == 1:
            data = r.get("data") or {}
            mid = str(data.get("id") or data.get("idstr") or "")
            url = ""
            if with_url and mid:
                url = f"https://m.weibo.cn/status/{mid}"
            return PublishResult(True, tid=mid, url=url)
        msg = str(r.get("msg") or r.get("message") or f"{what}失败")
        errno = r.get("errno") or r.get("retcode") or ""
        return PublishResult(False, error=f"{msg}(errno={errno})"[:200])

    def _cookie(self, account) -> str:
        from app.infra.credentials import credential_of

        return credential_of(account, "sub")
