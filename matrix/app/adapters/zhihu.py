# -*- coding: utf-8 -*-
"""知乎适配器 —— **协议采集 + Playwright 发布**(唯一还用浏览器的动作)。

## 为什么发布不走协议(第五轮审查 2026-10 调研结论)
知乎发布接口(`api/v4/questions/{id}/answers`)要 `x-zse-96` 签名头。
该签名能从 App 端 `libencrypt.so` 逆向(有开源实现),但它**绑死 App 版本** ——
知乎一更新加密算法,所有协议发布全挂,且失败没有稳定报错信号。
Playwright 里 JS 自己算签名,反而是一劳的那条路。
采集(`api/v4/search_v3`)和点赞/关注**不需要**签名,所以那些是全协议的。

发布相关方法在 M6 之前**未实现**,调用会抛 `NotImplementedError`
(宁可显式失败,也不静默返回"成功")。
"""
from __future__ import annotations

import random
import re
import time

from app.adapters.base import PlatformAdapter, PublishResult, WarmAction, register
from app.urls import zhihu_web_url
from vendor._compat import get_logger

logger = get_logger(__name__)

#: ★ 写文章入口。`zhuanlan.zhihu.com/write` —— 未登录会被踢到登录页,
#:   那种页面上所有编辑器选择器都命中不了 → 被如实报成"没找到编辑器 + 截图"。
_ZH_WRITE_URL = "https://zhuanlan.zhihu.com/write"
# ★★ 以下四组 **2026-10-18 用真号(#2 愚夫愚妇雨)校准过** —— 顺序即
# "用哪个":`first_hit` 取第一个命中的,所以**验证命中的排在最前面**。
# 后面几个是改版备胎(未验证)。改版后重跑:
#   python tools/browser_probe.py --platform zhihu --account N
#: 编辑器出现的**标志**(SPA 慢,先等它再找输入框)
_ZH_EDITOR_SELECTORS = (".PostEditor", "div[contenteditable='true']",
                        "textarea[placeholder*='标题']", ".WriteIndex-page")
_ZH_TITLE_SELECTORS = ("textarea[placeholder*='标题']",
                       ".WriteIndex-titleInput textarea",
                       "input[placeholder*='标题']")
#: 知乎正文编辑器是 Draft.js 的 **contenteditable div**,不是 textarea。
#: ★ `div[contenteditable='true']` 必须排在 `.public-DraftEditor-content`
#: 前面:后者在校准页上命中的是 `[input]`(隐藏输入桩),点它输入会打到
#: 错误的元素上 —— 两个候选都"命中",但只有前者是正文真身。
_ZH_BODY_SELECTORS = ("div[contenteditable='true']",
                      ".public-DraftEditor-content", ".PostEditor-content")
_ZH_SUBMIT_SELECTORS = ("button:has-text('发布')", ".WriteIndex-publishBtn",
                        "button.Button--primary:has-text('发布文章')",
                        "button:has-text('发布文章')")
_ZH_COMMENT_SELECTORS = (".CommentEditor div[contenteditable='true']",
                         "div[contenteditable='true']",
                         "textarea.CommentEditor-input")
_ZH_COMMENT_SUBMIT_SELECTORS = ("button:has-text('发布')",
                                ".CommentEditor-submitBtn",
                                "button:has-text('评论')")
#: 发布前浏览时长上下限(秒)。前人复盘 B 级实践:真实用户进知乎总是
#: 先刷 feed、点开一两个问题看看,然后才想起要写东西;"打开编辑器→
#: 立刻发布"是一条机器人直线行为。2~5 分钟把这条直线掰弯。
_ZH_PRE_BROWSE_MIN_S = 120
_ZH_PRE_BROWSE_MAX_S = 300
#: 点完发布到跳转 /p/{id} 的等待上限(知乎发文章要过审?不,首发即跳)
_ZH_POST_WAIT_S = 30
#: ★ 匿名读被确定性拒绝的出口(2026-11-19):`_follower_count` 用它做
#:   进程内熔断 —— 40353 `need_login`(unhuman 通道)打一次就够,
#:   重试只会替那条通道续期。存 proxy_url,`"local"` 表示没走代理。
#:   进程重启即清空:出口/账号换了要能自动恢复。
_ANON_BLOCKED: set[str] = set()
#: ★ 回答通道(2026-11-06):问题页上"写回答"入口。XCOMBOT 同款思路 +
#:   我们 2026-10-18 校准纪律(命中不了就诚实失败,绝不 force)。
#:   知乎问题页的写回答按钮也可能渲染成 `<a>`(未登录/新版),所以
#:   button/a 两路都备。
_ZH_ANSWER_BTN_SELECTORS = ("button:has-text('写回答')",
                            "a:has-text('写回答')",
                            "[aria-label*='写回答']",
                            "button:has-text('回答')")


@register
class ZhihuAdapter(PlatformAdapter):
    platform = "zhihu"

    def search(self, keywords: list[str], cookie: str = "",
               limit: int = 20, account=None, pages: int = 1,
               rn: int = 20) -> list[dict]:
        """`api/v4/search_v3`,**无需 x-zse 签名**,带 cookie 即可。

        ★ `pages` / `rn` 是为与基类签名一致而接受的:**知乎不翻页** ——
        vendor 的 `search_v3` 没有翻页参数,单次取 `limit` 条就是全部。
        这两个参数在知乎侧**不影响请求**,别以为传了 pages=3 就采三页
        (2026-10-18 真号采集才发现 harvester 一直在传 pages,而这里没接,
        直接 TypeError 崩 —— 说明知乎采集从头到尾没被真跑过)。
        要更多结果请加大 `limit`。

        ★ 出口前统一把 `origin_url` 归一成网页 URL
          (规则在 `app/urls.py`,db 迁移与这里共用同一份)。
        """
        from app.infra.http import request_via
        from vendor.zhihu_search import search

        ctx = self.ctx(account)

        # ★ 走 `request_via` 而不是让 vendor 裸 requests(2026-11-20):
        #   裸 requests 的 TLS 指纹是 Python 的,UA 写得再像 Chrome,JA3 也不像
        #   —— 采集 403 里有一部分就是这么来的。绑到会话上还顺带复用了
        #   该号的出口与连接池。vendor 不许 import app.*,所以以函数注入。
        def _fetch(method: str, url: str, **kw):
            return request_via(ctx, method, url, cookie=cookie, **kw)

        rows = search(keywords, cookie=cookie, limit=limit,
                      ua=ctx.ua, proxies=ctx.proxies, fetch=_fetch)
        for r in rows:
            if r.get("url"):
                r["url"] = zhihu_web_url(str(r["url"]))
        return rows

    # ---------------- 发布(M6,2026-10-18 接浏览器通道) ----------------

    def publish(self, account, title: str, body: str,
                target: str = "") -> PublishResult:
        """发布入口:target 空 → 专栏文章(纯协议);非空 → 回答(浏览器)。

        ★ 回答通道(2026-11-06 接入):target 是**问题 URL/问题 id/**
          回答 URL 三种之一 —— 前两种直接打开;第三种由知乎自己的重定向
          落到问题页(`/answer/{id}` → 302 `/question/{qid}/answer/{aid}`),
          浏览器 goto 天然跟随,不用我们预解析。
        ★ 为什么走浏览器(与贴吧同一结论,见开发文档第 8 节):
        `api/v4/articles` 要 `x-zse-96` 签名头,而它**绑死 App 版本** ——
        知乎一改算法协议发布全挂,且失败没有稳定报错信号。浏览器里 JS 自己
        算签名,参数由页面生成,我们只负责"像人一样操作"。
        ★ 2026-11-12 修订:上面那句**只对 www 域那条前端路由成立**。
        zhuanlan 域的旧路由 `PUT /api/articles/{id}/publish` 只要
        cookie + `x-xsrftoken`,已在「小满上岸笔记」上实跑通
        （state=published、articles_count 0→1）。文章走协议路,
        回答仍走浏览器(回答接口尚未打通)。

        ★ 选择器**需真号校准**(知乎前端改版必漂):
        `python tools/browser_probe.py --platform zhihu --account N`
        命中不了 → **诚实失败 + 截图**,绝不假成功。
        """
        tgt = (target or "").strip()
        if not self._cookie(account):
            return PublishResult(False, error="缺知乎 cookie", needs_human=True)

        # ★ 两个通道都先试纯协议(2026-11-12 双双打通):
        #   专栏文章走 zhuanlan 域三步链,回答走 www 域
        #   `POST /api/v4/questions/{qid}/answers`。
        #   返回 None 才落浏览器 —— 只有"这条路这次用不了"(导入失败/认不出
        #   问题 id)才回退,平台给出的否定答复**一律不回退**。
        via_proto = (self._answer_via_protocol(account, tgt, body) if tgt
                     else self._publish_via_protocol(account, title, body))
        if via_proto is not None:
            return via_proto

        try:
            from app.infra.browser import BrowserUnavailable, open_session
        except ImportError as exc:  # pragma: no cover
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)
        try:
            with open_session(account, platform="zhihu") as s:
                if tgt:
                    return self._answer_in(s, tgt, body)
                return self._publish_in(s, title, body)
        except BrowserUnavailable as exc:
            # ★ 环境问题不是账号的错 —— 不许记到账号头上(不喂熔断)
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)

    def _publish_via_protocol(self, account, title: str,
                              body: str) -> PublishResult | None:
        """专栏文章走纯协议(2026-11-12 打通)。

        链路/实证见 `tools/zhihu_draft.py` 模块注释。返回语义与贴吧一致:
          - `None` = 这条路**这次**用不了(导入失败/依赖缺失),交浏览器兜底
          - `PublishResult` = 平台给了明确答复,否定也是答复 —— 不再开浏览器
            把同一件事重做一遍(多留一次失败形态,还白等 40 秒)。

        ★ 归因必须分三类,混在一起就会罚错号:
          - `locked`(平台判罚"暂时被限制使用")→ needs_human,**换标题换正文
            都没用**,只能人去申诉/过验证;
          - `risk`(2015 风控墙)→ 出口/设备被判异常,不是内容问题;
          - `route-gone`(405/404)→ 接口改版,要改代码,别在账号上找原因。
        """
        try:
            from app.infra.tools_bridge import publish_sync
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎协议路不可用(导入),回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None

        try:
            res = publish_sync(account.id, title, body)
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎协议路异常,回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None

        if res.get("ok"):
            art_id = str(res.get("id") or "")
            logger.info("知乎文章发布成功(协议路) id=%s url=%s",
                        art_id, res.get("url", ""))
            return PublishResult(True, url=res.get("url", ""), tid=art_id)

        return self._proto_fail(res, "文章")

    def _answer_via_protocol(self, account, target: str,
                             body: str) -> PublishResult | None:
        """回答走纯协议（2026-11-12 打通）。

        链路：`POST https://www.zhihu.com/api/v4/questions/{qid}/answers`
        字段：`content` / `reshipment_settings=allowed` /
        **`comment_permission=all`** / `table_of_contents_enabled=false`。
        ★ 评论设置这里只认 `all`，传 `anyone` 直接 400「不支持的评论设置」——
          而文章那条链路的 `commentPermission` 恰恰是 `anyone`，两个域两套
          取值，别互相抄。
        ★ 这条**要** `x-zse-93` + `x-zse-96`（zhuanlan 域的文章路由不要）。

        返回语义与文章一致：
          - `None` = 这条路**这次**用不了（导入失败 / 认不出问题 id）→ 交浏览器
          - `PublishResult` = 平台给了明确答复，否定也不回退
        """
        try:
            from app.infra.tools_bridge import answer_sync, parse_qid
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎回答协议路不可用(导入),回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None
        if not parse_qid(target):
            # 裸 `/answer/{aid}` 认不出 qid；浏览器 goto 会跟随 302 落到
            # `/question/{qid}/answer/{aid}`，让它去解析。
            logger.info("回答目标认不出 qid,走浏览器: %s", target[:80])
            return None

        try:
            res = answer_sync(account.id, target, body)
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎回答协议路异常,回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None

        if res.get("ok"):
            aid = str(res.get("id") or "")
            logger.info("知乎回答发布成功(协议路) aid=%s url=%s",
                        aid, res.get("url", ""))
            return PublishResult(True, url=res.get("url", ""), tid=aid)

        if (res.get("reason") or "") == "duplicate":
            # 已经答过 → 这个目标位对这条号用完了。**不是故障，不罚账号，
            # 也不重试**（再发还是同一句"已回答过"）。前缀让 publisher
            # 只记 target 退避。
            err = (res.get("error") or "").strip()
            logger.info("知乎回答跳过:该问题已答过 %s", err[:160])
            return PublishResult(False, needs_human=False,
                                 error=f"target-used: 该问题已答过 {err}"[:240])
        return self._proto_fail(res, "回答")

    def _proto_fail(self, res: dict, what: str) -> PublishResult:
        """协议失败 → `PublishResult`。文章/回答共用同一套归因。

        三类必须分开，混在一起就会罚错号：
          - `net` / `env:` 前缀 = 出口瞬断，不罚账号，也别开浏览器
            （同样是网络问题，浏览器只会败得更久、多留一次失败形态）；
          - `locked` = 平台判罚「暂时被限制使用」。**文案必须让
            `AccountHub.ERROR_MAP` 认得出这四个字** —— 原始响应是 HTTP 403，
            不把关键词顶到前面会被 "403" 抢走判成 expired，冷完一轮又发，
            永远撞同一堵墙（2026-11-12 实证）；
          - `target` = 目标位本身不合法（认不出问题 id），要改的是数据不是号。
        """
        reason = res.get("reason") or "unknown"
        err = (res.get("error") or "").strip()
        logger.warning("知乎%s协议路被拒绝 reason=%s %s", what, reason, err[:200])
        if reason == "rate_limited":
            # ★ 限流：草稿已保留（publish_sync 不删），窗口过了用原稿提升。
            #   ★ 必须让文案含"频率过高"——AccountHub.ERROR_MAP 据此判
            #     rate_limited（不是 expired/LOST），滚动 24h 窗口没到不重试。
            #   草稿 id 落到日志 + 错误串，运营可用 `tools/zhihu_draft.py
            #   --account N --publish <draft_id>` 原地提升，不换标题重发。
            draft_id = str(res.get("draft_id") or "")
            msg = f"知乎限流(频率过高,24h窗口未到),草稿已留 {draft_id}: {err}"[:240]
            if draft_id:
                logger.info("知乎限流草稿待恢复 draft_id=%s（窗口后 --publish 提升原稿）",
                            draft_id)
            return PublishResult(False, needs_human=True, error=msg)
        if reason == "net":
            return PublishResult(False, needs_human=False,
                                 error=f"env:知乎协议路网络异常 {err}"[:240])
        if reason == "locked":
            return PublishResult(False, needs_human=True,
                                 error=f"账号被平台限制使用: {err}"[:240])
        if reason == "target":
            return PublishResult(False, needs_human=True,
                                 error=f"target-base: {err}"[:240])
        return PublishResult(False, needs_human=bool(res.get("needs_human")),
                             error=f"协议拒绝({reason}) {err}"[:240])

    def _click_publish_js(self, s) -> str:
        """JS 精确点击『发布』按钮,返回被点按钮的 tag.class(空串=没点到)。

        ★ 精确点击(2026-11-04 实证修正):`button:has-text('发布')` 是
          **子串匹配**,页面里"发布设置"等元素会让 Playwright 点到错误
          目标 —— 点击"成功"实际什么都没发生,文章全躺草稿箱。
          改 JS 直点:精确文本『发布』+ 可见 + 未禁用 + 取最靠右下角的
          (发布按钮固定在右下角),2026-11-04 diag2 实测一发命中。
          文章/回答两个通道共用(回答编辑器的发布按钮同款形态)。
        ★ 候选扩大(2026-11-09 首航复盘):2026-11-08 晚 #36 截图实证
          点首次「发布」后「发布设置」面板展开,但二次点击 30s **零命中**
          (无日志无异常)—— 候选只查 `<button>` 可能漏掉面板里以
          `[role=button]`/`a.Button` 渲染的确认钮,或按钮带 aria-disabled。
          现候选 = button + [role=button] + a.Button,禁用判断同时看
          disabled 属性 / aria-disabled / disabled attr。
        """
        js = """() => {
          const els = [...document.querySelectorAll('button,[role=button],a.Button')]
            .filter(b => (b.textContent || '').trim() === '发布')
            .filter(b => { const r = b.getBoundingClientRect();
                           return r.width > 0 && r.height > 0; })
            .filter(b => !(b.disabled
                           || b.getAttribute('aria-disabled') === 'true'
                           || b.getAttribute('disabled') !== null));
          if (!els.length) return '';
          els.sort((a, b) => {
            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
            return (rb.x + rb.y) - (ra.x + ra.y);
          });
          const b = els[0];
          b.click();
          return b.tagName + '.' + b.className;
        }"""
        try:
            return s.page.evaluate(js) or ""
        except Exception as exc:  # noqa: BLE001
            logger.warning("JS 点击发布失败:%s", exc)
            return ""

    @staticmethod
    def _topic_keyword(title: str, body: str) -> str:
        """从标题/正文前段猜一个话题词。命中精度不重要 —— 重点是
        「发文章挑个话题」这个真人行为形状本身。"""
        text = f"{title} {body[:300]}"
        if any(k in text for k in ("片源", "4K", "画质", "电影", "剧")):
            return "电影"
        if "考研" in text:
            return "考研"
        if any(k in text for k in ("小说", "书单", "完结")):
            return "小说"
        if any(k in text for k in ("设计", "素材", "笔刷", "模板")):
            return "设计"
        return "资源"

    def _try_add_topic(self, s, keyword: str) -> None:
        """best-effort 给文章补一个话题。任何一步失手直接放弃 ——
        这是伪装/解锁动作,不是发布链路的必要环节。"""
        try:
            btn = s.page.locator(
                "button:has-text('添加话题'), "
                "[role='button']:has-text('添加话题')")
            if btn.count() == 0:
                logger.info("话题入口没命中(不影响发布)")
                return
            btn.first.click(timeout=4000)
            s.human_pause(0.8, 1.5)
            box = s.page.locator(
                "input[placeholder*='话题'], input[placeholder*='搜索']")
            if box.count() == 0:
                logger.info("话题输入框没命中(不影响发布)")
                return
            box.first.click(timeout=3000)
            s.page.keyboard.type(keyword, delay=random.randint(90, 180))
            s.human_pause(1.0, 2.0)      # 等候选浮层出来
            s.page.keyboard.press("ArrowDown")
            s.human_pause(0.2, 0.5)
            s.page.keyboard.press("Enter")
            s.human_pause(0.5, 1.0)
            logger.info("已补文章话题:%s", keyword)
        except Exception as exc:  # noqa: BLE001
            logger.info("补话题跳过(不影响发布):%s", exc.__class__.__name__)

    def _answer_in(self, s, target: str, body: str) -> PublishResult:
        """浏览器里走完一次"进问题页 → 读题 → 写回答 → 发布"(2026-11-06)。

        ★ 为什么回答值得单独一条通道:知乎回答的流量入口权重远高于专栏
          (同行采样 70 条里回答型是第二内容形态);且回答挂在别人问题下,
          天然自带"参与讨论"的真人信号,比自起标题的专栏更不像广告位。
        ★ 正文无标题:回答编辑器没有标题框,`title` 参数在此通道不使用。
        ★ 成功判据:URL 从问题页跳到 `/question/{qid}/answer/{新aid}` ——
          编辑器**不打草稿**(与专栏不同),但 URL 里可能有别人的 aid
          (target 是回答 URL 时),必须要求 aid 与进页时**不同**。
        """
        from app.infra.browser import first_hit

        # ── target 归一:问题 id / 问题 URL / 回答 URL 三种
        tgt = (target or "").strip()
        if re.fullmatch(r"\d{6,15}", tgt):
            url = f"https://www.zhihu.com/question/{tgt}"
        elif tgt.startswith("http") and "zhihu.com" in tgt:
            url = tgt.split("?")[0]
        else:
            # 不认识的形状绝不猜(第 7 轮纪律):猜错=把内容发到 404
            return PublishResult(False, needs_human=True,
                                 error=f"知乎回答 target 形状不认识:"
                                       f"{tgt[:80]}")
        s.move_mouse()
        s.human_pause(0.8, 2.0)
        # ── 发布前置探针(与专栏同款):首页挂横幅就别发,不白写还加重判罚
        if s.goto("https://www.zhihu.com/"):
            s.human_pause(2.0, 3.5)
            hit = s.page.evaluate(
                "() => ['请进行安全验证','异常行为','反作弊','限制使用']"
                ".some(k => document.body.innerText.includes(k))")
            if hit:
                shot = s.screenshot("precheck-banner")
                return PublishResult(False, needs_human=True,
                                     error=f"发布前置探针:首页挂着风控横幅"
                                           f"(安全验证),标记未消退,不发"
                                           f"(截图 {shot})")
            # 行为序列:探针阴性后直接进问题页 —— "看问题→写回答"本身就是
            # 真人动线,无需再逛 feed(专栏才需要先逛再写)。
        if not s.goto(url):
            return PublishResult(False, error="打不开问题页", needs_human=True)
        s.human_pause(2.5, 4.5)          # 问题页也是 SPA
        u = s.page.url or ""
        qm = re.search(r"/question/(\d+)", u)
        if not qm:
            shot = s.screenshot("no-question")
            return PublishResult(False, needs_human=True,
                                 error=f"没落到问题页(404/被重定向;"
                                       f"截图 {shot})")
        qid = qm.group(1)
        am = re.search(r"/answer/(\d+)", u)
        aid_before = am.group(1) if am else ""
        # ── 问题页横幅探针(2026-11-08 校准):风控横幅**只在问题页出现**
        #    (首页探针阴性≠问题页可写)。挂着横幅时点"写回答"编辑器会
        #    静默不挂载(AnswerFormPortalContainer vis=false,无弹窗无报错),
        #    白烧一发还被误判成"选择器漂移"。
        if s.page.evaluate(
                "() => ['请进行安全验证','异常行为','反作弊','限制使用']"
                ".some(k => document.body.innerText.includes(k))"):
            shot = s.screenshot("question-banner")
            return PublishResult(False, needs_human=True,
                                 error=f"发布前置探针:问题页挂着风控横幅"
                                       f"(安全验证),标记未消退,不发"
                                       f"(截图 {shot})")
        # ── 像人一样把问题读一遍再答(滚 1~3 屏 + 停留)
        for _ in range(random.randint(1, 3)):
            s.page.mouse.wheel(0, random.randint(400, 900))
            s.human_pause(3.0, 7.0)
        s.move_mouse()
        # ── 点"写回答"
        btn = first_hit(s, _ZH_ANSWER_BTN_SELECTORS, timeout=8000)
        if not btn:
            shot = s.screenshot("no-answer-btn")
            return PublishResult(False, needs_human=True,
                                 error=f"没找到'写回答'入口(问题可能已关闭"
                                       f"/仅邀请;截图 {shot})")
        try:
            # 页面上可能有**两个**写回答按钮(2026-11-08 实测):顶栏
            # AppHeader 一个会被 header 拦截 pointer events(点了白点,
            # 超时误报"点不进去"),问题卡片里一个才是真入口 —— 取
            # DOM 里靠后的那个。另:按钮文本含零宽字符 U+200B,JS 精确
            # 文本匹配会落空,:has-text 子串匹配不受影响。
            _loc = s.page.locator(btn)
            _n = max(_loc.count(), 1)
            (_loc.nth(_n - 1) if _n > 1 else _loc.first).click(timeout=8_000)
        except Exception as exc:  # noqa: BLE001
            shot = s.screenshot("answer-btn-fail")
            return PublishResult(False, needs_human=True,
                                 error=f"写回答按钮点不进去:{exc}"
                                       f"(截图 {shot})")
        s.human_pause(1.5, 3.0)          # 编辑器弹出需要时间
        # ── 正文走**粘贴通道**(与专栏同一纪律,见 _publish_in 注)
        bsel = first_hit(s, _ZH_BODY_SELECTORS)
        if not bsel:
            shot = s.screenshot("no-answer-editor")
            return PublishResult(False, needs_human=True,
                                 error=f"没找到回答编辑器(可能未登录/选择器"
                                       f"需校准;截图 {shot})")
        try:
            s.page.click(bsel, timeout=10_000)
        except Exception as exc:  # noqa: BLE001
            shot = s.screenshot("answer-editor-fail")
            return PublishResult(False, needs_human=True,
                                 error=f"回答编辑器点不进去:{exc}"
                                       f"(截图 {shot})")
        s.human_pause(0.3, 0.8)
        if not s.human_paste(body):
            shot = s.screenshot("answer-paste-fail")
            return PublishResult(False, needs_human=True,
                                 error=f"回答正文写入失败(截图 {shot})")
        s.move_mouse()
        s.human_pause(1.5, 3.0)          # 人写完会停一下再点发布
        clicked_cls = self._click_publish_js(s)
        if not clicked_cls:
            shot = s.screenshot("no-clickable-publish")
            return PublishResult(False, needs_human=True,
                                 error=f"没有可点的发布按钮(截图 {shot})")
        # ── 等跳转:/question/{qid}/answer/{新aid}(aid 必须与进页时不同)
        import time as _t

        end = _t.time() + _ZH_POST_WAIT_S
        while _t.time() < end:
            try:
                u = s.page.url or ""
            except Exception:  # noqa: BLE001
                u = ""
            m = re.search(rf"/question/{qid}/answer/(\d+)", u)
            if m and m.group(1) != aid_before and "/edit" not in u:
                # ★ 发布后停留(与专栏同款):发完瞬间关页面=机器人时序
                try:
                    s.human_pause(3.0, 8.0)
                    s.move_mouse()
                    for _ in range(random.randint(1, 3)):
                        s.page.mouse.wheel(0, random.randint(300, 900))
                        s.human_pause(0.8, 2.5)
                except Exception:  # noqa: BLE001 - 伪装动作,失败不值钱
                    pass
                return PublishResult(True, url=u)
            s.human_pause(0.8, 1.5)
        # 超时:先探横幅(墙 = need_verify,不是未知失败),再如实报
        try:
            banner = s.page.evaluate(
                "() => (document.body.innerText || '').includes('安全验证') "
                "|| (document.body.innerText || '').includes('行为异常')")
        except Exception:  # noqa: BLE001
            banner = False
        shot = s.screenshot("answer-timeout")
        if banner:
            return PublishResult(False, needs_human=True,
                                 error=f"知乎风控:回答被安全验证墙拦下"
                                       f"(需人完成一次验证;截图 {shot})")
        return PublishResult(False, needs_human=True,
                             error=f"发布后没等到回答页(仍停在编辑器,"
                                   f"大概率没发出去;截图 {shot})")

    def _pre_publish_browse(self, s) -> None:
        """★ 发布前先逛一会儿(2026-11-06,前人失败复盘的 B 级实践)。

        为什么:风控判的是**行为序列**不是单点动作。"会话建立→直达
        编辑器→写→发"是一条 3 分钟走完的机器人直线;真人进知乎总是
        先刷推荐流、点开一两条内容读读,然后才想起要写东西。发布前
        浏览把序列掰弯,而且这些浏览本身还是真实的账号活跃(PV)。

        纪律:
        - 全程 try/except 兜底 —— 这是伪装动作,失败了发布照常,
          绝不让"逛"把"发"炸掉(与发布后停留同一纪律);
        - 不点赞不关注(写接口要 x-zse-96 签名,裸打必失败,而且
          发布日的写操作额度要省着用);
        - 时间盒 2~5 分钟,随机提前收工(35% 概率刷两下就去写)。
        """
        import time as _t

        started = _t.time()
        deadline = started + random.uniform(_ZH_PRE_BROWSE_MIN_S,
                                            _ZH_PRE_BROWSE_MAX_S)
        try:
            # 1) 首页推荐流慢滚:真人刷 feed 的节奏是滚一下→读一会儿;
            #    18% 概率回滚一点(behavior.py 实证:滚动天然双向,
            #    "只往下滚"本身也是机器特征)
            while _t.time() < deadline:
                s.move_mouse()
                dy = random.randint(350, 1000)
                if random.random() < 0.18:
                    dy = -random.randint(120, 320)   # 回看上一条
                s.page.mouse.wheel(0, dy)
                s.human_pause(15, 40)
                if random.random() < 0.35:
                    break                     # 有人刷两下就去写了
            # 2) 一半概率点开 feed 里的一条内容读一读(滚 2~5 屏)
            if (random.random() < 0.6 and s.page.url
                    and "zhihu.com" in (s.page.url or "")):
                hrefs = s.page.evaluate(
                    "() => [...document.querySelectorAll('a[href]')]"
                    ".map(a => a.href)"
                    ".filter(h => /\\/?(question\\/\\d+|p\\/\\d+)([/?#]|$)/.test(h))"
                    ".slice(0, 40)")
                if hrefs:
                    url = random.choice(hrefs).split("?")[0]
                    if s.goto(url):
                        s.human_pause(8, 20)   # 进页先愣一会儿(加载+扫标题)
                        while _t.time() < deadline:
                            s.page.mouse.wheel(0, random.randint(400, 900))
                            s.human_pause(10, 25)
            logger.info("发布前浏览完成(%.0fs),进编辑器",
                        _t.time() - started)
        except Exception as exc:  # noqa: BLE001 - 伪装动作,失败不值钱
            logger.info("发布前浏览中断(不影响发布):%s",
                        type(exc).__name__)

    def _publish_in(self, s, title: str, body: str) -> PublishResult:
        """浏览器里走完一次"写文章 → 发布"。每步命中不了都带截图失败。"""
        from app.infra.browser import first_hit

        s.move_mouse()
        s.human_pause(0.8, 2.0)
        # ★ 发布前置探针(2026-11-06 风控复盘):先去首页看有没有风控横幅
        #   ——挂着横幅就不进编辑器,不发不撞。写完文章才发现被拦 = 白写
        #   之外还多付一次"发布动作"的判罚权重(失败尝试会续期标记)。
        #   注意横幅是间歇性渲染:探针阴性≠安全,阳性=绝对别发。
        if s.goto("https://www.zhihu.com/"):
            s.human_pause(2.0, 3.5)
            hit = s.page.evaluate(
                "() => ['请进行安全验证','异常行为','反作弊','限制使用']"
                ".some(k => document.body.innerText.includes(k))")
            if hit:
                shot = s.screenshot("precheck-banner")
                return PublishResult(False, needs_human=True,
                                     error=f"发布前置探针:首页挂着风控横幅"
                                           f"(安全验证),标记未消退,不发"
                                           f"(截图 {shot})")
            # ★ 探针阴性 → 先逛一会儿再进编辑器(行为序列伪装)
            self._pre_publish_browse(s)
        # ★ 不猜"直达 URL":`zhuanlan.zhihu.com/write` 是**写文章**入口,
        #   未登录会被踢到登录页 —— 那种页面里所有选择器都命中不了,
        #   会被下面如实报成"没找到编辑器 + 截图",而不是假成功。
        if not s.goto(_ZH_WRITE_URL):
            return PublishResult(False, error="打不开写文章页", needs_human=True)
        s.human_pause(2.0, 4.0)          # 编辑器是 SPA,比静态页慢
        if not first_hit(s, _ZH_EDITOR_SELECTORS, timeout=10000):
            shot = s.screenshot("no-editor")
            return PublishResult(False, needs_human=True,
                                 error=f"没找到文章编辑器(可能未登录/选择器需校准,"
                                       f"截图 {shot})")
        # ★ 先取选择器再输入:拿不到就别拿空串去 wait(白等一个超时)
        tsel = first_hit(s, _ZH_TITLE_SELECTORS)
        if title and (not tsel or not s.human_type(tsel, title)):
            shot = s.screenshot("no-title")
            return PublishResult(False, needs_human=True,
                                 error=f"填不进标题(截图 {shot})")
        s.human_pause(0.5, 1.2)
        bsel = first_hit(s, _ZH_BODY_SELECTORS)
        # ★ 正文走**粘贴通道**(2026-11-05 风控复盘):掘金「无人值守AI
        #   内容矩阵」实战结论 —— 知乎对长文逐字键入的密集键盘事件流
        #   最敏感(fill/type 都撞过墙,风控提示从接口返回里看到);
        #   `keyboard.insert_text` 走粘贴通道,事件序列接近真人"从别处
        #   拷来贴上"。标题短仍走 human_type(分块打字,行为自洽)。
        if not bsel:
            shot = s.screenshot("no-body")
            return PublishResult(False, needs_human=True,
                                 error=f"填不进正文(没找到编辑器,"
                                       f"截图 {shot})")
        try:
            s.page.click(bsel, timeout=10_000)
        except Exception as exc:  # noqa: BLE001
            shot = s.screenshot("no-body")
            return PublishResult(False, needs_human=True,
                                 error=f"正文编辑器点不进去:{exc}"
                                       f"(截图 {shot})")
        s.human_pause(0.3, 0.8)
        if not s.human_paste(body):
            shot = s.screenshot("no-body")
            return PublishResult(False, needs_human=True,
                                 error=f"正文写入失败(截图 {shot})")
        s.move_mouse()
        s.human_pause(1.5, 3.0)          # 人写完会停一下再点发布
        # ★ 发布前补一个话题(2026-11-09 首航复盘):#36 截图实证「文章
        #   话题」空着 —— 真人发文章几乎都会挑个话题;若发布确认钮因
        #   缺话题禁用,这一步顺手解锁。选择器未严格校准 → best-effort,
        #   失败绝不阻塞发布(与发布前浏览同一纪律)。
        self._try_add_topic(s, self._topic_keyword(title, body))

        btn = first_hit(s, _ZH_SUBMIT_SELECTORS)
        if not btn:
            shot = s.screenshot("no-submit")
            return PublishResult(False, needs_human=True,
                                 error=f"没找到发布按钮(截图 {shot})")
        # ★ 精确点击(2026-11-04 实证修正):`button:has-text('发布')` 是
        #   **子串匹配**,页面里"发布设置"等元素会让 Playwright 点到错误
        #   目标 —— 点击"成功"实际什么都没发生,文章全躺草稿箱。
        #   改 JS 直点:精确文本『发布』+ 可见 + 未禁用 + 取最靠右下角的
        #   (发布按钮固定在右下角),2026-11-04 diag2 实测一发命中。
        # ★ 精确点击走公共方法 `_click_publish_js`(文章/回答共用同一份
        #   JS,2026-11-06 公共化时原样搬运,逻辑未动)
        clicked_cls = self._click_publish_js(s)
        if not clicked_cls:
            shot = s.screenshot("no-clickable-publish")
            return PublishResult(False, needs_human=True,
                                 error=f"没有可点的发布按钮(截图 {shot})")
        # ★ 限流 toast 抓取(2026-11-09 情报落地):知乎超配额的反馈**极安静**
        #   —— 一行小字「近期发布频率过高,请24小时后重试」只闪 1~2 秒
        #   (2026-10 多平台自动化实操复盘:作者连败四次,前三次都误判成
        #   别的原因)。且知乎配额是**滚动 24h 窗口**,不是自然日重置
        #   (「晚上十点发了一篇,第二天早上发还是失败,得等到晚上十点之后」)。
        #   点完立刻抓 1.5 秒,命中直接报限流(ERROR_MAP 映射 rate_limited),
        #   不再干等 30s 还把状态打成 unknown —— unknown 会让号白洗一遍。
        toast = ""
        try:
            for _ in range(3):
                toast = s.page.evaluate(
                    "() => ['频率过高','操作频繁','请24小时后重试','发布太频繁']"
                    ".filter(k => document.body.innerText.includes(k)).join('|')")
                if toast:
                    break
                s.human_pause(0.4, 0.7)
        except Exception:  # noqa: BLE001 - 抓不到就按原流程等结果
            toast = ""
        if toast:
            shot = s.screenshot("rate-limited")
            return PublishResult(False, needs_human=True,
                                 error=f"知乎限流:近期发布频率过高({toast}),"
                                       f"滚动 24h 窗口未到(截图 {shot})")
        # ★ 成功判据(2026-11-04 假成功事故修正,证据:账号#2 文章数=0、
        #   草稿箱=5):知乎编辑器**打字过程中**就自动存草稿,URL 变成
        #   `/p/{id}/edit` —— 旧判据 `/p/(\d+)` 子串匹配在编辑器页直接
        #   命中,"发布成功"其实全躺草稿箱。成功必须同时满足:
        #   URL 有 /p/{id} 且**不在** /edit 页。等待期间顺手点掉发布
        #   确认弹窗(新版点"发布"后可能弹话题/声明确认框)。
        import time as _t

        end = _t.time() + _ZH_POST_WAIT_S
        start = _t.time()
        clicked_dialog = False
        last_reclick = 0.0
        wall_ext = False          # 墙已出现、等待已延长
        last_wall_check = 0.0
        diag_done = False         # 发布等待诊断只跑一次
        diag_summary = ""         # 失败时附进错误串,给下次校准当证据
        while _t.time() < end:
            try:
                u = s.page.url or ""
            except Exception:  # noqa: BLE001
                u = ""
            # ⚠️ 别用 (?!/edit) 前瞻:\d+ 会**回溯少吞一位数字**绕过它
            #   (/p/123/edit 匹配成 /p/12 +"3/edit")—— 2026-11-04 实证。
            #   先子串命中再显式排除 /edit,简单且不会被骗。
            m = re.search(r"/p/(\d+)", u)
            if m and "/edit" not in u:
                # ★ 发布后停留(2026-11-05 风控复盘):真人发完会看一眼自己
                #   的文章;发完瞬间关页面 = 机器人时序(Gmeek #325 实录:
                #   风控判的是行为序列,不看主观意图)。停 3~8s + 随机
                #   滚两屏 + 鼠标游走,再回结果。失败不影响发布结论。
                try:
                    s.human_pause(3.0, 8.0)
                    s.move_mouse()
                    for _ in range(random.randint(1, 3)):
                        s.page.mouse.wheel(0, random.randint(300, 900))
                        s.human_pause(0.8, 2.5)
                except Exception:  # noqa: BLE001 - 纯伪装动作,失败不值钱
                    pass
                return PublishResult(True, url=u.split("?")[0], tid=m.group(1))
            if not clicked_dialog:
                # 发布确认弹窗:确认按钮在 Modal 容器里,点一次
                try:
                    dlg = s.page.locator(
                        ".Modal button:has-text('发布'), "
                        ".Modal button:has-text('确认'), "
                        "[role='dialog'] button:has-text('发布')")
                    if dlg.count() > 0:
                        dlg.first.click(force=True, timeout=3000)
                        clicked_dialog = True
                        logger.info("点掉了发布确认弹窗")
                except Exception:  # noqa: BLE001
                    pass
            # ★ 两段式发布(2026-11-05 夜间截图实证):点「发布」后新版知乎
            #   展开**「发布设置」抽屉**(封面/投稿至问题/创作声明/内容来源),
            #   ⚠️ 决策(2026-11-09 用户):**不动「创作声明」** —— 保持平台
            #   默认(不标注 AI 辅助创作),所以这里不发任何点它/选它的动作。
            #   若哪天要合规标注,只在这一处加勾选,别散落到别处。
            #   不导航 —— 必须再点一次右下角的「发布」才真正提交。3 秒后没
            #   跳转就每 2.5s 重发一次精确点击(按钮提交中会 disabled,JS 已
            #   过滤,不会双发);页面一旦跳走,JS 找不到按钮自然空转。
            now = _t.time()
            if now - last_reclick > 2.5 and now - start > 3:
                # ★ 2026-11-09 真凶修复:这里原来引用模块常量
                #   `_js_click_publish` —— 11-06 把 JS 公共化进
                #   _click_publish_js 方法时忘了同步这里,NameError 被
                #   except Exception 吞掉 → 二次确认**从未执行过**,
                #   #36 点首发开设置面板后干等 30s 失败(#36 截图实证)。
                #   改走方法,与首次点击同一份(已扩大的)JS。
                if self._click_publish_js(s):
                    logger.info("两段式发布:二次确认点击(发布设置抽屉)")
                    last_reclick = now
            # ★ 发布等待诊断(2026-11-09 首航复盘):#36 那次二次点击 30s
            #   零命中且无任何日志,事后只有一张静态截图,「按钮为什么点
            #   不到」全靠猜。10s 还没跳转就把页面上所有含『发布』的可点
            #   元素(tag/类/禁用态/坐标)dump 一份 —— 记日志 + 附错误串,
            #   下次再失败自带答案,不再盲猜选择器。
            if not diag_done and now - start > 10:
                diag_done = True
                try:
                    diag_summary = s.page.evaluate("""() => {
                      const out = [];
                      for (const b of document.querySelectorAll(
                              'button,[role=button],a.Button')) {
                        const t = (b.textContent || '').trim();
                        if (!t || !t.includes('发布') || t.length > 10) continue;
                        const r = b.getBoundingClientRect();
                        out.push(`${b.tagName}|${String(b.className).slice(0,50)}`
                                 + `|${t}|dis=${!!(b.disabled`
                                 + `|| b.getAttribute('aria-disabled')==='true'`
                                 + `|| b.getAttribute('disabled')!==null)}`
                                 + `|vis=${r.width > 0 && r.height > 0}`
                                 + `|xy=${Math.round(r.x)},${Math.round(r.y)}`);
                      }
                      return out.join(' ;; ') || 'NO-CANDIDATE';
                    }""")
                    logger.info("发布等待诊断(10s 未跳转):%s", diag_summary)
                except Exception:  # noqa: BLE001 - 诊断失败不影响主流程
                    pass
            # ★ 风控墙内等待(2026-11-06):墙出现 = 知乎要求**人**完成一次
            #   安全验证(滑块等)。原逻辑 30s 判死 + 截图报 need_verify,
            #   人在现场时根本来不及解滑块。现在检测到墙就把等待延长 240s
            #   —— 人解完滑块后,下面每 2.5s 的二次点击会把发布真正提交,
            #   文章照样发出去(验证+发布一气呵成)。没人在场也只是失败得
            #   慢 3 分半,无副作用。
            noww = _t.time()
            if not wall_ext and noww - last_wall_check > 5:
                last_wall_check = noww
                try:
                    wall = s.page.evaluate(
                        "() => (document.body.innerText || '').includes('安全验证') "
                        "|| (document.body.innerText || '').includes('行为异常')")
                except Exception:  # noqa: BLE001 - 探测失败按没墙处理
                    wall = False
                if wall:
                    wall_ext = True
                    end = noww + 240
                    logger.info("知乎风控墙出现:等待延长至 240s,等人完成安全验证")
            # ★ 等待段兜底(2026-11-06):人在场解滑块时若把窗口/浏览器
            #   关了,human_pause 会抛 TargetClosedError 一路炸穿 publish,
            #   任务标 failed —— 但此刻发布点击已发生,真实结果未知。
            #   必须降级成 needs_human(不罚账号、等人确认),不能炸。
            try:
                s.human_pause(0.8, 1.5)
            except Exception as exc:  # noqa: BLE001
                return PublishResult(
                    False, needs_human=True,
                    error=f"发布等待中页面/浏览器被关闭"
                          f"({exc.__class__.__name__}),结果未知,"
                          f"需人工到知乎后台确认是否已发出")
        try:
            shot = s.screenshot("post-result")
        except Exception:  # noqa: BLE001 - 浏览器已关,截图拿不到就算了
            shot = "已丢失(浏览器已关闭)"
        # ★ 风控墙识别(2026-11-05 两次实测截图实证):知乎对同号短间隔
        #   连发改版加了验证墙 —— 点发布后弹红条「你的弱网络环境或行为
        #   异常，请进行安全验证」,文章永远发不出去。以前错误串不带
        #   "验证"关键词,account_hub.from_error 判成 unknown(5 分钟
        #   冷却)→ 号继续拿头撞墙,每 5 分钟烧一次发布+截图。
        #   现在显式探页面横幅,错误串带"安全验证" → 映射 need_verify
        #   (12h 冷却 + 人重新登录),把"等"这件事交给状态机。
        try:
            banner = s.page.evaluate(
                "() => (document.body.innerText || '').includes('安全验证') "
                "|| (document.body.innerText || '').includes('行为异常')")
        except Exception:  # noqa: BLE001 - 探测失败就按原样报
            banner = False
        if banner:
            return PublishResult(False, needs_human=True,
                                 error=f"知乎风控:发布被安全验证墙拦下"
                                       f"(行为异常,需人完成一次验证;"
                                       f"截图 {shot})")
        return PublishResult(False, needs_human=True,
                             error=f"发布后没等到文章页(仍停在编辑器,"
                                   f"大概率没发出去;截图 {shot})"
                                   + (f";诊断:{diag_summary[:300]}"
                                      if diag_summary else ""))

    def _comment_via_protocol(self, account, aid: str, text: str,
                              url_hint: str) -> PublishResult | None:
        """评论走纯协议(`comment_v5`)。返回语义与 `_publish_via_protocol` 一致:
          - `None` = 这条路**这次**用不了(导入失败/签名失效/路由改版),
            交浏览器兜底;
          - `PublishResult` = 平台给了明确答复,否定也是答复。

        ★ 归因分三类,混在一起会罚错号:
          - `risk`(风控墙)→ **必须转成 `env:`**。它表示出口/设备被判异常,
            不是账号的病;不改前缀的话 `auto_bump` 会走 `needs_human` 分支
            把帖子 `bump_count` 置 5 永久放弃 —— 帖子活着,却因为一次风控
            再也不能顶。
          - `net` → 同样 `env:`,且**不兜底浏览器**(浏览器只会败得更久,
            还多留一次失败形态)。
          - `locked`(限制使用)→ 交给 `_proto_fail`,让 ERROR_MAP 认得出。
        """
        try:
            from app.infra.tools_bridge import comment_sync
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎评论协议路不可用(导入),回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None

        h = (url_hint or "").strip()
        is_article = "zhuanlan.zhihu.com/p/" in h or f"/p/{aid}" in h
        kind = "article" if is_article else "answer"
        referer = h or "https://www.zhihu.com/"
        try:
            res = comment_sync(int(account.id), aid, text,
                               kind=kind, referer=referer)
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎评论协议路异常,回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None

        if res.get("ok"):
            logger.info("知乎评论成功(协议路) kind=%s comment_id=%s",
                        kind, res.get("id"))
            return PublishResult(True, url=referer, tid=str(res.get("id") or ""))

        reason = res.get("reason") or "unknown"
        err = (res.get("error") or "")[:200]
        logger.warning("知乎评论协议路被拒绝 reason=%s %s", reason, err)
        if reason == "net":
            return PublishResult(False, needs_human=False,
                                 error=f"env:知乎评论协议路网络异常 {err}"[:240])
        if reason == "risk":
            return PublishResult(False, needs_human=False,
                                 error=f"env:知乎风控(出口被判异常,等轮换) {err}"[:240])
        if reason in ("sig", "route-gone"):
            logger.warning("知乎评论协议路 %s,交浏览器兜底", reason)
            return None
        return self._proto_fail(res, "评论")

    @staticmethod
    def _hit_wall(s) -> bool:
        """页面是不是被知乎安全验证墙整页覆盖。

        ★ 独立成函数是因为它有两个调用点(找框前 / 填框失败后),而判据
          必须与 `publish()` 里那段横幅探测**同源** —— 两处各写一份正是
          2026-10-23 静默时段那个 bug 的形状。这里比 publish 多认两句:
          知乎对"网络环境异常"用的文案是「系统监测到您的网络环境存在异常」,
          不含"安全验证"四个字,只按 publish 的老判据会漏。
        """
        try:
            txt = s.page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:  # noqa: BLE001 - 探测失败按"没墙"处理,别拦正常流程
            return False
        return any(k in txt for k in (
            "安全验证", "行为异常", "网络环境存在异常", "系统监测到您"))

    def comment(self, account, tid: str, text: str,
                url_hint: str = "") -> PublishResult:
        """给回答/文章写评论(浏览器通道)。

        ★ `tid` 口径:回答 id 或专栏文章 id(与 `probe` 认的 `/answer/{id}`、
          `/p/{id}` 同源)。拼 URL 的规则在 `_comment_url`。

        ★ 选择器**完全未校准**(真号实证前一律 `needs_human=True`,不罚账号)。

        ★ 2026-11-14:**协议优先**。`comment_v5` 对回答和文章都收,只要
          `x-zse-96` 签名,不需要浏览器。而浏览器通道对知乎有一道独立的墙:
          出口 IP 被判「网络环境存在异常」时整页只剩「开始验证」,评论框
          根本不存在 —— 同一条出口上协议请求却 200(实测)。顶帖是高频动作,
          挂在最脆的一环上没有道理;浏览器只作兜底。
        """
        aid = (tid or "").strip()
        if not aid.isdigit():
            return PublishResult(False, needs_human=True,
                                 error=f"知乎评论需要数字 id,拿到 {tid!r}")
        proto = self._comment_via_protocol(account, aid, text, url_hint)
        if proto is not None:
            return proto
        if not self._cookie(account):
            return PublishResult(False, error="缺知乎 cookie", needs_human=True)
        try:
            from app.infra.browser import (BrowserUnavailable, first_hit,
                                              open_session)
        except ImportError as exc:  # pragma: no cover
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)
        url = self._comment_url(aid, account, url_hint)
        if not url:
            return PublishResult(False, needs_human=True,
                                 error=f"{tid!r} 既不是回答也不是文章(判别请求失败)")
        try:
            with open_session(account, platform="zhihu") as s:
                s.move_mouse()
                s.human_pause(0.8, 2.0)
                if not s.goto(url):
                    return PublishResult(False, error="打不开目标页",
                                         needs_human=True)
                s.human_pause(1.5, 3.0)
                # ★ 2026-11-14:验证墙必须**在找评论框之前**判掉。
                #   知乎对异常出口会把整页换成「系统监测到您的网络环境存在
                #   异常」+「开始验证」,页面上根本没有评论框。以前这里不认墙,
                #   `first_hit` 找不到框 → 报"选择器需校准" → auto_bump 走
                #   needs_human 分支把该帖 `bump_count` 置 5 **永久放弃**。
                #   实证:#16 截图 1114-100302 整页就是验证墙,不是选择器问题。
                #   环境问题不许算成工具的病,更不许拿帖子陪葬。
                if self._hit_wall(s):
                    shot = s.screenshot("zhihu-wall-comment")
                    return PublishResult(
                        False, needs_human=False,
                        error=f"env:知乎安全验证墙(出口被要求人机验证,"
                              f"账号与登录态均正常,等出口轮换;截图 {shot})")
                csel = first_hit(s, _ZH_COMMENT_SELECTORS, timeout=8000)
                if not csel or not s.human_type(csel, text):
                    shot = s.screenshot("no-comment-box")
                    # 填框过程中也可能被墙盖上(页面二次跳转)
                    if self._hit_wall(s):
                        return PublishResult(
                            False, needs_human=False,
                            error=f"env:知乎安全验证墙(填框时被覆盖;"
                                  f"截图 {shot})")
                    return PublishResult(False, needs_human=True,
                                         error=f"填不进评论框(选择器需校准,"
                                               f"截图 {shot})")
                s.human_pause(0.8, 2.0)
                btn = first_hit(s, _ZH_COMMENT_SUBMIT_SELECTORS)
                if not btn:
                    shot = s.screenshot("no-comment-submit")
                    return PublishResult(False, needs_human=True,
                                         error=f"没找到评论发布按钮(截图 {shot})")
                s.page.click(btn)
                s.human_pause(1.5, 3.0)
                return PublishResult(True, url=s.page.url, tid=aid)
        except BrowserUnavailable as exc:
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)
        except Exception as exc:  # noqa: BLE001 - 页面操作异常不算账号的错
            return PublishResult(False, needs_human=True,
                                 error=f"评论失败:{type(exc).__name__}:{exc}")

    # ---------------- 养号 ----------------

    def warm_catalog(self) -> dict[str, str]:
        """该平台**实际支持**的养号动作(Warmer 按它过滤动作池)。

        ★ "page"(翻页)2026-10-17 白天工单接入:`_page()` 翻回答评论第 2-3 页
        (`api/v4/answers/{id}/comments?offset=20|40`),公开 GET、无需
        x-zse 签名;tid 就是采集库 origin_url 末段的回答 id。

        ★ "search"(搜索)同日接入:复用采集用的 `vendor.zhihu_search.search`
        (`api/v4/search_v3`,无需 x-zse 签名),关键词来自画像领域(payload)。
        以前 catalog 广告它但适配器没有分支 = 100% 失败动作(第 7 轮摘掉),
        现在分支补上了才写回来。

        ★ "like"(点赞)**恢复**(2026-11-18 打通):历史全 0/8,一律 HTTP 500
        空响应体 —— 真因不是端点坏了,是**没签名**:`POST answers/{aid}/voters`
        是写接口,要 `x-zse-96`。补签名后实测 200 `success:true`
        (reaction_count 35→36)。判据改看 `success` 不看状态码(这套接口出错
        也回 200)。素材池本就是 `/answer/` 收窄的,与 page 同池。

        ★ "follow"(关注)**2026-11-19 恢复**(一个月前摘除的两个前提都已推翻):
        ① 资源字段:warmer 现在按平台把 `source_posts.author_uid` 放进
           `action.target`,与微博同一条路(`pick_follow_uids`);
        ② 形状:知乎 uid 有 url_token(`mark-7-75-63`)/ 32 位 hash / 老号数字
           三种形态,**三种都能直接进路径**,接口一律 200
           (实测 `POST members/mark-7-75-63/followers` → 200)。
           旧注释"只认数字 id"来自把 `follower_count` 误读成 0/1 状态位
           —— 详见 `_member_action` 的 docstring。
        """
        return {"browse": "浏览回答/文章(低危,协议路只记录行为不发请求)",
                "page": "翻看回答评论第 2-3 页(低危,协议 GET)",
                "search": "搜索关键词(低危,协议 search_v3)",
                "like": "赞同回答(中危,协议签名 POST)",
                "follow": "关注答题作者(中危,协议签名 POST + 粉丝数前后对比)"}

    #: ★ `page` 只认**回答** id(2026-10-22):`_page` 打的是
    #:   `api/v4/answers/{id}/comments`,拿专栏 id(`/p/{id}`)去打必 404 ——
    #:   每轮白丢一个养号动作,还把失败率搅浑(真风控被埋在噪声里)。
    #:   两种 id **都是 19 位数字**,所以只能按 URL 路径段分(见基类注释)。
    PAGE_TARGET_PATH = "/answer/"

    def warm(self, account, action: WarmAction) -> bool:
        """点赞/翻页/搜索走**协议**(快、稳、无指纹暴露);
        ★ **浏览走浏览器** —— 协议拿不到专栏正文(实测 403),而"打不开
        就假成功"会让发育度虚高(见 `_browse` 的三条理由)。
        ★ "关注"(follow)**2026-11-19 补回分支**:目标就是
        `source_posts.author_uid`(url_token),与微博同一条路。
        缺 target 显式跳过——**不许**用 `forum`/`tid` 顶上(那是 10-22
        摘除的第 ①② 条原因,顶上去就是关注错对象)。
        四步基建(分支/catalog/池/概率门)要么齐要么无。"""
        ck = self._cookie(account)
        if not ck:
            return False
        if action.kind == "browse":
            return self._browse(account, action)
        # ★ 指纹与出口一律从存档取,不硬编码 UA(P0-5)。
        #   xhr=True:点赞/关注/翻页走的是 api/v4 接口,头集必须是接口头
        ctx = self.ctx(account, xhr=True)
        # ★ cookie 交给会话的 CookieJar(会响应 Set-Cookie + 复用长连接)
        extra = {"Referer": "https://www.zhihu.com/"}
        if action.kind == "page":
            # ★ 翻页(2026-10-17 白天工单):tid = 采集 origin_url 末段的回答 id,
            #   翻的是**评论第 2-3 页** —— 真人读完回答会接着翻评论,与贴吧
            #   `get_posts(pn=2/3)` 同一语义。参数口径不对比硬发更糟:
            #   缺 tid 显式跳过(与贴吧同一纪律),不发请求。
            tid = str(action.target or "").strip()
            if not tid.isdigit():
                logger.warning("知乎翻页缺 tid(target=%r),跳过", action.target)
                return False
            return self._page(ctx, extra, tid, cookie=ck)
        if action.kind == "search":
            # ★ 养号搜索(2026-10-17 白天工单):vendor 的 `search_v3` 早就存在
            #   (采集一直在用),缺的只是这个分支。口径与贴吧一致:搜到内容
            #   才算成功;vendor 的错误契约(登录失效/限流/网络)原样上抛,
            #   由 Warmer 记真实原因(别在这里吞成裸 False)。
            kw = str(action.payload or action.target or "").strip()
            if not kw:
                logger.warning("知乎搜索缺关键词,跳过")
                return False
            from vendor.zhihu_search import search as _zh_search

            rows = _zh_search([kw], cookie=ck, limit=10,
                              ua=getattr(ctx, "ua", ""),
                              proxies=getattr(ctx, "proxies", None))
            return bool(rows)
        if action.kind == "like":
            return self._like(ctx, extra, action.target, cookie=ck)
        if action.kind == "follow":
            # ★ 2026-11-19 补回：target = url_token（`mark-7-75-63`），
            #   接口认它（实测 POST 200）。缺 target 不猜、不顶替。
            target = str(action.target or "").strip()
            if not target:
                logger.warning("知乎关注缺 target,跳过")
                return False
            return self._member_action(account, target, "POST")
        return False

    #: 浏览后顺手点赞的概率(每轮 browse 独立抽签;15% ≈ 真人"十篇赞一:
    #: 两篇"的下限,宁少勿多 —— 点赞是写行为,写行为高频就是营销号)
    _BROWSE_LIKE_PROB = 0.15

    #: XCOMBOT(corepro/XCOMBOT,src/zhihu.py)2025-08 实测过的点赞按钮
    #: 选择器,按可信度排序;已赞检测看 class 的 is-pressed。
    _LIKE_SELECTORS = ("button[aria-label*='赞同']", ".VoteButton--up",
                       "button:has-text('赞同')")

    def _browser_like(self, s) -> bool:
        """浏览会话内点真按钮点赞(浏览器通道,页面 JS 自算签名)。

        全程兜底:这是养号增益动作,失败/找不到按钮一律静默放弃,
        绝不影响 browse 的成败判定(不然又是把失败率搅浑的老路)。
        """
        try:
            for sel in self._LIKE_SELECTORS:
                try:
                    btn = s.page.locator(sel).first
                    if not btn.is_visible():
                        continue
                    cls = btn.get_attribute("class") or ""
                    if "is-pressed" in cls \
                            or btn.get_attribute("aria-pressed") == "true":
                        return False          # 已赞过,不取消不重复
                    btn.scroll_into_view_if_needed(timeout=3_000)
                    s.human_pause(0.3, 0.8)   # 看清了再点
                    btn.click(timeout=5_000)
                    s.human_pause(0.5, 1.2)
                    logger.info("浏览顺手点赞成功(%s)", sel)
                    return True
                except Exception:  # noqa: BLE001 - 换下一个选择器
                    continue
        except Exception as exc:  # noqa: BLE001 - 增益动作,静默放弃
            logger.info("浏览点赞跳过:%s", type(exc).__name__)
        return False

    def _browse(self, account, action: WarmAction) -> bool:
        """知乎浏览:**真打开页面滚一滚**(浏览器通道)。

        ★ 为什么不再"只记日志就返回 True"(2026-10-18 真号养号实测):
        1. 那是**空转** —— 一个请求都不发,平台侧看不到任何活跃行为,
           而 `SCORES["browse"]=0.5` 照样加分 ⇒ warm_level 虚高,
           涨到 40 分解锁发帖时,等于"零活跃度的新号直接发帖"(高危);
        2. 动作池里 browse 占 4 份,且 search/page/comments/profile 的概率门
           抽不中**全部退化成 browse** ⇒ 一轮 6 个动作里 5 个空转是常态
           (实测:6 个动作 5 个 browse,真实请求 0 个);
        3. 协议路走不通:`api/v4/articles/{id}`(专栏正文)实测 **403**,
           而采集到的 14 条里 **12 条是专栏** —— 只有浏览器对两类都成立。

        ★ 打不开就 **False**(如实记失败),绝不空转冒充成功。
        """
        url = str(getattr(action, "url", "") or "").strip()
        if not url.startswith("http"):
            # ★ **不许猜形状**:裸 id 分不出回答/专栏,猜错就是 404 ——
            #   那种页面打得开(不是网络错),会被读成"浏览成功",于是
            #   又回到空转冒充成功的老路上。宁可显式跳过。
            logger.warning("知乎浏览缺完整 URL(url=%r target=%r),跳过",
                           getattr(action, "url", ""), action.target)
            return False
        # ⚠️ 只有**回答**能用 App 路线:专栏(`/p/`)要 x-zse 签名,打必 403。
        #   对专栏先试 API 等于白烧一次"新建连接"的赌局(这条线路上一次就是
        #   10~40s),所以按 URL 形状分流,不无脑两支都试。
        answer_like = "/answer/" in url
        # ★ 上下文**惰性取**:专栏这条路上一个字段都用不到,提前 `self.ctx()`
        #   只是白白摊上一次建连/查库(而且在"账号对象不完整"时会把整条
        #   浏览拖崩 —— 2026-10-20 冒烟第 28 组就是这么红的)。
        ctx = self._try_ctx(account) if answer_like else None
        # ★ 2026-10-20:挂了代理的号**先走 App 路线**(见 `_read_via_api`)。
        #   实测那条代理线路的 HTTPS 隧道成活率只有 10~50%,一页要赌四五次
        #   (zh1 实测 7 次浏览只成 1 次,每次卡 25~40s);而"读一条回答"在
        #   知乎 App 里本来就是一个 `api/v4/answers/{id}` 请求 —— 带 cookie
        #   打成功就是**真实的账号活跃**,不需要开几十条连接。
        #   ⚠️ 顺序不是随便定的:本机出口的号**仍然先走浏览器**(页面 PV 比
        #      API 读取更真),只有挂了代理才把 App 路线提到前面。
        proxied = bool(getattr(ctx, "proxy_url", ""))
        # ★ 记住"App 路线已经赌过了":慢线路上一次 `_read_via_api` 是**两次
        #   15s 超时**的代价(实测每条要 80s+)。浏览器再失败时重复赌一遍,
        #   等于白扔 30s —— 而且赌输的结论不会因为换个顺序就变。
        tried_api = False
        if proxied and answer_like:
            tried_api = True
            if self._read_via_api(account, url, ctx=ctx):
                return True
        try:
            from app.infra.browser import BrowserUnavailable, open_session
        except ImportError as exc:  # pragma: no cover
            logger.warning("浏览器通道不可用,浏览跳过:%s", exc)
            return ((not tried_api) and answer_like
                    and self._read_via_api(account, url, ctx=ctx))
        try:
            # ★ 养号是**后台批量动作**,一律 headless:一轮 5-6 个 browse,
            #   headful 会连弹 5 个真窗口挡在人面前(而且更慢)。
            #   headful 留给**发布** —— 那是一次性动作,值得用最强的真实指纹。
            with open_session(account, platform="zhihu", headless=True) as s:
                # ⚠️ App 路线刚赌输过 ⇒ 浏览器只赌**一次**:同一个出口的同一条
                #   线路,再重试一次就是再烧 25s(实测代理上浏览器成活 1/7)。
                ok = s.read_page(url, scrolls=random.randint(1, 3),
                                 retry=not tried_api)
                logger.info("知乎浏览 %s: %s", url[:60], "成功" if ok else "失败")
                # ★ 读完顺手点赞(2026-11-06,GitHub XCOMBOT 项目实证选择器):
                #   真浏览器里点 `.VoteButton--up` —— 页面自己的 JS 会算
                #   x-zse-96 签名,协议路 0/8 的死结(见 warm_catalog"like"
                #   注)在这里天然解开。这补上了"真人还会点赞"的行为缺口:
                #   只有浏览没有互动的画像同样是机器特征。低概率+已赞检测
                #   +全程兜底,失败绝不影响浏览结果。
                if ok and random.random() < self._BROWSE_LIKE_PROB:
                    self._browser_like(s)
        except BrowserUnavailable as exc:
            # ★ 环境问题是环境问题,但**不能算养号成功** —— 空转就是这么来的
            logger.warning("浏览器通道不可用,浏览未执行:%s", exc)
            return ((not tried_api) and answer_like
                    and self._read_via_api(account, url, ctx=ctx))
        # 浏览器没打开(慢线路常见)→ 回答类再用 App 路线兜一次。
        # ⚠️ 已经赌过 App 路线的不再赌第二遍:上面那段"两次 15s 超时"要是
        #    没成,重来一遍还是没成,只是把一轮养号的时间再翻一倍。
        if ok or not answer_like or tried_api:
            return ok
        return self._read_via_api(account, url, ctx=ctx)

    def _try_ctx(self, account):
        """取一次请求上下文;**取不到就返回 None**(调用方按本机出口降级)。

        ★ 为什么不让异常外抛:`_browse` 只有"要不要先打 App"这一个判断用得上
        代理信息,取不到上下文时**退回原本的浏览器路线**才是对的行为 ——
        真取不到的话 `open_session()` 会在同一个地方再炸一次,不会被这张
        安全网掩盖成假成功。
        """
        try:
            return self.ctx(account, xhr=True)
        except Exception as exc:  # noqa: BLE001 - 降级,不是失败
            logger.warning("知乎养号取不到上下文(%s),按本机出口处理",
                           type(exc).__name__)
            return None

    def _read_via_api(self, account, url: str, ctx=None) -> bool:
        """★ 按 **App 的读法** 读这条内容:`api/v4/answers/{id}`。

        为什么这不算"空转"(区别于"只打一行日志就 return True"):
        知乎 App 打开一条回答,打的就是这个接口 —— **带账号 cookie 的一次
        成功读取**,平台侧看到的是真实的内容请求。所以它能替代浏览器浏览。

        ⚠️ 但它只覆盖**回答**;专栏(`/p/{id}` → `api/v4/articles/{id}`)要
        App 的 `x-zse` 签名,我们打必 403 —— 那种仍然只能交给浏览器。
        """
        api = ""
        m = re.search(r"/answer/(\d+)", url)
        if m:
            api = f"https://www.zhihu.com/api/v4/answers/{m.group(1)}"
        else:
            m = re.search(r"/p/(\d+)", url)
            if m:
                api = f"https://www.zhihu.com/api/v4/articles/{m.group(1)}"
        if not api:
            return False
        if ctx is None:
            # 调用方没给(专栏分流时为省事没取)→ 这里补一次;补不到就不打请求
            ctx = self._try_ctx(account)
            if ctx is None:
                return False
        from app.infra.http import request_via

        # ★ 慢线路上**新建连接本身就是赌博**(实测:同一接口 40s 超时 → 8.5s →
        #   0.6s → 0.5s,连接一建立就快了)。所以这里给两次机会:
        #   第一次赌输了立刻重来,而不是把 35s 一次性烧光。
        #   ⚠️ 确定性拒绝(403/404)不重试 —— 换多少次都一样,重试只是白等。
        for attempt in range(2):
            try:
                r = request_via(ctx, "GET", api, cookie=self._cookie(account),
                                timeout=15, headers={"Referer": url})
            except Exception as exc:  # noqa: BLE001 - 读不到就交给浏览器,不抛
                logger.info("知乎 App 路线读失败(%s,%s/2),改走浏览器",
                            type(exc).__name__, attempt + 1)
                continue
            code = getattr(r, "status_code", 0)
            if code in (401, 403, 404):
                logger.info("知乎 App 路线被拒(%s),改走浏览器:%s",
                            code, api[:70])
                return False
            if code != 200:
                logger.info("知乎 App 路线异常(%s,%s/2)", code or "?", attempt + 1)
                continue
            try:
                data = r.json()
            except Exception:  # noqa: BLE001
                continue
            # ★ 判据:200 + **不是错误对象** + 有回答的**身份字段**。
            #   ⚠️ 不能只认 `content`(2026-10-20 实测):知乎对没授权的
            #   "专业优质内容"只回**元数据**不给正文 —— `content`/`excerpt`
            #   全空,但 `author`/`answer_type`/`id` 齐全。那是**平台的授权
            #   策略**,不是"我们没读到":请求确实带着账号 cookie 打到了接口,
            #   平台侧就是一次真实的内容读取。用 content 判会把真读取误杀成
            #   失败,然后白烧 25~50s 去赌一条必失败的浏览器连接。
            #   ⚠️ 但 `{"error": {...}}` 的 200(need_login / 风控)必须排除 ——
            #   那种是平台明说"不给",不能当读到了(那是假绿)。
            got = bool(isinstance(data, dict)
                       and not data.get("error")
                       and (data.get("content") or data.get("excerpt")
                            or data.get("title") or data.get("author")
                            or data.get("answer_type") or data.get("id")))
            if got:
                logger.info("知乎浏览(App 路线)成功:%s", api[:70])
                return True
        return False

    def _page(self, ctx, extra: dict, answer_id: str, cookie: str = "") -> bool:
        """翻看回答评论第 2-3 页。`limit=20` 时 offset 20/40 正好是第 2/3 页。"""
        from app.infra.http import request_via

        try:
            r = request_via(ctx, "GET",
                            f"https://www.zhihu.com/api/v4/answers/{answer_id}/comments",
                            cookie=cookie,
                            params={"limit": 20,
                                    "offset": random.choice((20, 40)),
                                    "order": "normal"},
                            headers=extra)
            return r.status_code == 200
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎翻页失败: %s", exc)
            return False

    def _like(self, ctx, extra: dict, target: str, cookie: str = "") -> bool:
        """赞同一条回答 —— **签名 POST**（2026-11-18 打通，历史 0/8）。

        真因不是"端点不可用"，是**没签名**：`POST /api/v4/answers/{aid}/voters`
        是写接口，要 `x-zse-96`，裸 cookie 打过去是 HTTP 500 空响应体。
        签名链（`tools/zhihu_sign.js`）当日晚已用于评论/文章/回答三条写路径，
        这里补上最后一条。实测报文：

            POST /api/v4/answers/2034598257951772697/voters
            body {"type":"up"}
            → 200 {"success":true,"reaction_state":true,"reaction_count":36,
                    "is_upped":true,"voting":1,"heavy_up_result":"reviewing"}

        ★ 判据看 **`success`**，不看状态码：这套接口出错也回 200，
          只判 200 会把"没赞上"记成"赞了"（与微博 `ok:-100` 同一类坑）。
        ★ `heavy_up_result="reviewing"` 是平台的"重赞进审"，赞已经记上了
          （count 35→36），不是失败；保持不动，别为了"确认"再补一次写请求。
        ★ target 只可能是**回答** id：warmer 的 like 素材池按 `/answer/`
          路径收窄；回答与专栏 id 都是 19 位数字，裸 id 分不出类型。
        """
        from app.infra.http import request_via

        aid = str(target or "").strip()
        if not aid.isdigit():
            logger.warning("知乎点赞缺回答 id(target=%r),跳过", target)
            return False

        path = f"/api/v4/answers/{aid}/voters"
        body = '{"type":"up"}'
        try:
            from app.infra.tools_bridge import ZSE93, _dc0, _xsrf, sign
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎点赞签名链不可用: %s: %s", type(exc).__name__, exc)
            return False

        dc0 = _dc0(cookie)
        if not dc0:
            # 没有 d_c0 就签不出来（原文本里就有它）—— 别拿空串硬算
            logger.warning("知乎点赞缺 d_c0,无法签名: target=%s", aid)
            return False

        try:
            hdrs = {**extra,
                    "Content-Type": "application/json",
                    "x-requested-with": "fetch",
                    "x-xsrftoken": _xsrf(cookie),
                    "x-zse-93": ZSE93,
                    "x-zse-96": sign(path, dc0, body),
                    "Origin": "https://www.zhihu.com"}
            r = request_via(ctx, "POST", "https://www.zhihu.com" + path,
                            cookie=cookie, headers=hdrs, timeout=30,
                            data=body.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎点赞失败: %s", exc)
            return False

        if r.status_code != 200:
            # 失败必须留痕（以前静默 False，0/8 一条原因都没留下）
            logger.warning("知乎点赞被拒(HTTP %s): target=%s 响应=%.160s",
                           r.status_code, aid, r.text or "<空>")
            return False
        try:
            data = r.json() or {}
        except Exception:  # noqa: BLE001
            logger.warning("知乎点赞响应非 JSON: target=%s 原文=%.120s",
                           aid, r.text or "")
            return False
        if not data.get("success"):
            logger.warning("知乎点赞业务失败: target=%s 响应=%.160s", aid, r.text)
            return False
        logger.info("知乎点赞成功 target=%s count=%s state=%s reviewing=%s",
                    aid, data.get("reaction_count"), data.get("reaction_state"),
                    data.get("heavy_up_result"))
        return True

    #: 关注接口的路径段白名单长度上限。知乎 uid 两种形态：老号是纯数字
    #: （`9999999999999`）、新号是 url_token（`mark-7-75-63`）或 32 位 hash
    #: （`1cf067db91e7784669ac9fe95d7bd319`）。三种都直接进路径就通。
    _MEMBER_UID_MAX = 64

    def _follower_count(self, ctx, uid: str) -> int | None:
        """匿名读一次该用户的粉丝总数,只用于关注动作的**前后对比**。

        ★ 2026-11-19 更正：`follower_count` 是**他的粉丝总数**,不是
          "我有没有关注他"的状态位。11-18 之所以看成 0/1,是因为当时用的
          `9999999999999` 恰好是一个**真实存在、只有 1 个粉丝**的号
          （匿名 GET 该 token 返回 200 + name=`9999999999999`）——
          一条误读的数据把"知乎关注进不了池"这个结论锁了一整天。

        ⚠️ 走**账号出口**的匿名读会被挡：实测 `40353 need_login`,
           `type=U4E3Z1`（unhuman 通道）。所以这个 before 在线上**通常拿
           不到**，判据会自动退化成"200 + `follower_count` 是 int + 无 error"
           —— 那已经是这个接口能给的最强信号（它失败一定带 `error` 键）。
           不要为了拿 before 换成裸机出口：账号维度的动作配一条陌生 IP 读,
           比"少一个对比值"更可疑。

        ★ 挡过一次就**本进程内不再试这个出口**（`_ANON_BLOCKED`）：40353 是
          确定性拒绝（"请您登录后查看更多"），重试只会替 unhuman 通道续期。
          进程重启后会再试一次——很便宜，且出口/账号换了就能自动恢复。
        """
        from app.infra.http import request_via

        key = getattr(ctx, "proxy_url", "") or "local"
        if key in _ANON_BLOCKED:
            return None

        try:
            r = request_via(ctx, "GET",
                            f"https://www.zhihu.com/api/v4/members/{uid}",
                            cookie="", timeout=20,
                            headers={"Accept": "application/json, text/plain, */*",
                                     "Referer": "https://www.zhihu.com/"})
            if r.status_code in (401, 403):
                # 40353 need_login = 这条出口的游客身份已被要求验证，
                # 重试只会替它续期（同 `AccountHub.mark_unhuman` 的教训）。
                _ANON_BLOCKED.add(key)
                logger.info("知乎匿名读在出口 %s 被挡(HTTP %s)，"
                            "本进程内不再尝试（关注判据退化为 200+字段）",
                            key[:24], r.status_code)
                return None
            if r.status_code != 200:
                return None
            val = (r.json() or {}).get("follower_count")
            return val if isinstance(val, int) else None
        except Exception:  # noqa: BLE001
            return None

    def _member_action(self, account, uid: str, method: str) -> bool:
        """关注 / 取关的公共实现（`POST|DELETE /api/v4/members/{uid}/followers`）。

        2026-11-19 实测（#5，`mark-7-75-63` = 知乎考研大 V「Mark」）：
            POST   /api/v4/members/mark-7-75-63/followers → 200 {"follower_count":26}
            DELETE /api/v4/members/mark-7-75-63/followers → 200 {"follower_count":25}

        ## 两条被推翻的旧假设（都在这两个数字里）

        ① **"路径只认数字 id"是错的**。url_token 直接进路径就通，关注/取关
           都回 200。以前那道 `uid.isdigit()` 闸把 `mark-7-75-63` 全挡掉，
           表现是"排了不执行"，日志里连一条失败都没有 —— 这正是知乎
           follow 一个月进不了养号池的真因。
        ② **`follower_count` 是对方粉丝总数，不是 0/1 状态位**。26→25 是
           我们关注/取关造成的 ±1。旧判据 `got != 1 → 失败` 会把**每一次
           成功**都记成失败（对一个 26 粉的用户，成功返回的也是 26）。

        ## 判据（"出错也回 200"的老规矩仍然有效）

        - 非 200 或响应体带 `error` 键 → 失败（404 形态实测就是
          `{"error":{"code":4041,...}}`）
        - 200 + 无 error：**能对比就对比**——匿名读一次动作前粉丝数，POST 应
          `+1`、DELETE 应 `-1`；读失败（频率闸/网络）就退化成"200 + 字段合法"。
          多读一次公开资料页不碰账号，且这是唯一能让判据落在业务字段上的路。
        """
        from app.infra.http import request_via

        uid = str(uid or "").strip()
        # 路径段形态闸：非空、无分隔符/空白、长度合理。**不再要求纯数字** ——
        # url_token 与 32 位 hash 都是合法 uid（见 docstring ①）。
        if (not uid or len(uid) > self._MEMBER_UID_MAX
                or "/" in uid or "?" in uid
                or any(c.isspace() for c in uid)):
            logger.warning("知乎关注 uid 形态非法(target=%r),跳过", uid)
            return False
        cookie = self._cookie(account)
        if not cookie:
            return False
        try:
            from app.infra.tools_bridge import ZSE93, _dc0, _xsrf, sign
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎关注签名链不可用: %s: %s", type(exc).__name__, exc)
            return False
        dc0 = _dc0(cookie)
        if not dc0:
            logger.warning("知乎关注缺 d_c0,无法签名: uid=%s", uid)
            return False
        path = f"/api/v4/members/{uid}/followers"
        ctx = self.ctx(account, xhr=True)
        # 动作前粉丝总数（匿名公开数据，失败就 None，只影响判据强度）
        before = self._follower_count(ctx, uid)
        try:
            hdrs = {
                "Content-Type": "application/json",
                "x-requested-with": "fetch",
                "x-xsrftoken": _xsrf(cookie),
                "x-zse-93": ZSE93,
                "x-zse-96": sign(path, dc0, ""),
                "Referer": f"https://www.zhihu.com/people/{uid}",
                "Origin": "https://www.zhihu.com",
                "Accept": "application/json, text/plain, */*",
            }
            r = request_via(ctx, method, "https://www.zhihu.com" + path,
                            cookie=cookie, headers=hdrs, timeout=30)
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎关注失败: %s", exc)
            return False
        if r.status_code != 200:
            logger.warning("知乎关注被拒(HTTP %s): uid=%s 响应=%.160s",
                           r.status_code, uid, r.text or "<空>")
            return False
        try:
            data = r.json() or {}
        except Exception:  # noqa: BLE001
            logger.warning("知乎关注响应非 JSON: uid=%s 原文=%.120s", uid, r.text)
            return False
        # ★ 这个接口的失败形态是 **200/404 + `{"error":{...}}`**，不是靠状态码
        #   —— 只看 200 就会把「资源不存在」记成「关注成功」（11-18 的坑）。
        if data.get("error") or not isinstance(data.get("follower_count"), int):
            logger.warning("知乎关注业务失败: uid=%s method=%s 响应=%.160s",
                           uid, method, r.text)
            return False
        after = data["follower_count"]
        delta = 1 if method == "POST" else -1
        if before is not None and after != before + delta:
            # 幂等（用户已关注/已取关）也会走到这里：粉丝数不变。
            # 不当失败 —— warmer 靠 WarmLog 去重，这里只留一条可审计的 warn。
            logger.warning(
                "知乎%s未产生粉丝数变化(幂等或延迟): uid=%s before=%s after=%s",
                "关注" if method == "POST" else "取关", uid, before, after)
        logger.info("知乎%s成功 uid=%s 粉丝数=%s%s",
                    "关注" if method == "POST" else "取关", uid, after,
                    f"(前 {before})" if before is not None else "")
        return True

    def follow(self, account, target: str) -> bool:
        """关注用户。target 是 url_token / 32 位 hash / 数字 uid **都可以**：

        2026-11-19 实测 `POST /api/v4/members/mark-7-75-63/followers` → 200，
        路径段不做形状校验（旧注释"只认数字 id"是误判）。
        """
        return self._member_action(account, target, "POST")

    def unfollow(self, account, target: str) -> bool:
        """取消关注。"""
        return self._member_action(account, target, "DELETE")

    # ---------------- 存活 ----------------

    def check_alive(self, url: str, cookie: str = "",
                    account=None) -> tuple[bool, str]:
        """★ 委托 `probe`(2026-10-18 起):存活判定改走两个公开 API,
        与指标采集同一实现 —— 逻辑只留一份(第 9 轮教训:同根逻辑复制
        多份,改一处必漏其余)。HTML 页探测(旧实现)退役:它要登录态、
        每帖 ~1MB,而 API 的 404「资源不存在」就是更干净的删帖签名。
        """
        alive, reason, _ = self.probe(url, cookie=cookie, account=account)
        return alive, reason

    def probe(self, url: str, cookie: str = "",
              account=None) -> tuple[bool, str, dict | None]:
        """★ 存活探测 + 效果快照(2026-10-18 白天工单,知乎指标采集)。

        知乎没有"一次请求拿全"的端点(不像贴吧 `get_posts` 的 thread),
        指标源是两个**公开 GET**(均已匿名实证,limit=1 只为拿
        `paging.totals`,不拉列表正文 —— 与 `_probe_empty` 同纪律:
        别为指标放大请求量):
        - `api/v4/answers/{id}/voters?limit=1`   → `paging.totals` = 点赞数
        - `api/v4/answers/{id}/comments?limit=1` → `paging.totals` = 评论数

        这两个请求**同时充当存活探测**:404「资源不存在」= 删帖;
        403(风控/限流)/ 网络异常 / 200 但结构不对 → `probe_failed`
        (未知,不判死也不判活 —— 探测失败≠存活,吞成活着就是假绿)。

        `views` 知乎**不公开**浏览量,metrics 里不放这个键
        (`_save_metric` 按 0 落库,那是"平台不给"不是"没人看";
        feedback 判据只认 replies+likes,不受影响)。

        URL 只认 `/answer/{id}` 路径:专栏页 `/p/{数字}` 末段也是纯数字,
        拿它打 answers API 会 404 → 活着的专栏文被误判删帖。认不出回答 id
        → 同贴吧口径:不指标、不当删帖。
        """
        # ★ 只认 `/answer/{id}` 路径(含 `.../question/{qid}/answer/{aid}`
        #   与短链 `/answer/{aid}`):专栏页 `/p/{数字}` 末段也是纯数字,
        #   拿它打 answers API 会 404 → 活着的专栏文被误判删帖。
        #   认不出回答 id → 同贴吧口径:不指标、不当删帖(活着,无快照)。
        # ★ `answers`(复数)也要认:`api.zhihu.com/answers/{id}` 是老库里
        #   **真实存在**的形状(2026-10-18 真号采到的 14 条全是它)。只认单数
        #   就会把它们一律读成"认不出 → 活着无指标",PostMetric 静默失效。
        #   专栏页 `/p/{数字}` 末段同样是数字,**不在**白名单里 —— 拿它打
        #   answers API 会 404,活着的专栏文会被误判删帖(第 20 组教训)。
        seg = url.rstrip("/").split("/")
        # ★ 编辑器 URL 以 /edit 结尾(草稿),先剥掉再解析 —— 否则 /p/{id}/edit
        #   的 seg[-2] 是 id 本身,'p' 判不中,又落回"默认活着"盲区。
        if seg and seg[-1] == "edit":
            seg = seg[:-1]
        aid = ""
        kind = ""
        if len(seg) >= 2 and seg[-2] in ("answer", "answers"):
            aid = seg[-1].split("?")[0]
            kind = "answers"
        elif len(seg) >= 2 and seg[-2] == "p":
            # ★ 专栏文章(2026-11-04 事故修正):以前文章 URL 直接落到
            #   "认不出 → 活着无指标"分支 —— 从来没被真检查过,3 篇全躺
            #   草稿箱/被删,巡检却报 4/4 存活。文章用 articles 端点真查。
            aid = seg[-1].split("?")[0]
            kind = "articles"
        if not aid.isdigit():
            return True, "", None
        if kind == "articles":
            # ★ 专栏文章(2026-11-04 事故修正):以前文章 URL 直接落到
            #   "认不出 → 活着无指标"分支 —— 从来没被真检查过。
            # ★ 2026-11-18:改**签名 GET 优先**,不再默认起 Chromium。
            #   今天已实证 `articles/{id}` 匿名是 `403 code=10003`(缺签名),
            #   也就是说"必须开浏览器"这个前提是错的 —— 缺的是 `x-zse-96`,
            #   不是浏览器。签名拿不到/接口回非 200 时才回退开页,行为不变。
            return self._probe_article(url, aid, account, cookie)
        ctx = self.ctx(account)
        from app.infra.http import request_via
        from app.infra.zhihu_rate import wait_turn

        extra = {"Referer": "https://www.zhihu.com/"}
        metrics: dict = {}
        # ★ 2026-11-25 大改：**一条帖只打一个读接口**。
        #   旧实现每条帖打 `voters` + `comments` 两个（间隔 1.2~2.8s），
        #   20 条帖 × 2 = 40 请求/轮、每 20 分钟一轮 ≈ 2880 次/天，而限速
        #   只管"同一条帖的两个请求之间"、跨帖跨轮完全不管。
        #   当天实测把因果摆明了：单发一个请求 200 → 1.2s 连打 6 发全 403
        #   → 之后 10s 间隔仍 403。unhuman 是**频率惩罚窗口**，不是账号级
        #   永久降权；巡检按 2880 次/天把它一直按在墙上，再判它"病号"。
        #   现在：只打 voters（点赞数），replies 不再每轮取 ——
        #   `post_metrics` 里 replies 保留旧值，宁可指标旧一点也不拿号去换。
        try:
            # ★ 账号级节流必须在**请求之前**，且跨帖共享（见 zhihu_rate）
            gap = wait_turn(getattr(account, "id", None))
            if gap > 1.0:
                logger.debug("知乎读节流 %.1fs(账号#%s)", gap,
                             getattr(account, "id", "?"))
            r = request_via(
                ctx, "GET",
                f"https://www.zhihu.com/api/v4/answers/{aid}/voters",
                cookie=cookie, params={"limit": 1, "offset": 0},
                headers=extra)
            if r.status_code == 404:
                return False, "deleted", None
            if r.status_code == 403 and is_unhuman(r):
                # ★ 2026-11-18:403 里要分两种,混成一个 probe_failed 是
                #   **加重损伤**的直接原因 —— 账号被固定在 unhuman 通道时,
                #   探测继续跑只会替它续期(详见 account_hub.mark_unhuman)。
                #   unhuman = 账号维度、确定性的拒绝,退回单独 reason 让
                #   上层退避;其余 403(限流等)仍走 probe_failed(未知)。
                #
                # ★ 但**匿名请求上的 unhuman 不能算到账号头上**:没带这个号
                #   的任何凭据,它说的是"这个出口/这个游客身份被要求验证"。
                #   归给账号会开一个假退避窗口,把好号按 unhuman 停 6 小时。
                if not cookie:
                    raise _ProbeUnavailable("匿名请求被 unhuman 拦截")
                return True, "unhuman", None
            if r.status_code != 200:
                # 403(限流)/5xx:未知,不当删帖也不当存活
                raise _ProbeUnavailable(f"HTTP {r.status_code}")
            total = _paging_totals(r)
            if total is None:
                # 200 但拿不到 totals:结构变了/被降级,宁可不指标
                raise _ProbeUnavailable("voters 无 paging.totals")
            metrics["likes"] = total
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎存活探测失败(不判死也不判活):%s", str(exc)[:80])
            return True, "probe_failed", None
        return True, "", metrics

    def _probe_article(self, url: str, aid: str, account,
                       cookie: str) -> tuple[bool, str, dict | None]:
        """专栏文存活探测：签名 GET `articles/{id}` 优先，失败才开浏览器。

        判据：
        - 200 → 活着（顺带取 `voteup_count` / `comment_count` 当指标；
          知乎不公开浏览量，不放 `views` 键 —— 那个 0 是"平台不给"）
        - 404 → `deleted`（与回答同一套语义）
        - 403 + unhuman → `unhuman`（账号维度，交给上层退避）
        - 其它 → 回退浏览器开页看"荒原"（老判据，行为不倒退）

        ★ 为什么值得改：专栏文此前**每探一次就起一个 Chromium**（~1MB/帖、
          数秒 CPU）。而今天实证 `articles/{id}` 匿名只是缺 `x-zse-96`，
          补上签名一条 GET 就能拿到结构化结果。
        """
        try:
            from app.infra.tools_bridge import _dc0, sign
        except Exception as exc:  # noqa: BLE001
            logger.warning("专栏探活缺签名模块,回退浏览器:%s", exc)
            return self._probe_article_browser(url, account)

        dc0 = _dc0(cookie)
        if not dc0:
            if not cookie:
                # 匿名身份既没有 d_c0 可签，也没必要为一句"未知"起 Chromium：
                # 巡检里 3 篇文章 × 每轮 = 3 个浏览器实例，成本远超收益。
                # 返回 probe_failed（未知，不判死）更诚实。
                return True, "probe_failed", None
            # 没 d_c0 就签不出（原文里就有它）—— 别拿空串硬算
            logger.info("专栏探活缺 d_c0,回退浏览器:文章 %s", aid)
            return self._probe_article_browser(url, account)

        path = f"/api/v4/articles/{aid}"
        try:
            from app.infra.http import request_via

            r = request_via(
                self.ctx(account), "GET", "https://www.zhihu.com" + path,
                cookie=cookie, timeout=20,
                headers={"x-zse-93": "101_3_3.0", "x-zse-96": sign(path, dc0),
                         "Accept": "application/json, text/plain, */*",
                         "Referer": f"https://zhuanlan.zhihu.com/p/{aid}"})
        except Exception as exc:  # noqa: BLE001 - 网络异常不判死
            logger.warning("专栏探活签名 GET 失败(不判死):%s", str(exc)[:80])
            return True, "probe_failed", None

        if r.status_code == 404:
            return False, "deleted", None
        if r.status_code == 403 and is_unhuman(r):
            return True, "unhuman", None
        if r.status_code == 200:
            try:
                data = r.json() or {}
            except Exception:  # noqa: BLE001
                return True, "probe_failed", None
            metrics: dict = {}
            for key, src in (("likes", "voteup_count"),
                             ("replies", "comment_count")):
                val = data.get(src)
                if isinstance(val, int):
                    metrics[key] = val
            # 200 且拿到对象 = 活着；对象里若明确标了删除/审核状态，照实判
            state = str(data.get("state") or "")
            if state in ("deleted", "blocked"):
                return False, "deleted", None
            return True, "", (metrics or None)
        logger.info("专栏探活签名 GET 回 %s,回退浏览器:文章 %s",
                    r.status_code, aid)
        return self._probe_article_browser(url, account)

    def _probe_article_browser(self, url: str, account) -> tuple[bool, str, dict | None]:
        """专栏文存活探测:浏览器开页,见"荒原"即死。探测失败不判死。"""
        try:
            from app.infra.browser import open_session
        except ImportError as exc:  # pragma: no cover
            logger.warning("文章探活缺浏览器通道:%s", exc)
            return True, "probe_failed", None
        try:
            s = open_session(account, platform="zhihu", headless=True)
            with s:
                if not s.goto(url):
                    return True, "probe_failed", None
                s.human_pause(2.5, 3.5)
                content = s.page.content() or ""
                if "荒原" in content:
                    return False, "deleted", None
                return True, "", None
        except Exception as exc:  # noqa: BLE001
            logger.warning("文章探活浏览器失败(不判死):%s", str(exc)[:80])
            return True, "probe_failed", None

    def _comment_url(self, aid: str, account, url_hint: str = "") -> str:
        """纯数字 id → 可评论的网页 URL。判不出返回空串。

        ★ 为什么要"判"而不是直接拼:回答 id 和文章 id **都是 19 位纯数字**,
        光看 id 分不出来。拼错形状会打开一个 404 页 —— 那种页面上评论框
        命中不了,最终会被 `first_hit` 如实报成"填不进评论框 + 截图"
        (不会假成功),但会白跑一趟浏览器。

        ★ 2026-11-14:`url_hint`(发帖时存下的真实 URL)**优先**。以前只靠
          探测,而探测撞 403(风控)就"不猜"→ 空串 → `needs_human` →
          顶帖把该帖 `bump_count` 置 5 永久放弃。实证:帖子 #13(文章)、
          #16(回答)明明活着,各因一次 403 就停止顶帖 —— 而我们手里
          一直有那个 URL。已知信息不用、反去问一个可能被拦的接口,
          是把证据白扔了。探测只在无 hint 时兜底。

        判据(2026-10-18 真号实测):
        - `api/v4/answers/{id}/comments?limit=1` → 200 = **回答**;
        - 该 id 是文章时同一端点返回 **404**(不是 403 —— 403 是风控,
          那种情况我们**不猜**,返回空串让人看截图)。
        """
        h = (url_hint or "").strip()
        if "/answer/" in h:
            return f"https://www.zhihu.com/answer/{aid}"
        if "zhuanlan.zhihu.com/p/" in h or f"zhihu.com/p/{aid}" in h:
            return f"https://zhuanlan.zhihu.com/p/{aid}"

        from app.infra.http import request_via

        ck = self._cookie(account)
        ctx = self.ctx(account, xhr=True)
        try:
            r = request_via(ctx, "GET",
                            f"https://www.zhihu.com/api/v4/answers/{aid}/comments",
                            cookie=ck, params={"limit": 1, "offset": 0},
                            headers={"Referer": "https://www.zhihu.com/"},
                            timeout=15)
        except Exception as exc:  # noqa: BLE001
            logger.warning("知乎评论目标判别失败:%s", str(exc)[:80])
            return ""
        if r.status_code == 200:
            return f"https://www.zhihu.com/answer/{aid}"
        if r.status_code == 404:
            return f"https://zhuanlan.zhihu.com/p/{aid}"
        logger.warning("知乎评论目标判别:HTTP %s(不猜)", r.status_code)
        return ""

    def _cookie(self, account) -> str:
        from app.infra.credentials import credential_of

        return credential_of(account, "cookie")

    def whoami(self, account) -> dict:
        """★ 知乎身份核验:`GET /api/v4/me`(2026-10-18 真号实证返回 200 +
        `{"id":…, "name":…}`)。未登录时该接口 401 —— 既能验"凭据活不活",
        又能验"这个档案到底是哪个人"。"""
        ck = self._cookie(account)
        if not ck:
            return {"ok": False, "uid": "", "name": "", "why": "缺知乎 cookie"}
        ctx = self.ctx(account, xhr=True)
        try:
            from app.infra.http import request_via

            r = request_via(ctx, "GET", "https://www.zhihu.com/api/v4/me",
                            cookie=ck, timeout=15)
            if r.status_code >= 400:
                return {"ok": False, "uid": "", "name": "",
                        "why": f"凭据不可用(HTTP {r.status_code})"}
            j = r.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "uid": "", "name": "",
                    "why": f"身份核验失败:{type(exc).__name__}"}
        uid = str(j.get("id") or "").strip()
        if not uid:
            return {"ok": False, "uid": "", "name": "", "why": "响应里没有 id(未登录?)"}
        return {"ok": True, "uid": uid, "name": str(j.get("name") or ""),
                "why": ""}


class _ProbeUnavailable(Exception):
    """探测源不可用(限流/风控/结构异常)→ 转 probe_failed,不当存活信号。"""


#: 知乎 unhuman 通道的响应特征(2026-11-18 实测)
#: 403 + `{"error":{"need_login":false,"redirect":"https://www.zhihu.com/
#: account/unhuman?type=Q8J2L3&..."}}`；App 域另有 `code=40352`。
_UNHUMAN_MARK = "unhuman"
_UNHUMAN_CODE = 40352


def is_unhuman(resp) -> bool:
    """这次响应是不是"被要求人机验证"（unhuman）。

    ★ 判据只认**结构化特征**，不认 403 本身：403 还可能是限流/签名/权限，
      把 403 一律当 unhuman 会把"偶发限流"写成"必须人工验证"，等于每抖一次
      就停 6 小时探测。
    ★ 错误体可能是 `\\uXXXX` 转义 → 先 `json()` 再判，裸文本只作兜底。
    """
    try:
        text = resp.text or ""
    except Exception:  # noqa: BLE001
        return False
    try:
        err = (resp.json() or {}).get("error") or {}
        if int(err.get("code") or 0) == _UNHUMAN_CODE:
            return True
        if _UNHUMAN_MARK in (err.get("redirect") or ""):
            return True
    except Exception:  # noqa: BLE001 - 非 JSON 就往文本兜底
        pass
    return _UNHUMAN_MARK in text


def _paging_totals(resp) -> int | None:
    """从知乎分页响应取 `paging.totals`;取不到返回 None(调用方按不可信处理)。"""
    try:
        paging = (resp.json() or {}).get("paging") or {}
        total = paging.get("totals")
        return int(total) if total is not None else None
    except Exception:  # noqa: BLE001 - JSON 坏了/字段没了都按不可信
        return None
