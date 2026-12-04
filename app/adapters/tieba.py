# -*- coding: utf-8 -*-
"""贴吧适配器 —— **采集 + 养号走 aiotieba 协议**,**发布走浏览器通道**。

# ★ 2026-11-12 重要更正(实测):发主题帖的接口**不是**老资料里的
#   `/f/commit/thread/add`,新版是 **`/c/c/thread/add_pc`**。
#   这一条是拿真号抓包时撞出来的 —— 按老路径去拦,等于什么都没拦。
#   同一天还证实:普通用户调 `aiotieba.Client.del_thread` 能删掉**自己**的
#   主题帖(返回 err=None 且帖子的确消失),说明贴吧的写操作并非全靠 _BSK。
#   所以"纯协议发帖不可行"这个结论**需要重估**,别再当定论引用。

## ★ 发布路线(2026-10-18 改判:自研协议 → 浏览器)

原计划"自研协议"(web `tbs` 令牌 + 表单签名,POST `/f/commit/thread/add`)
被否掉,原因是一条硬事实:贴吧新版发布带 **`_BSK`** 参数 —— 页面 JS 采集
34 项浏览器行为特征(鼠标轨迹/时序等)后与 tbs 异或再 base64。它**不是
签名算法**:公开复算实现即使做到与真实 BSK 字节不差,实测仍 100% 被判
机器人。自研协议 = 写一段必然失败且会烧号的代码。
⇒ 发布改走**真浏览器**(`app/services/browser.py`),参数由页面自己生成,
我们只负责"像人一样操作"。另一条路(aiotieba 回帖 `Client.add_post`,
protobuf,需 cuid_galaxy2/z_id/c3_aid)**上游 master 有但未发版**(PyPI
最新 4.8.1),等发版再评估;不照抄 master 自建(vendor 纪律)。

**发主题帖**:aiotieba 4.8.1 与上游 master **都没有** add_thread
(`dir(Client)` + `api/` 目录 + PyPI 发版列表 + 上游 master 四路实证)。
**回帖**:4.8.1 没有;master 有 `add_post` 但**未发版**。

★ 2026-11-04 复核(用户再问"能否纯协议发帖"):PyPI 已发 4.8.4,上游
master 的 `src/aiotieba/api/` 目录逐个核对 —— 仍**没有任何**发主题帖/
回帖接口(全部 55 个 Client 方法只有采集/签到/点赞/吧务管理);社区
生态(TiebaManager/TiebaScraper/TiebaLite)定位全是采集/吧务,无人实现
发帖。**这个结论当天就被推翻了,别再引用**:App 协议
`POST /c/c/thread/add?cmd=309730&format=protobuf` 全程不要 `_BSK`,
2026-11-12 真号实发成功(tid=11189458738,11 阅读),现在是发布主路。
`_BSK` 只是**网页端** `add_pc` 的东西 —— 当初把"网页路走不通"当成了
"协议路走不通",差了一个维度。
回帖(`/c/c/post/add?cmd=309731`)端点同样存在,**但报文没对上**:
实测 errno=300000,三种字段组合都不行,手里没有可信的 AddPostReqIdl
字段表。所以 `comment()` **仍走浏览器**,判据写在
`tools/tieba_publish.py::_reply_async` 的注释里。
**已落地的是"协议预检 + 浏览器落笔"**(2026-11-04):凭据失效、目标吧
不存在这类硬前提,进浏览器前用 aiotieba 一次 GET 零成本挡下
(见 `_precheck`),真浏览器只留给"最后一落笔"——#14 实证被封的号
走完浏览器全程才知道被封,预检把这类白折腾压到秒级。

★ 发布通道**需真号校准**(选择器随前端改版漂),命中不了元素就
**诚实失败 + 截图,绝不假成功**。校准工具:
`python tools/browser_probe.py --platform tieba --account N --forum 考研吧`

★ 以前适配器调 `client.send_thread(...)` / `client.send_comment(...)`,
每次真号发帖都必然 `AttributeError`,而 publisher 把异常当**账号失败**:
账号置 unknown、熔断计数 +1、publish_fail 告警 —— 一个纯代码 bug 在烧号的
状态和告警的可信度。现在发布走浏览器通道,失败一律 `needs_human=True`
(不罚账号、不喂熔断)。

采集已验证(M0 实跑 57% 带链率);签到/关注/点赞/搜索走协议。

## ★ 错误传播(第 8 轮夜审 2026-10-17 接上)
aiotieba 的 `handle_exception` 装饰器把服务端异常(限流/验证码/拒绝)
**吞进响应对象的 `.err` 字段**、返回空对象,`bool()` 一转真实原因全丢。
以前 `_warm_async` 直接 `bool(await client.agree(...))`,Warmer 的
`hub.report` 永远只收到写死的"养号全部动作失败" → ERROR_MAP 一个关键词
都匹配不上 → 号被限流也只判 unknown(5 分钟),3 小时的 rate_limited 冷却
形同虚设。现在所有响应消费点走 `_unwrap()`:.err 非空就原样抛出,
`warm()`/`sign()` 也不再吞异常,真实原因一路送到 Warmer → `from_error`。

## ★ 采集路径的 .err(第 9 轮夜审 app 侧包一层;2026-10-18 逐词化)
采集走 `vendor/tieba_search.py`,而它的 `_search_async` **没接 `.err`**:
`handle_exception` 失败时返回空对象 + 异常塞 `.err`,那里直接
`list(res)` → 限流/服务端错误被读成"0 条结果" —— 正是该模块纪律 1
禁的("绝不返回空列表")、`harvester` 纪律 1 防的假阴性。vendor 禁改
(redian 上游,改动要走上游同步),所以在适配器侧包两层:
1. `search()` 里**逐词循环**(2026-10-18 待办⑥,原来一次调用搜全部词,
   部分词被挡与"没人发资源"无法区分):单词硬失败→WARNING+中止剩余词
   (rate_limited 禁重试);单词零产出→`_probe_empty` 裸探测复核;
2. 整轮零结果时 `_probe_empty` 把"没人发资源 / 被贴吧挡了"分开
   (过 `_unwrap` 的裸探测,被挡就上抛走告警链)。
"""
from __future__ import annotations

import random
import re
import time

from app.adapters.base import (PlatformAdapter, PublishResult, WarmAction,
                               register)
from app.infra.browser import WallBlocked, first_hit
from app.infra.tieba_slider import WALL_MARKERS, is_wall
from vendor._compat import get_logger

logger = get_logger(__name__)

#: ★ 逐词采集循环的词间请求间隔(秒,2026-10-18 待办⑥)。与 vendor 搜索
#:   循环内的 `_GAP` 同值(2.0):循环搬进适配器后,这个礼貌间隔跟着搬 ——
#:   私有名不跨 vendor 边界 import(上游一改就断),在这里显式留一份。
_KW_GAP = 2.0
#: ★ 间隔抖动幅度(2026-10-23 夜审第 3 轮):固定 2.0s 是**机器特征** ——
#:   平台侧看到的是"每 2.000 秒准一次"的节律器。与退避重试
#:   (scheduler:"抖动:禁止固定间隔")、cron jitter 同一条纪律:乘一个
#:   均匀抖动,均值不变、礼貌幅度不放宽,只把节律打散。
#:   vendor 里的 `_GAP` 循环已不触发(逐词化后它的 i 恒 0),间隔责任
#:   全在本循环 —— 别以为"vendor 那份还在管"。
_KW_GAP_JITTER = 0.2


#: 回帖正文硬闸（第三方贴吧实现的实证约束，见 `comment()` 内注释）。
#: ★ 下限 4 不是"最少写 4 个字"的洁癖：贴吧对 1~3 字的回复（"顶"/"好"）
#:   走的是另一条短回复通道，内容门禁拦不住那种灌水形态；我方一律写有
#:   信息量的回复，低于 4 字多半是被截断或拼接失败，本地挡下比发出去好。
_REPLY_MIN_CHARS = 4
_REPLY_MAX_CHARS = 400
_REPLY_URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)


def _reply_body_guard(text: str) -> str:
    """回帖正文格式闸。返回空串=放行，否则返回**可读的本地驳回原因**。

    ★ 不在这里剥链接、不截断正文 —— 那是"悄悄改内容"，读者看到的和
      素材对不上；应当显式驳回，让上层换一条能发的回复。
    """
    s = (text or "").strip()
    if not s:
        return "正文为空"
    n = len(s)
    if n < _REPLY_MIN_CHARS:
        return f"正文 {n} 字 < 下限 {_REPLY_MIN_CHARS}"
    if n > _REPLY_MAX_CHARS:
        return f"正文 {n} 字 > 上限 {_REPLY_MAX_CHARS}"
    if _REPLY_URL_RE.search(s):
        return "正文含外链（贴吧回帖不支持，改回一楼带链）"
    return ""


# ============================ 浏览器发帖元素选择器 ============================
# ★ 贴吧前端改版必漂。这里全是**多候选**,命中不了就诚实失败 + 截图,
#   绝不猜一个出来假装能用。现场校准(真号跑一次,报告每个候选的命中情况):
#     python tools/browser_probe.py --platform tieba --account N --forum 考研吧
#   校准完把命中的那个提到列表最前面即可,不用动流程代码。

#: 吧页"发表新帖"入口。★ 2026-11-04 新版 UI 实证:入口按钮文案是
#:   **「+ 发贴」**(顶栏与吧头横幅各一枚,"贴"不是"帖"),旧版
#:   `j_thread_post_btn` / `tb-post-btn` 全部失配。`text=发贴` 是子串
#:   匹配,DOM 顺序上顶栏按钮在最前,先命中它;旧选择器留作旧 UI 兜底。
_ENTRY_SELECTORS = ("text=发贴", "a.j_thread_post_btn", ".tb-post-btn",
                    "a:has-text('发表新帖')", "text=发表新帖")
#: 标题输入框。★ 2026-11-04 新版编辑器是 **Quill**(实测 dump):标题也是
#:   contenteditable 的 `.ql-editor`,靠 `data-placeholder` 区分
#:   ("必填，请输入帖子标题(5-31个字)")。旧版 input 选择器留作兜底。
_TITLE_SELECTORS = (".ql-editor[data-placeholder*='标题']",
                    "input[placeholder*='帖子标题']",
                    "input.j_editor_title", ".tb-editor-title input",
                    "input[name='title']", "input[placeholder*='标题']")
#: 正文区。★ 同上:Quill 正文也是 .ql-editor,placeholder 含"正文"。
#:   `div[contenteditable='true']` 只能垫底 —— 新版页面里第一个
#:   contenteditable 是**标题**,裸用会把标题当正文。
_BODY_SELECTORS = (".ql-editor[data-placeholder*='正文']",
                   ".tb-editor-editarea", "#j_editor_body",
                   ".editor-content", "div[contenteditable='true']")
#: 发表按钮。★ 新版按钮文案是「**发布**」(旧版"发表")。
#:   ★ 必须用**精确文本** `text="发布"`:弹窗顶部有「发布到吧」标签
#:   (SPAN.item-title),子串匹配 `text=发布` 会先命中它,点了没反应。
_SUBMIT_SELECTORS = ('text="发布"', "button:has-text('发布')", "a.j_submit",
                     ".tb-editor-submit", "text=发表")
#: ★ 编辑器"真的开了"的**强特征**。新版 Quill 的标题区与正文区各带一枚
#:   `data-placeholder`,这两条只在编辑弹窗挂载后才存在。
#:
#: ★ 绝对不许拿裸 `div[contenteditable='true']` 判"编辑器已开"(2026-11-12):
#:   吧页/浮层里任何可编辑元素都会命中它,于是"点了入口但弹窗没起来"会被
#:   判成"编辑器已开",后续流程带着错误前提去找标题框,必然报
#:   「编辑器已开但找不到标题输入框 —— 选择器需校准」。
#:   11-11 14:31 的截图是铁证:画面里**还是吧页,编辑器根本没开**,
#:   错误却写"正文区在" —— 归因把真凶(入口没点开)栽给了选择器。
#:   诊断错一次,人就去改一次好选择器,越改越坏。
_EDITOR_MARKERS = (".ql-editor[data-placeholder*='标题']",
                   ".ql-editor[data-placeholder*='正文']")

#: 编辑器"在不在"的快速判定时长(毫秒)。元素已渲染时 `wait_for_selector`
#: 立刻返回,只有**不存在**才走满这个时长 —— 所以它是"不存在"的成本上限。
#: ★ 不要写 0:Playwright 的 `timeout=0` 是**禁用超时(无限等)**,不是
#:   "立即查一次"。这个坑写在这里,免得下次有人为了"快"改成 0 把会话挂死。
_EDITOR_CHECK_MS = 900

#: 回帖框
_REPLY_SELECTORS = (".j_reply_editor", ".tb-reply-editor",
                    "div[contenteditable='true']", "#j_reply_body")
#: 回帖提交
_REPLY_SUBMIT_SELECTORS = ("a.j_submit_post", ".tb-reply-submit",
                           "button:has-text('回复')", "text=回复")

#: 「发布到吧」搜索框(2026-11-04 #14 实测):编辑器有两种开法 ——
#:   吧头/吧页上下文进入会**预选吧**;顶栏「+ 发贴」进入是**通用模式**,
#:   吧是空的,点发布被校验卡住("选择发布的吧"红框,弹窗不关、无 toast,
#:   表现就是"没等到帖子页"还查不到帖子)。所以编辑器打开后**必须确保
#:   吧已选中**:搜索框输入吧名 → 点精确匹配的选项。重复选同一个吧无害。
_FORUM_SEARCH_SELECTORS = ("input[placeholder='选择吧']",)

#: 点发表后等跳转到 /p/{tid} 的秒数。★ 做成模块常量(而不是写死在函数里),
#:   是为了让冒烟测试能把它压到 1s —— 否则测"没跳转 → 不假成功"要真等 25s
_POST_WAIT_S = 25

#: ★ 协议预检超时(秒)。预检 = get_self_info + get_fid 两个轻量请求,
#:   走该号绑定的出口;25s 与 _probe_empty 的 30s 同量级,够了。
_PRECHECK_TIMEOUT_S = 25

#: ★ 百度安全验证(滑块)墙的页面特征(2026-11-04 首帖 #14 真号实证):
#:   出口 IP 被风控标记时,吧页**整个被验证页盖住**,发帖入口当然一个都
#:   找不到 —— 这时报"选择器需校准"是**误诊**,会把人引去改选择器,
#:   而真正该做的是换干净出口。识别依据:验证页标题/按钮文案是稳定特征
#:   (页面标题"百度安全验证",滑块槽提示"滑动完成拼图")。
#: ★ 2026-11-25 起**单一来源**在 `app.infra.tieba_slider.WALL_MARKERS`:
#:   求解器也靠这组文案判"过没过",两边各写一份必然漂移(一边判墙、
#:   另一边判没墙,求解成功也会被当成失败)。
_SLIDER_MARKERS = WALL_MARKERS


def _editor_open(s, timeout: int = 8000) -> bool:
    """发帖编辑器是否**真的挂载**(标题区或正文区的 placeholder 命中)。

    ★ 判据只认 `_EDITOR_MARKERS`,不认裸 `div[contenteditable]` —— 理由见
      那组常量的注释。`timeout` 给 0 就是纯查一次不等待。
    """
    return bool(first_hit(s, _EDITOR_MARKERS, timeout=timeout))


def _slider_hit(s) -> bool:
    """当前页面是不是被百度安全验证(滑块)墙盖住了。

    ★ 读 DOM 文本判,不用 wait_for(`text=` 选择器在这种整页拦截上
      反而慢);任何一处特征命中即判定。读不到页面(浏览器已关等)
      一律 False —— 判定失败不许反过来制造"被拦"假象。
    """
    try:
        html = s.page.content() or ""
    except Exception:  # noqa: BLE001
        return False
    return is_wall(html)


def _try_clear_wall(s, retry_url: str) -> dict:
    """撞墙后**就地解一次**拼图，返回求解器的结果字典。

    ★ 2026-11-25:这一步以前不存在 —— 撞墙一律判 `env:` 失败、立 4h 冷却。
      而 `tools/tieba_slide_solve.py` 早就能解（ONNX 缺口 + 拟人轨迹），
      只是没接进主流程。墙在这里是**可解的一次性挑战**，不是账号判罚。

    纪律：
    - 只解一次，不连环拖（连拖把出口打得更脏，且票据多半一次性失效）。
    - 解完不管成不成，都**重新进一次目标页**再判定 —— 求解器报 ok 也只代表
      "验证页像过去了"，真正能不能干活要页面说了算。
    - `retry_url` 由调用方给：发帖是 `f?kw=吧名`，回帖是 `p/{tid}`。
      统一成一个参数，免得两处各写一遍 goto 逻辑。
    """
    from app.infra.tieba_slider import solve

    res = solve(s.page)
    logger.info("贴吧撞墙后求解:%s dx=%.0f conf=%.2f 截图=%s",
                res.get("note"), res.get("dx") or 0, res.get("confidence") or 0,
                res.get("shot") or "-")
    if not res.get("ok"):
        return res
    s.human_pause(0.8, 1.6)
    if _slider_hit(s):
        if not s.goto(retry_url):
            res["ok"] = False
            res["note"] = "求解通过但目标页打不开(出口瞬断)"
            return res
        s.human_pause(0.8, 1.8)
        res["ok"] = not _slider_hit(s)
        if not res["ok"]:
            res["note"] = "求解后重新进目标页仍被拦(票是一次性的/出口仍脏)"
    return res


def _await_thread_url(s, timeout: int = _POST_WAIT_S) -> tuple[str, str]:
    """发表后等跳转到 `/p/{tid}`。等不到返回 `("", "")` ——
    ★ "没等到"≠"发失败",但**绝不许当成发成功**:假成功会让人继续烧号。"""
    from app.infra.browser import await_url

    return await_url(s, r"/p/(\d+)", timeout=timeout)


def _unwrap(resp):
    """★ aiotieba 响应 → 有错就抛(第 8 轮夜审,错误传播的唯一入口)。

    `handle_exception` 的契约:方法失败时不抛异常,而是返回空对象并把
    异常塞进 `.err`(BoolResponse/Posts/... 都带这个字段)。
    `bool(resp)` 只会告诉我们"失败了",失败原因(服务端中文消息,
    如"您操作的频率过快")被丢进垃圾桶 —— 而 `AccountHub.from_error`
    全靠消息里的关键词映射 rate_limited/need_verify,吞了就永远 unknown。

    读响应**必须**过这个函数(或等价检查),例外只有明确想忽略错误的调用点,
    且要在注释里写清为什么。
    """
    err = getattr(resp, "err", None)
    if err is not None:
        raise err


@register
class TiebaAdapter(PlatformAdapter):
    platform = "tieba"

    # ---------------- 采集 ----------------

    def search(self, keywords: list[str], cookie: str = "",
               limit: int = 20, account=None, pages: int = 1,
               rn: int = 20) -> list[dict]:
        """★ 匿名可用,不需要 BDUSS。盘链只在**首楼全文**里,必须取详情。

        `account` 传了就走该号绑定的出口;不传 = 匿名本机出口(采集默认这样跑)。
        `pages` / `rn` 来自 `collect_pages` / `collect_rn`。

        ★ 2026-10-18 待办⑥:逐词搜索循环**搬进了本方法**。vendor 禁改,而
        它的 `_search_async` 把 `.err`(限流/服务端错误)读成 0 条 —— 以前
        一次调用搜全部词,**部分关键词被挡**与"没人发资源"长得一模一样,
        静默丢一个词的采集面(只有整轮全空时才复核得出来)。现在:
        · 逐词调用 vendor,单个词**硬失败**(网络/依赖)→ 记 WARNING 并
          **中止剩余词**(rate_limited 禁重试:被挡了还接着采剩下几个词
          是锤平台),已采到的词数据照常返回;整轮因此零数据时,把硬失败的
          真实原因原样上抛(不再补探测锤第二遍);
        · 单个词零产出(无异常,vendor 吞了 `.err`)→ 补一次裸探测
          (`_probe_empty`)把"被挡"与"真没结果"分开:被挡记 WARNING
          (该词本轮无覆盖),真空是合法答案;
        · 跨词去重按 url(vendor 原来在它的循环里按 tid 去重,逐词后
          这活搬到这层);
        · 详情预算按词均分(`detail_limit=limit//词数`):与原来"全部候选
          共用 limit 个详情位"同量级,别为逐词放大最贵的详情请求。
        """
        from vendor.tieba_search import TiebaSearchError
        from vendor.tieba_search import search as _vendor_search

        # ★ 零结果复核(第 9 轮夜审):vendor 的 `_search_async` 没接 `.err`,
        #   限流/服务端失败会被读成 0 条 —— 违反它自己的纪律 1,也正是
        #   `harvester` 纪律 1("硬失败必须抛,不能返回 0 条冒充没人发资源")
        #   要防的假阴性。vendor 禁改,在这里包一层:零结果正是歧义场景,
        #   补一次裸探测把"没人发资源"和"被贴吧挡了"分开(见 `_probe_empty`)。
        kws = [str(k).strip() for k in (keywords or []) if str(k or "").strip()]
        # ★ 贴吧是 aiotieba 协议路,UA 由 aiotieba 自己管;我们能控的是**出口**
        ctx = self.ctx(account)
        rows: list[dict] = []
        seen: set[str] = set()
        attempted: set[str] = set()
        failed: set[str] = set()
        hard_err: TiebaSearchError | None = None
        # 详情预算按词均分:单关键词时等于 limit(与旧行为一致)
        per_kw_detail = max(1, limit // len(kws)) if kws else limit
        for i, kw in enumerate(kws):
            if i:
                # ★ 抖动后的礼貌间隔(第 3 轮):0.8~1.2 倍基值,均值仍是
                #   _KW_GAP;固定值是机器特征,见常量处注释。
                time.sleep(_KW_GAP * random.uniform(1.0 - _KW_GAP_JITTER,
                                                    1.0 + _KW_GAP_JITTER))
            attempted.add(kw)
            try:
                part = _vendor_search([kw], pages=pages, rn=min(rn, 50),
                                      detail_limit=per_kw_detail,
                                      proxy_url=ctx.proxy_url)
            except TiebaSearchError as exc:
                logger.warning(
                    "贴吧采集关键词 %r 硬失败(%s),中止剩余 %d 个词;"
                    "已采到 %d 条照常返回", kw, str(exc)[:120],
                    len(kws) - i - 1, len(rows))
                failed.add(kw)
                hard_err = exc
                break
            for r in part:
                url = (r.get("url") or "").strip()
                if url and url not in seen:
                    seen.add(url)
                    rows.append(r)

        if not rows:
            # 整轮零。两种零要分开:
            # · 有词**硬失败**过(网络/依赖):原因已经在手,别再用探测锤一遍
            #   (rate_limited 禁重试),把真实错误原样上抛走告警链;
            # · 全是"零产出无异常"(vendor 吞 .err 或真没人发):歧义场景,
            #   复核第一个**尝试过**的词 —— 被挡就上抛,真没结果静默返回
            #   (空是合法答案)。
            if hard_err is not None:
                raise hard_err
            if kws:
                probe_kw = next((k for k in kws if k in attempted), "")
                if probe_kw:
                    self._probe_empty(probe_kw, ctx.proxy_url)
        else:
            # ★ 部分词零产出(2026-10-18 待办⑥):只复核**尝试过、没硬失败**的
            #   零产出词 —— 硬失败的词原因已知(再探测=锤平台),没试过的词
            #   不探测(被挡还拿探测锤剩余词是反风控)。
            #   被挡 → WARNING(该词本轮无覆盖);真空 → 静默。
            got = {str(r.get("keyword") or "") for r in rows}
            for kw in kws:
                if kw in got or kw not in attempted or kw in failed:
                    continue
                try:
                    self._probe_empty(kw, ctx.proxy_url)
                except Exception as exc:  # noqa: BLE001 - 单词失败不拖垮整轮
                    logger.warning(
                        "贴吧关键词 %r 零结果且复核被挡(疑限流/风控),"
                        "该词本轮无采集覆盖:%s", kw, str(exc)[:120])

        for r in rows:
            r.setdefault("platform", "tieba")
            r.setdefault("pan_links", [r["pan_link"]] if r.get("pan_link") else [])
        return rows

    def _probe_empty(self, keyword: str, proxy_url: str = "") -> None:
        """零结果复核(第 9 轮夜审;vendor `.err` 断裂的 app 侧包一层)。

        vendor 的搜索吞 `.err` ⇒ 限流也返回空列表。而空列表既是合法答案
        ("没人发资源"),又是故障假阴性("被贴吧挡了") —— 两者长得一样。
        这里补一次**过 `_unwrap` 的裸探测**:`.err` 非空(限流/验证码/
        服务端错误)就转成 `TiebaSearchError` 上抛 —— 与 vendor 模块自己
        的错误契约**同一类型**,harvester → 调度任务 → `collect:tieba`
        告警的处置链原样生效;真的没结果就静默返回(空是合法答案)。

        ★ 调用方(2026-10-18 待办⑥起):`search()` 的逐词循环 —— 整轮零
        时复核第一个尝试过的词(被挡→上抛),部分词零产出时逐词复核
        (被挡→WARNING,该词本轮无覆盖)。成本模型:每个零产出词 +1 次
        匿名探测;采集是低频定时任务,这个量级可接受,若以后关键词数
        大涨再 revisit 这个取舍。
        """
        from vendor._compat import run_async
        from vendor.tieba_search import TiebaSearchError

        async def _probe():
            async with self._client("", proxy_url) as client:
                res = await client.search_global(keyword, pn=1, rn=20)
                _unwrap(res)
                return list(res)

        try:
            run_async(_probe(), timeout=30)
        except ImportError as exc:                      # 依赖没装 —— 说清怎么装
            raise TiebaSearchError(
                "未安装 aiotieba(`pip install aiotieba`)", kind="dependency") from exc
        except Exception as exc:  # noqa: BLE001 - .err 上抛后在这里转成契约类型
            raise TiebaSearchError(
                f"贴吧搜索失败({type(exc).__name__}):{str(exc)[:140]}",
                kind="api") from exc

    # ---------------- 发布 ----------------

    def publish(self, account, title: str, body: str,
                target: str = "") -> PublishResult:
        """发主题帖(浏览器通道)。`target` = 吧名。

        ★ 2026-10-18 路线改判:原计划"自研协议"(web `tbs` + 表单签名),
        但贴吧新版发布带 **`_BSK`** —— 页面 JS 采集 34 项浏览器行为特征后
        生成,**不是签名算法**:公开复算实现即使字节不差,实测仍 100% 被判
        机器人(见开发文档第 8 节)。所以发布改走真浏览器:参数由页面自己
        生成,我们只负责"像人一样操作"。

        ★ 选择器是**需真号校准**的部分(贴吧前端改版必漂),命中不了就
        **诚实失败 + 截图**,绝不假成功。校准:
        `python tools/browser_probe.py --platform tieba --account N --forum 考研吧`
        """
        forum = (target or "").strip()
        if not forum:
            return PublishResult(False, error="贴吧发帖缺吧名(target)")
        if not self._bduss(account):
            return PublishResult(False, error="缺 BDUSS 凭据", needs_human=True)
        # ★ 协议预检(2026-11-04):凭据失效/目标吧不存在,进浏览器前挡下。
        #   预检失败同样 needs_human=True(不猜它是不是账号的错,让
        #   AccountHub.from_error 靠错误文案里的关键词去映射)。
        pre = self._precheck(account, forum)
        if pre is not None:
            return PublishResult(False, error=pre, needs_human=True)

        # ★ 2026-11-12 协议主路:App 协议 `/c/c/thread/add?cmd=309730`,
        #   全程无 `_BSK`。实测一次成功(tid=11189458738),耗时约 2s,
        #   对比浏览器路的 40s 起步且频繁失败,这条才是主路。
        #   返回 None = 这条路这次不可用(异常),再交给浏览器兜底。
        via_proto = self._publish_via_protocol(account, forum, title, body)
        if via_proto is not None:
            return via_proto

        try:
            from app.infra.browser import BrowserUnavailable, open_session
        except ImportError as exc:  # pragma: no cover
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)
        try:
            with open_session(account, platform="tieba") as s:
                return self._publish_in(s, forum, title, body)
        except BrowserUnavailable as exc:
            # ★ 环境问题是环境问题,**不是账号的错** —— 不许记到账号头上
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)

    def _publish_in(self, s, forum: str, title: str, body: str) -> PublishResult:
        """浏览器里走完一次发帖。每一步命中不了都**带着截图**失败。"""
        from urllib.parse import quote

        s.move_mouse()
        s.human_pause(0.8, 2.0)

        # ★ 归因按**原因码**分(2026-11-11):以前 connection closed / 滑块墙 /
        #   入口没找到三种情况都报"没找到发帖入口(选择器需校准)",排查会
        #   整个走错方向。现在各报各的。
        why = self._open_editor(s, forum)
        # ★ 2026-11-12 改归因：滑块墙是**出口 IP** 被百度标记，不是
        #   账号被判罚。以前这条带 `risk:` 且 needs_human=True——
        #   而 ERROR_MAP 里 `"验证"` 命中 need_verify，于是「飞鱼知州」
        #   上午 11:31 撞墙、11:42 协议路照样发帖成功，账号却卡在
        #   need_verify 里再也不出来（need_verify 不在 HARMFUL_STATES，
        #   recover_expired 永不回收 = 永久停摆）。
        #   现在走 `env:` 前缀：不动状态机、不扣暖分、等出口轮换。
        #   任务本身仍 failed（不重排 —— 反复开浏览器比失败更像脚本）。
        # ★ 2026-11-25 **先自愈再上报**：撞墙不再直接判死，就地解一次
        #   拼图（`_try_clear_wall`）。理由：同一个墙在
        #   `tools/tieba_slide_solve.py` 眼里是"可解的题"（ONNX 缺口
        #   conf≈0.95 + 拟人轨迹），在主流程里却是 4h 停摆 ——
        #   同一件事两种处置，说明是链路缺一步，不是墙不可解。
        #   解不掉才记 `env:`：那时才是真的"出口脏、等轮换"。
        # ★ 这个分支必须在 `if why:` **之前**独立处理：解墙成功后 `why`
        #   会变成 `""`，若还留在 `if why:` 块里，会一路落到下面的
        #   "入口没找到"分支，把一次成功的自愈报成选择器漂移。
        if why == "wall":
            gated = _try_clear_wall(
                s, f"https://tieba.baidu.com/f?kw={quote(forum)}")
            if gated.get("ok"):
                why = self._open_editor(s, forum)
                if not why:
                    logger.info("贴吧撞墙已自愈(解滑块通过),继续发帖流程")
            if why == "wall":
                shot = s.screenshot("slider-wall")
                note = gated.get("note") or "未尝试"
                # ★ 2026-12-03 归因纠正(实测三条,别再写成"出口 IP 被标记"):
                #   ① 本机济南联通家宽 / tx02 广州电信 / tx01 上海电信 三条
                #      出口**全部**跳验证；
                #   ② 同一出口上**匿名、无 cookie** 的浏览器与 curl_cffi
                #      (Chrome TLS 指纹) 同样 403 —— 不是账号被罚；
                #   ③ 同一时刻 App 协议接口(自读/查吧/取 tbs)**全部正常** ——
                #      只有网页 HTML 通道被挑战。
                #   ⇒ 换代理、等"出口轮换"都无效(11-21 起反复撞墙就是证据)。
                #   实证有效解:人工过一次验证,凭证写回账号 storage_state 后
                #   浏览器与协议路**同时**恢复(12-03 人工过关后 errno=0 发帖成功,
                #   tid=11255526486,新会话也不再弹墙)。
                return PublishResult(
                    False, needs_human=False,
                    error=f"env:网页通道被百度安全验证拦截(账号与出口均未被封:"
                          f"匿名访问同样跳验证、App 协议接口正常,只有网页 HTML "
                          f"被挑战);自动解滑块未成功({note});"
                          f"需人工过一次验证,过后凭证写回账号档案,"
                          f"浏览器与协议路同时恢复 —— "
                          f"python tools/tieba_wall_probe.py "
                          f"--account {getattr(account, 'id', '?')} "
                          f"--forum {forum} --keep 300 --clear-wall;"
                          f"截图 {shot}")
        if why:
            if why == "net":
                # 不是选择器、不是账号问题 —— 出口连接被断,已自动重试一次。
                # needs_human=False:交给调度器稍后重试,别让人去改选择器。
                return PublishResult(
                    False, needs_human=False,
                    error="贴吧吧页连接被重置(net::ERR_CONNECTION_CLOSED,"
                          "出口瞬断,已重试 1 次)—— 不是选择器问题,"
                          "与账号状态无关,等出口恢复后重试即可")
            shot = s.screenshot("no-editor")
            return PublishResult(False, needs_human=True,
                                 error=f"入口没找到(连接正常、也非滑块墙,"
                                       f"是选择器真的漂了,截图 {shot})")
        # ★ 通用发贴模式没预选吧(见 _FORUM_SEARCH_SELECTORS 注),必补一步
        if not self._ensure_forum(s, forum):
            shot = s.screenshot("no-forum")
            # ★ 分因(2026-11-12):`_forum_selected` 现在要求编辑器在,
            #   所以"没选中吧"必须先排除"编辑器已经没了" —— 两件事的处置
            #   完全不同:一个要去查下拉选择器,一个是弹窗塌了重来。
            if not _editor_open(s, timeout=1200):
                self._dismiss_editor(s)
                return PublishResult(
                    False, needs_human=False,
                    error=f"env:编辑器在选吧阶段就消失了(弹窗塌了,未进入填写)。"
                          f"不是选择器问题,与账号状态无关(截图 {shot})")
            return PublishResult(False, needs_human=True,
                                 error=f"编辑器里没选中吧({forum})"
                                       f"(下拉选择失败,截图 {shot})")
        s.human_pause(0.6, 1.5)
        # ★ 先取选择器再输入:拿不到就别拿空串去 wait(白等 10s 超时)
        tsel = first_hit(s, _TITLE_SELECTORS)
        if title and not tsel:
            # 编辑器已挂载,但标题框找不到 —— 与连接/墙无关,
            # 是编辑器改版或渲染未完成。再等一轮(编辑器两块区的渲染有先后)
            s.human_pause(0.8, 1.6)
            tsel = first_hit(s, _TITLE_SELECTORS)
        if title and not tsel:
            shot = s.screenshot("no-title")
            # ★ 2026-11-12 纠错:这里以前无条件写"编辑器已开(正文区在)"。
            #   11-11 14:31 的截图证明那句话是**编的** —— 画面还是吧页,
            #   编辑器根本没开,"正文区在"来自裸 `div[contenteditable]` 的误命中。
            #   现在先验编辑器,再决定这句话怎么写,并顺手关掉残留弹窗。
            still = _editor_open(s, timeout=1500)
            self._dismiss_editor(s)
            if still:
                return PublishResult(
                    False, needs_human=True,
                    error=f"编辑器在,但标题输入框一个候选都没命中 "
                          f"—— 是选择器需要按新 DOM 校准(截图 {shot})")
            return PublishResult(
                False, needs_human=False,
                error=f"env:编辑器打开后又塌了(没进入填写阶段),"
                      f"不是选择器问题,与账号状态无关(截图 {shot})")
        if title and not s.human_type(tsel, title):
            shot = s.screenshot("no-title")
            self._dismiss_editor(s)
            return PublishResult(False, needs_human=True,
                                 error=f"标题框找到了({tsel})但输入失败 "
                                       f"(可能被遮罩挡住;截图 {shot})")
        s.human_pause(0.3, 1.0)
        bsel = first_hit(s, _BODY_SELECTORS)
        if not bsel or not s.human_type(bsel, body):
            shot = s.screenshot("no-body")
            self._dismiss_editor(s)
            return PublishResult(False, needs_human=True,
                                 error=f"填不进正文(截图 {shot})")
        s.move_mouse()
        s.human_pause(1.0, 2.5)

        btn = first_hit(s, _SUBMIT_SELECTORS)
        if not btn:
            shot = s.screenshot("no-submit")
            self._dismiss_editor(s)
            return PublishResult(False, needs_human=True,
                                 error=f"没找到发表按钮(截图 {shot})")
        try:
            s.page.click(btn)
        except Exception as exc:  # noqa: BLE001
            return PublishResult(False, error=f"点击发表失败:{exc}")
        # ★ 发布后的 8 秒是"结果窗口"(2026-11-04 #14 实测教训):弹窗一关
        #   什么都不留,toast 一闪就没了 —— 不当场抓,事后只能猜"吞了还是
        #   进了审核"。成功 toast 常见文案:发布成功/审核通过后展示/失败/
        #   违规/频率。抓到什么原样带进错误信息(或成功路径忽略)。
        toast = ""
        _end = time.time() + 8.0
        while time.time() < _end and not toast:
            try:
                toast = s.page.evaluate(
                    "() => { const rx = /发布成功|审核|失败|违规|频繁|成功|异常/;"
                    " const els = document.querySelectorAll('div,span,p');"
                    " for (const e of els) { if (e.childElementCount === 0) {"
                    " const t = (e.textContent || '').trim();"
                    " if (t && t.length <= 40 && rx.test(t)) return t; } }"
                    " return ''; }") or ""
            except Exception:  # noqa: BLE001
                toast = ""
            if not toast:
                s.human_pause(0.5, 1.0)
        shot2 = s.screenshot("after-submit")
        # ★ toast 里有"封禁"= 账号被吧务/平台封了(2026-11-04 #14 实证:
        #   toast「您的帐号涉及违规操作，现已被吧务团队封禁，可进行申诉。」)
        #   —— 硬失败(`banned:` 不在瞬时前缀里,不重排),再试就是拿头撞墙
        if "封禁" in toast or "违规" in toast:
            return PublishResult(False, needs_human=True,
                                 error=f"banned:账号被封禁(toast={toast};"
                                       f"截图 {shot2})")
        # ★ 发完会跳转到 /p/{tid};等不到就诚实报"结果未知",
        #   不许当成"发成功了" —— 假成功比失败危险得多(会继续烧号)
        url, tid = _await_thread_url(s, timeout=_POST_WAIT_S)
        if not tid:
            shot = s.screenshot("post-result")
            return PublishResult(False, needs_human=True,
                                 error=f"发表后没等到帖子页(结果未知;"
                                       f"toast={toast or '无'};"
                                       f"截图 {shot2} / {shot})")
        return PublishResult(True, url=url, tid=tid)

    def _dismiss_editor(self, s) -> None:
        """放弃这次发帖时把编辑器收掉(Esc ×2)。

        ★ 为什么这算风控(2026-11-12):开了帖子编辑器却什么都不发就走人,
          页面上会留下一次"进入创作态但零产出"的记录;连着几次(贴吧今天
          已经 4 次)就是很干净的脚本特征。失败处置里必须把界面退回原状,
          而不是留个半开的弹窗给下一次会话接着用。

        自身绝不抛:清理是尽力而为,不能把一次可归因的失败变成崩溃。
        """
        try:
            s.page.keyboard.press("Escape")
            s.human_pause(0.3, 0.8)
            s.page.keyboard.press("Escape")
            s.human_pause(0.4, 1.0)
        except Exception:  # noqa: BLE001 - 清理失败不影响失败结果
            pass

    def _open_editor(self, s, forum: str) -> str:
        """在吧页点开"发表新帖"编辑器。

        ★ 不猜"直达发帖页 URL" —— 没实证过的 URL 就是假配置。只走
        "进吧页 → 点入口",入口找不到就带着截图失败。

        返回 **失败原因码**(2026-11-11 改):`""` 成功 / `"net"` 连接被断 /
        `"wall"` 滑块墙 / `"entry"` 入口没找到。

        ★ 为什么要分原因:原来返回 bool,`goto` 失败和"选择器一个都没命中"
        走同一个 False,调用方只能报"没找到发帖入口(选择器需校准)"。
        11-11 实测 `net::ERR_CONNECTION_CLOSED`(出口瞬断)时,现场看到的
        就是这句 —— **归因指向选择器,而真凶是网络**,排查会整个走错方向
        (我当天就差点去改选择器)。错误信息误导比没有错误信息更贵。
        """
        from urllib.parse import quote

        url = f"https://tieba.baidu.com/f?kw={quote(forum)}"
        # ★ 连接类失败重试一次(2026-11-11 实证):出口偶发 RST,冷却几分钟
        #   就恢复。重试只对 `net` 做 —— 滑块墙重试只会加重风控,入口没找到
        #   重试也是白等(那次 4 个候选 × 4s 已经耗掉 16s)。
        for attempt in range(2):
            if s.goto(url):
                break
            if attempt == 0:
                logger.warning("贴吧吧页连接失败(第 1 次),%.0fs 后重试",
                               random.uniform(3, 7))
                time.sleep(random.uniform(3, 7))
                continue
            return "net"
        s.human_pause(0.8, 1.8)
        # ★ 滑块墙提前止损(2026-11-04):被百度安全验证盖住时,后面的
        #   入口选择器候选全是白试(每个 4s×4 个 + 编辑器等 8s ≈ 白耗 20s),
        #   还可能在验证页上乱点。直接交回调用方,由它判墙报真实原因。
        if _slider_hit(s):
            return "wall"
        for sel in _ENTRY_SELECTORS:
            try:
                if not s.wait_for(sel, timeout=4000):
                    continue
                s.page.click(sel)
                s.human_pause(1.0, 2.0)
                # ★ 成功判据 = 编辑器强特征命中,不是"页面上有可编辑元素"
                #   (2026-11-12:裸 contenteditable 会让"点了没反应"变成
                #   "编辑器已开",后续所有归因跟着错)。
                if _editor_open(s, timeout=8000):
                    return ""
            except Exception:  # noqa: BLE001 - 候选逐个试,失败就换下一个
                continue
        return "entry"

    def _forum_selected(self, s) -> bool:
        """「发布到吧」是否已选中。

        ★ 判据 = `input[placeholder='选择吧']` **不存在或不可见**(2026-11-04
          实测两种模式:预选模式下这个输入框整个不在 DOM 里;选中后也会消失)。
          判定失败按"未选中"处理 —— 保险方向是再走一遍选择,不是裸放行。

        ★ 2026-11-12 补前提:**编辑器得先开着**。没开编辑器时"选择吧输入框
          不存在"恒成立,旧实现据此返回 True(误判"已选中"),流程于是带着
          "吧已选"的错误前提往下走,最后把"编辑器没开"报成"标题框找不到"。
          "不存在"只有在"该存在的东西在"的前提下才能读成"已完成"。
        """
        if not _editor_open(s, timeout=_EDITOR_CHECK_MS):
            return False
        try:
            return not s.page.is_visible("input[placeholder='选择吧']")
        except Exception:  # noqa: BLE001
            return False

    def _ensure_forum(self, s, forum: str) -> bool:
        """编辑器里确保「发布到吧」= `forum`(2026-11-04 #14 实测补)。

        编辑器有两种开法,且**随机出现**(同一入口两次不一样):
        - 预选模式:吧已带值,`选择吧` 搜索框不在 DOM —— `_forum_selected`
          直接放行;
        - 通用模式:吧是空的,点发布被校验卡住("选择发布的吧"红框,
          弹窗不关、无 toast,症状是"没等到帖子页"还查不到帖子)。
        通用模式的吧选择器是**搜索式下拉**:输入吧名 → 等选项 →
        Enter 兜底 + 点选项,每轮之间用 `_forum_selected` 验收,最多 3 轮。
        选不上(吧名搜不到/被风控)→ False,由调用方带截图失败 ——
        绝不带空吧点发布。
        """
        if self._forum_selected(s):
            return True
        box = first_hit(s, _FORUM_SEARCH_SELECTORS, timeout=4000)
        if not box:
            # 既不是可搜索的空框,也不满足"已选中"判据 —— 保守失败
            return False
        opt = f'text="{forum}"'
        for _ in range(3):
            try:
                s.page.click(box)
                s.human_pause(0.3, 0.8)
                s.page.fill(box, "")          # ★ 先清空:重试时不能叠字
                s.page.type(box, forum, delay=random.randint(60, 150),
                            timeout=10_000)
                s.human_pause(0.6, 1.4)
                if not s.wait_for(opt, timeout=5000):
                    logger.warning("吧选项没出现(%s),可能真没有这个吧", forum)
                    return False
                # ① 键盘 Enter(更"人",不中就算了)
                try:
                    s.page.press(box, "Enter")
                except Exception:  # noqa: BLE001
                    pass
                s.human_pause(0.4, 1.0)
                if self._forum_selected(s):
                    return True
                # ② force 真鼠标点击(2026-11-04 实证:下拉选项对 Playwright
                #    常规 click 不响应 —— publisher-warp 遮罩拦截/事件绑在
                #    mousedown;force 跳过 hit-test 发完整 mousedown/mouseup,
                #    一次命中。JS el.click() 只发 click 事件也不行。)
                s.page.locator(opt).first.click(force=True)
                s.human_pause(0.5, 1.2)
                if self._forum_selected(s):
                    return True
            except Exception as exc:  # noqa: BLE001
                logger.warning("选吧第 %d 轮失败:%s", _, exc)
            # 输入框若已被上一轮选中而消失,box 选择器会失配 —— 重新找
            box = first_hit(s, _FORUM_SEARCH_SELECTORS, timeout=2000)
            if not box:
                return self._forum_selected(s)
        return self._forum_selected(s)

    def _reply_via_protocol(self, account, tid: str,
                            text: str) -> PublishResult | None:
        """App 协议回帖（2026-11-18 打通）。

        `None` = 这条路这次用不了（网络/反查不到吧/导入失败）→ 交浏览器；
        `PublishResult` = 服务端给了明确答复（含否定），不再回退。
        """
        try:
            from app.infra.tools_bridge import (EmptyContentError,
                                             classify_protocol_error,
                                             reply_sync)

            res = reply_sync(account.id, tid, text)
        except EmptyContentError as exc:
            # 内容问题不是通道问题：回退浏览器只会白开窗、多留一次发帖形态
            logger.warning("贴吧协议路拒绝（内容为空）：%s", exc)
            return PublishResult(False, needs_human=True, error=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.warning("贴吧回帖协议路不可用，回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None

        if res.get("ok"):
            pid = str(res.get("pid") or "")
            logger.info("贴吧回帖成功(协议路) tid=%s pid=%s", tid, pid)
            return PublishResult(True, url=res.get("url", ""), tid=tid)

        errno = res.get("errno")
        msg = (res.get("errmsg") or "").strip()
        reason = res.get("reason") or classify_protocol_error(errno, msg)
        logger.warning("贴吧回帖协议路被拒绝 errno=%s reason=%s msg=%s",
                       errno, reason, msg)

        # ★ 验证码 = 出口级（2026-11-12 实证）：同出口同一时刻只读全正常、
        #   养号 5/5 成功，只有"写"被要求验证。判成 need_verify 就是判无期。
        if reason == "captcha":
            # ★ 2026-11-28：protobuf 出码时 stk 填 field13 服务端不认（docs §23
            #   9 组排除），但**网页表单** `/f/commit/post/add` 是另一套校验，
            #   实证免验证码直接发成功。先降级走它，仍不行才记 retry-later。
            web = self._reply_via_web_form(account, tid, text)
            if web is not None:
                return web
            return PublishResult(
                False, needs_human=False,
                error=f"retry-later:出口被要求人机验证(errno={errno} {msg})"
                      f" —— 账号与登录态均正常,等出口轮换后重试"[:240])
        if reason == "banned":
            return PublishResult(False, needs_human=True,
                                 error=f"账号被封禁: errno={errno} {msg}"[:240])
        return PublishResult(False, needs_human=True,
                             error=f"协议拒绝 errno={errno} {msg}".strip()[:240])

    def _reply_via_web_form(self, account, tid: str,
                            text: str) -> PublishResult | None:
        """★ 网页表单回帖（`POST /f/commit/post/add`）—— 免验证码通道。

        2026-11-28 实证：同一账号、同一出口、同一时刻，App protobuf 回帖
        （`cmd=309731`）出 AIcode 验证码、stk 填 field13 服务端不认；而网页
        表单这条直接 `{"no":0,"err_code":0,"vcode":{"need_vcode":0}}` 成功，
        楼层立即可见。它走网页 cookie + tbs 表单校验，**不经过 protobuf 的
        stk 验签**，是绕开 field13 死结的正路。

        返回 `None` = 这条路这次也用不了（网络/异常/它自己也要验证码），交上层
        按原逻辑记 `retry-later:`；`PublishResult` = 服务端明确答复。
        """
        try:
            from app.infra.tools_bridge import reply_via_web_sync

            res = reply_via_web_sync(account.id, tid, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("贴吧网页表单回帖不可用: %s: %s",
                           type(exc).__name__, exc)
            return None

        if res.get("ok"):
            logger.info("贴吧回帖成功(网页表单) tid=%s pid=%s",
                        tid, res.get("pid"))
            return PublishResult(True, url=f"https://tieba.baidu.com/p/{tid}",
                                 tid=tid)

        if str(res.get("need_vcode")) in ("1", "True"):
            logger.warning("贴吧网页表单也要验证码 tid=%s md5=%s",
                           tid, str(res.get("vcode_md5") or "")[:12])
            return None

        logger.warning("贴吧网页表单被拒 no=%s err_code=%s error=%s",
                       res.get("no"), res.get("err_code"), res.get("error"))
        return PublishResult(
            False, needs_human=False,
            error=f"网页表单回帖失败 no={res.get('no')} "
                  f"{(res.get('str_reason') or res.get('error') or '')}".strip()[:240])

    def comment(self, account, tid: str, text: str,
                url_hint: str = "") -> PublishResult:
        """回帖 / 顶帖 —— **协议优先**（2026-11-18 打通 `cmd=309731`）。

        ★ 这条协议路是今天逆向出来的，不是"上游发版了"：
          老实现的报文 `tid=16 / kw=27` 两处字段号都错族（16 在 AddPost 里是
          `vcodeTag`，27 根本不是字段），所以历史上**每次都是 `errno=300000`**，
          被误记成"报文没对上、只能等抓包"。真正的字段是 `tid=45 / kw=30 /
          fromFourmId=44`。实测两次 `errno=0` 且楼层可见（pid 154155697222 /
          154155702548），见 `docs/reverse_spec_2026-11-18.md` §2.4。

        返回语义与发主题帖一致（三种必须分开，混了就罚错号）：
          - `None` 只在内部用 = 这条路这次用不了（网络/凭据/反查不到吧）→ 浏览器
          - `PublishResult` = 服务端给了明确答复，否定也不回退浏览器
            （再开浏览器只是把同一件事重做一遍，还多留一次失败形态）

        ★ 验证码（224011）是**出口级**，走 `retry-later:` 不动状态机 —— 见
          `_publish_via_protocol` 同一段注释与 `classify_protocol_error`。
        """
        tid = (tid or "").strip()
        if not tid.isdigit():
            return PublishResult(False, error=f"回帖缺 tid(拿到 {tid!r})")
        # ★ 正文闸（2026-11-30）：第三方贴吧实现（Nekomeow114/dsh-tieba-dive）
        #   的实证约束——正文 4~400 字、**不支持外链**。我方此前只有净化
        #   （`plain_text`），没有长度/链接硬闸，短回复和带链回复会被服务端
        #   静默丢掉或拦下，却记成"发布失败"去罚号。
        #   ★ 这是**内容格式**问题，不是账号问题：needs_human=False，不喂熔断。
        #   ★ 放在所有路径（协议/网页表单/浏览器）之前统一生效；养号 comment
        #   走 `warm_comment` 独立路径、不经过这里，别顺手把养号也闸了。
        bad = _reply_body_guard(text)
        if bad:
            logger.info("贴吧回帖正文不合要求，本地驳回（不罚号）: %s", bad)
            return PublishResult(False, needs_human=False, error=f"reply-body: {bad}")
        if not self._bduss(account):
            return PublishResult(False, error="缺 BDUSS 凭据", needs_human=True)

        proto = self._reply_via_protocol(account, tid, text)
        if proto is not None:
            return proto

        # ↓ 协议路"这次用不了"才走浏览器兜底（原逻辑，一个字不动）
        # ★ 协议预检(2026-11-04):回帖只查凭据,不依赖吧名。
        pre = self._precheck(account)
        if pre is not None:
            return PublishResult(False, error=pre, needs_human=True)
        try:
            from app.infra.browser import BrowserUnavailable, open_session
        except ImportError as exc:  # pragma: no cover
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)
        try:
            with open_session(account, platform="tieba") as s:
                if not s.goto(f"https://tieba.baidu.com/p/{tid}"):
                    return PublishResult(False, error=f"打不开帖子页:{tid}")
                s.move_mouse()
                s.human_pause(1.0, 2.0)
                if _slider_hit(s):
                    # ★ 2026-11-25 与发帖同一条自愈纪律：先就地解一次拼图，
                    #   解不掉才记 `env:`。回帖是高频动作，墙若一律判死，
                    #   一次出口被标记会把整个号的互动停 4h。
                    gated = _try_clear_wall(
                        s, f"https://tieba.baidu.com/p/{tid}")
                    if gated.get("ok"):
                        rsel = first_hit(s, _REPLY_SELECTORS)
                    if not gated.get("ok") or _slider_hit(s):
                        shot = s.screenshot("reply-slider-wall")
                        # 与发帖同一条归因纪律：滑块墙 = 出口被标记，不罚账号。
                        return PublishResult(
                            False, needs_human=False,
                            error=f"env:出口被百度安全验证拦截"
                                  f"(滑块墙,等出口轮换后自动恢复;"
                                  f"自动解滑块未成功({gated.get('note') or '-'});"
                                  f"截图 {shot})")
                else:
                    rsel = first_hit(s, _REPLY_SELECTORS)
                if not rsel or not s.human_type(rsel, text):
                    shot = s.screenshot("no-reply")
                    return PublishResult(False, needs_human=True,
                                         error=f"填不进回帖框(截图 {shot})")
                s.human_pause(0.8, 2.0)
                btn = first_hit(s, _REPLY_SUBMIT_SELECTORS)
                if not btn:
                    shot = s.screenshot("no-reply-submit")
                    return PublishResult(False, needs_human=True,
                                         error=f"没找到回帖提交按钮(截图 {shot})")
                s.page.click(btn)
                s.human_pause(2.0, 4.0)
                return PublishResult(True, url=f"https://tieba.baidu.com/p/{tid}",
                                     tid=tid)
        except BrowserUnavailable as exc:
            return PublishResult(False, error=f"浏览器通道不可用:{exc}",
                                 needs_human=True)

    # ---------------- 养号 ----------------

    async def _like_floor(self, client, tid: int) -> bool:
        """给某一层点赞（`agree` 必须带楼层 pid）。

        ★ 两个"业务否"不能当故障抛出去：
          - `3280001 您已经点过赞了` —— 这层赞过了，换一层即可；
          - `3280005 您点赞的贴子不存在` —— 主楼/话题 pid 不能走"赞楼层"。
          这两个错误码同时也说明**签名、tbs、通道全对**，只是对象不合适；
          把它们当异常上抛，`AccountHub.from_error` 会按 unknown 给账号记一次
          莫名冷却 —— 用一个"已经赞过"去罚号，是最典型的归因倒挂。
        """
        from aiotieba.exception import TiebaServerError

        used: list[int] = []
        for _ in range(2):
            pid = await self._pick_like_pid(client, tid, exclude=used)
            if not pid:
                logger.warning("贴吧点赞拿不到可赞楼层(tid=%s),跳过", tid)
                return False
            used.append(pid)
            try:
                resp = await client.agree(tid, pid=pid)
                _unwrap(resp)
                return bool(resp)
            except TiebaServerError as exc:
                code = int(exc.args[0]) if exc.args else 0
                if code in (3280001, 3280005):
                    logger.info("贴吧点赞 pid=%s 不可赞(errno=%s),换一层", pid, code)
                    continue
                raise
        return False

    async def _pick_like_pid(self, client, tid: int,
                             exclude: list[int] | None = None) -> int:
        """给点赞挑一个楼层 pid（`agree` 必须带 pid，否则服务端回 300000）。

        口径：
        - **不给自己点赞** —— 既是形态问题（真人很少赞自己刚发的帖），
          也避免"自赞"被计入刷量特征；
        - 挑不到别人的楼层就退回任意楼层（至少动作能完成）；
        - 拿不到任何 pid 返回 0，调用方跳过（不硬发）。

        ★ pid 是**楼层 id**（19 位长数字），不是楼层号。拿楼层号当 pid
          会得到 `3280005 您点赞的贴子不存在` —— 这个错误码本身就说明
          签名/tbs/通道全对，只是对象不对，别再把它读成"协议不可用"。
        """
        posts = await client.get_posts(tid, rn=10)
        _unwrap(posts)
        me = 0
        try:
            me = int(getattr(getattr(client.account, "user", None),
                             "user_id", 0) or 0)
        except Exception:  # noqa: BLE001 - 取不到 uid 不影响挑楼层
            me = 0
        others: list[int] = []
        any_pid: list[int] = []
        skip = set(exclude or [])
        for p in list(posts)[:10]:
            pid = int(getattr(p, "pid", 0) or 0)
            if not pid or pid in skip:
                continue
            # ★ 主楼(floor<=1)不能走"赞楼层"：它的 pid 打 content_type=1 会回
            #   `3280005 您点赞的贴子不存在`（实测），那是话题赞的地盘。
            #   跳过它，别拿一个必失败的对象去换噪声。
            if int(getattr(p, "floor", 0) or 0) <= 1:
                continue
            any_pid.append(pid)
            author = int(getattr(p, "author_id", 0) or 0)
            if not me or author != me:
                others.append(pid)
        pool = others or any_pid
        return random.choice(pool) if pool else 0

    def warm_catalog(self) -> dict[str, str]:
        """该平台**实际支持**的养号动作( Warmer 按它过滤动作池,别广告没实现的)。

        ★ "comment"(回帖)**2026-11-27 灰度接入**:当年摘掉的理由是
        aiotieba 4.8.1 没有回帖接口——但那之后 `comment()` 已经走通
        `cmd=309731` 协议路(11-18 实证 errno=0、楼层可见),不再依赖
        aiotieba 的 `add_post`。四步这次一起补齐:适配器分支 → catalog →
        Warmer 池 + 概率门 + 文案闸。另外三平台**仍旧不列** comment,
        只在贴吧灰度 —— 微博/知乎的评论接口还要先各自真号实证。

        ★ "page"(翻页)第 10 轮夜审接入:`get_posts` 的 `pn` 参数就是翻页,
        适配器有分支、Warmer 的积分/停留/概率门全部原样接上(见 warmer.py)。
        ★ 知乎/微博的 catalog **也列** page(2026-10-17 白天工单接入:
        知乎翻回答评论页、微博翻微博评论页,都是公开 GET)—— 三平台
        翻页分支齐全,别照旧文档再把它们摘掉。

        ★ "comments"(看评论区)/ "profile"(逛楼主主页)2026-10-17 白天工单
        接入,**贴吧专属**,两个平台都凑不齐接入条件:
        - 评论区:知乎/微博的"看评论"就是 page 动作本身(翻评论页),
          再列一个 comments 只是同一个接口换个别名,池子里两份重复;
        - 主页:点进主页要**作者 uid**,知乎/微博的采集行里没有这个字段
          (SourcePost 只落 origin_url/pan_link),排出来只能缺参跳过 ——
          排不出有效动作比动作少更糟(第 7 轮教训)。贴吧的 uid 从
          `get_posts` 的 `Posts.thread.author_id` 现拿,零额外存储。
        两个调用链都已匿名实证(见 tests/smoke.py 第 21 组与当日日志)。

        ★ "like"**恢复**(2026-11-18 打通):历史上 7 次全失败、一律
        `(300000, '未知错误')`,被记成"`agree` 结构性不可用"。真因是
        **没传楼层 pid** —— `agree(tid)` 会被服务端按 content_type=3
        （话题赞）处理，恒回 300000；`agree(tid, pid=楼层)` 才是"赞这一楼"，
        实测直接 Succeeded。修在 `_warm_async` 的 like 分支，pid 由
        `_pick_like_pid` 现取（不赞自己）。
        """
        return {"browse": "逛吧 / 看帖(低危)", "sign": "签到(低危)",
                "follow": "关注吧(中危)", "search": "搜索关键词(低危)",
                "like": "给楼层点赞(中危)",
                "comment": "针对性回帖评论(中危,贴吧灰度,文案过安全+去重闸)",
                "page": "翻页看第 2-3 页(低危)",
                "comments": "看帖子的评论区(楼中楼,低危)",
                "profile": "逛楼主个人主页(看他历史回复,低危)"}

    def warm(self, account, action: WarmAction) -> bool:
        bduss = self._bduss(account)
        if action.kind == "sign":
            return self.sign(account)
        if not bduss:
            return False
        # ★ 回帖不走 aiotieba(它没有回帖接口),走 11-18 打通的 cmd=309731
        #   协议路,失败才回浏览器。文案由 warmer 的文案闸生成,这里只读
        #   `action.payload`,不现场拼字符串。
        if action.kind == "comment":
            return self._warm_comment(account, action)
        # ★ 不再 try/except 吞异常返回 False(第 8 轮夜审):_unwrap 已把
        #   服务端真实原因(限流/验证码)还原成异常,这里再吞一次,
        #   Warmer 的 hub.report 就永远只收到"养号全部动作失败",
        #   ERROR_MAP 全部 keywords 跑不到。原样上抛,由 Warmer 记录+
        #   映射账号状态(见 warmer.warm_account)。
        from vendor._compat import run_async

        return bool(run_async(self._warm_async(bduss, action,
                                               self.ctx(account).proxy_url),
                              timeout=40))

    def _warm_comment(self, account, action: WarmAction) -> bool:
        """养号回帖：调 `comment()` 那条已实证的协议路，**只看业务结果**。

        三态纪律：
        - `ok` ⇒ True（评论真的发出去了）；
        - `env:` / `retry-later:` ⇒ 抛 `WallBlocked`，让 warmer 记"环境级
          拦截"、不动账号状态（验证码是出口级，不是这个号的病）；
        - 其余否定（含 `needs_human`）⇒ False，只记这次动作失败，不在此处
          改状态机 —— 账号状态由 warmer 汇总整轮结果后统一处理。
        """
        tid = str(action.target or "").strip()
        text = str(action.payload or "").strip()
        if not tid.isdigit() or not text:
            logger.warning("贴吧养号评论缺 tid/文案(target=%r payload=%r),跳过",
                           tid, text[:20])
            return False
        res = self.comment(account, tid, text)
        if res.ok:
            return True
        err = (res.error or "").strip()
        if err.startswith(("env:", "retry-later:")):
            raise WallBlocked(f"贴吧回帖环境级拦截:{err[:80]}")
        logger.info("贴吧养号评论未成功 tid=%s:%s", tid, err[:80])
        return False

    async def _warm_async(self, bduss: str, action: WarmAction,
                          proxy_url: str = "") -> bool:
        # ★ 参数口径:`target` 是 tid,`forum` 是吧名,`payload` 是关键词。
        #   拿吧名去 `get_posts` 会 ValueError,拿 tid 去 `follow_forum` 会静默失败 ——
        #   两种错误长得一样,所以这里**显式拒绝**而不是硬着头皮发。
        if action.kind in ("browse", "like", "comment", "page",
                           "comments", "profile") and not str(
                action.target).strip().isdigit():
            logger.warning("贴吧养号 %s 缺 tid(target=%r),跳过",
                           action.kind, action.target)
            return False
        async with self._client(bduss, proxy_url) as client:
            if action.kind == "browse":
                posts = await client.get_posts(int(action.target), with_comments=False)
                # ★ 探测失败 ≠ 没内容:不 unwrap 的话,网络/风控失败返回空
                #   Posts,会被读成"这个贴是空的"——和真 404 长得一样。
                _unwrap(posts)
                return bool(list(posts)[:1])
            if action.kind == "page":
                # ★ 翻页(第 10 轮夜审接入):真人看帖不会只停在首楼,
                #   `get_posts` 的 `pn` 参数就是干这个的。翻 2-3 页随机,
                #   停留时长由 Warmer 按 `page_read_time(2-3)` 递减算
                #   ( warmer.py 的分支第 7 轮就写好了,只是一直排不出 page)。
                posts = await client.get_posts(int(action.target),
                                               pn=random.randint(2, 3),
                                               with_comments=False)
                _unwrap(posts)
                return bool(list(posts)[:1])
            if action.kind == "comments":
                # ★ 看评论区(2026-10-17 白天工单):真人看完主楼会点开
                #   楼中楼评论 —— `with_comments=True` 让 get_posts 顺带
                #   拉评论(按点赞排序的前几条)。**评论为空≠失败**
                #   (没人盖楼很正常),判据同 browse:帖子可读就算做到。
                posts = await client.get_posts(int(action.target),
                                               with_comments=True,
                                               comment_rn=10)
                _unwrap(posts)
                return bool(list(posts)[:1])
            if action.kind == "profile":
                # ★ 逛楼主主页(2026-10-17 白天工单):真人会点进楼主头像
                #   看他历史发言。uid 从这次 get_posts 的 `Posts.thread.
                #   author_id` 现拿(已匿名实证回传),不落库、不靠采集行。
                posts = await client.get_posts(int(action.target),
                                               with_comments=False)
                _unwrap(posts)
                author_id = int(getattr(getattr(posts, "thread", None),
                                        "author_id", 0) or 0)
                if author_id <= 0:
                    # 拿不到作者 id 就别硬逛:id=0 的用户页要么报错要么
                    # 返回无关内容,都是假动作 —— 显式跳过(同缺 tid 纪律)
                    logger.warning("贴吧逛主页拿不到 author_id(tid=%s),跳过",
                                   action.target)
                    return False
                uposts = await client.get_user_posts(author_id, pn=1, rn=10)
                _unwrap(uposts)
                return bool(list(uposts)[:1])
            if action.kind == "like":
                # ★ 2026-11-18 打通（历史 7/7 失败的真正原因）。
                #   以前 `agree(tid)` **不带 pid** → 服务端按 content_type=3
                #   （"话题赞"）处理，一律回 `300000 未知错误`；那个错误被
                #   误读成"agree 结构性不可用"。实测：
                #     agree(tid)                → (300000, '未知错误')
                #     agree(tid, pid=<楼层>)     → Succeeded
                #   `pid` 是**楼层 id**（不是楼层号）：先从 get_posts 取一层，
                #   优先挑别人的楼层（自己赞自己不自然，也容易被判刷量）。
                return await self._like_floor(client, int(action.target))
            if action.kind == "follow":
                forum = action.forum or action.target
                if not forum or forum.isdigit():
                    logger.warning("贴吧关注缺吧名(forum=%r),跳过", action.forum)
                    return False
                resp = await client.follow_forum(forum)
                _unwrap(resp)
                return bool(resp)
            if action.kind == "search":
                res = await client.search_global(action.payload or action.target)
                _unwrap(res)
                return bool(list(res)[:1])
        return False

    def follow(self, account, target: str) -> bool:
        """关注吧（基类接口）。target = 吧名；纯数字按 fid 处理。"""
        return self.follow_forum(account, target)

    def follow_forum(self, account, fname: str) -> bool:
        """关注一个吧（协议路，aiotieba `follow_forum`）。

        与 warm 里的 follow 分支同一个底层调用，区别只是这里可被上层直接调
        （话题/资源投放前先关注，比"发完就走"更像人）。
        """
        bduss = self._bduss(account)
        fname = (fname or "").strip()
        if not bduss or not fname:
            return False
        from vendor._compat import run_async

        return bool(run_async(self._follow_async(bduss, fname,
                                                 self.ctx(account).proxy_url),
                              timeout=90))

    def unfollow_forum(self, account, fname: str) -> bool:
        """取消关注吧。"""
        bduss = self._bduss(account)
        fname = (fname or "").strip()
        if not bduss or not fname:
            return False
        from vendor._compat import run_async

        return bool(run_async(
            self._unfollow_async(bduss, fname, self.ctx(account).proxy_url),
            timeout=40))

    def follow_user(self, account, uid: str) -> bool:
        """关注用户（uid）。"""
        bduss = self._bduss(account)
        uid = str(uid or "").strip()
        if not bduss or not uid.isdigit():
            return False
        from vendor._compat import run_async

        return bool(run_async(
            self._follow_user_async(bduss, int(uid),
                                    self.ctx(account).proxy_url),
            timeout=40))

    async def _follow_async(self, bduss: str, fname: str,
                            proxy_url: str = "") -> bool:
        async with self._client(bduss, proxy_url) as client:
            resp = await client.follow_forum(fname)
            _unwrap(resp)
            return bool(resp)

    async def _unfollow_async(self, bduss: str, fname: str,
                              proxy_url: str = "") -> bool:
        async with self._client(bduss, proxy_url) as client:
            resp = await client.unfollow_forum(fname)
            _unwrap(resp)
            return bool(resp)

    async def _follow_user_async(self, bduss: str, uid: int,
                                 proxy_url: str = "") -> bool:
        async with self._client(bduss, proxy_url) as client:
            resp = await client.follow_user(uid)
            _unwrap(resp)
            return bool(resp)

    def sign(self, account) -> bool:
        """签到:涨经验/等级,是贴吧养号最稳的加分项。"""
        bduss = self._bduss(account)
        if not bduss:
            return False
        # 同 warm():异常原样上抛,Warmer 才能把真实原因映射进状态机
        from vendor._compat import run_async

        return bool(run_async(self._sign_async(bduss,
                                               self.ctx(account).proxy_url),
                              timeout=60))

    async def _sign_async(self, bduss: str, proxy_url: str = "") -> bool:
        from aiotieba.exception import TiebaValueError

        async with self._client(bduss, proxy_url) as client:
            forums = await client.get_self_follow_forums()
            # ★ 第 8 轮夜审修掉的假绿:列表失败时 aiotieba 返回**空关注吧
            #   列表**(异常吞在 .err 里),for 循环一次都不跑,`return ok`
            #   原样返回初始值 True —— 签到"成功"、+2 分、账号还被
            #   report(True) 洗白。一次啥也没干的签到,三项全假。
            _unwrap(forums)
            ok = True
            for f in list(forums)[:20]:
                resp = await client.sign_forum(f.fname)
                err = getattr(resp, "err", None)
                if err is not None:
                    # "已签过"(bonus=0)是良性情况:不当失败,继续签剩下的吧
                    if isinstance(err, TiebaValueError) and \
                            "sign_bonus_point" in str(err):
                        continue
                    # ★ 其余(限流/验证码/服务端拒绝)**立刻停**:真原因必须
                    #   上抛给 Warmer 映射账号状态;继续签就是拿头撞墙
                    #   (HARMFUL_STATES 禁止重试)。以前这里 except 吞掉、
                    #   ok=False 继续签,20 个吧挨个撞墙。
                    raise err
                ok = ok and bool(resp)
            return ok

    # ---------------- 存活 ----------------

    def check_alive(self, url: str, cookie: str = "", account=None) -> tuple[bool, str]:
        """存活探测(两元组契约,给只关心存活的调用方)。

        ★ Survival 现在走 `probe()`(存活 + 效果快照一次拿全),本方法
          委托 probe、不复制逻辑 —— 同一根因复制两份正是第 9 轮夜审
          ".err 跨路径漏修"的教训。
        """
        alive, reason, _ = self.probe(url, cookie=cookie, account=account)
        return alive, reason

    @staticmethod
    def _is_gone(exc) -> bool:
        """平台是否**明确**答复"这个帖子没了"。

        ★ 判据是 errno(`TiebaServerError.code`),不是文案里的字。
          code=4 = 帖子不存在/已删 —— 2026-11-14 用"存在帖 / 已删帖"
          对照实测确认。文案只作兜底:与 `classify` 系列同一纪律,
          关键词判据必须排在错误码之后,否则一次文案微调就失效。
        ★ 这里**只**认明确的"没了";超时、连接重置、限流一律不算 ——
          `unknown` 永不当 `dead`,上一轮就是因为把限流读成删帖,
          活帖被误杀还去关停目标位。
        """
        if getattr(exc, "code", None) == 4:
            return True
        msg = str(getattr(exc, "msg", "") or exc or "")
        return "已被删除" in msg or "帖子不存在" in msg

    def probe(self, url: str, cookie: str = "", account=None) -> tuple[bool, str, dict | None]:
        """★ 存活探测 + 效果快照一次拿全(M1 PostMetric,2026-10-17 白天工单)。

        `get_posts` 的响应里 `Posts.thread` 就带着 `view_num` / `reply_num` /
        `agree` —— 2026-10-17 匿名实证(真帖:view=33 reply=2 agree=0),
        探测存活那一次请求已经把指标带回来了,再发一次纯属浪费。

        metrics 只在**探活成功**时带出:帖子没了 `thread` 信息也是空的,
        死帖的"0 互动"不是没互动的真信号,别污染回流判据。

        ⚠️ 失败不能当成存活:except → return True 会让"接口挂了"被读成
        "帖子还在",那是假绿。这里返回第三种状态 `alive=True` +
        `reason="probe_failed"`(metrics=None),由 Survival 决定是否重试。
        """
        tid = url.rstrip("/").split("/")[-1]
        if not tid.isdigit():
            return True, "", None
        proxy_url = self.ctx(account).proxy_url if account is not None else ""
        try:
            from vendor._compat import run_async

            ok, metrics = run_async(self._probe_async(tid, proxy_url), timeout=30)
        except Exception as exc:  # noqa: BLE001
            # ★ 2026-11-14:「平台明确说没了」与「接口失联」必须分开。
            #   aiotieba 对不存在的 tid 直接抛 `TiebaServerError(code=4,
            #   "贴子可能已被删除")` —— 这是**平台的明确答案**,不是探测失败。
            #   以前一刀切成 `probe_failed`(未知,不判死),后果是死帖永远
            #   `alive=1`:顶帖持续往一条已删的帖子上打,存活巡检也永远
            #   发现不了。实证 #12(11189458738):同一出口、同一 cookie 下
            #   别的帖能正常返回 views/replies,唯独它 code=4 —— 对照实验
            #   排除了 cookie 与出口因素,是真被删。
            if self._is_gone(exc):
                logger.info("帖子已不存在(tid=%s):%s", tid, str(exc)[:80])
                return False, "deleted", None
            logger.warning("存活探测失败(不判死也不判活):%s", str(exc)[:80])
            return True, "probe_failed", None
        if not ok:
            return False, "deleted", None
        return True, "", metrics

    async def _probe_async(self, tid: str, proxy_url: str = "") -> tuple[bool, dict | None]:
        async with self._client("", proxy_url) as client:
            posts = await client.get_posts(int(tid), with_comments=False)
            # ★ 探测失败 ≠ 删帖(第 8 轮夜审):get_posts 失败时 aiotieba 返回
            #   空 Posts(.err 藏着真原因),以前这里返回 False → check_alive
            #   读成 (False,"deleted") → 活帖被误杀、还触发"吧务删帖"归因
            #   关停目标位。现在抛出去,由 probe 的 except 转
            #   probe_failed(未知,不判死也不判活)。
            _unwrap(posts)
            if not bool(list(posts)[:1]):
                return False, None
            # ★ 指标取自同一次响应的 thread 信息(2026-10-17 实证字段会回传;
            #   服务端不给的字段按 0 —— "活着但三项全 0"是真实的零互动信号)。
            t = getattr(posts, "thread", None)
            if t is None:
                return True, None
            return True, {"views": int(getattr(t, "view_num", 0) or 0),
                          "replies": int(getattr(t, "reply_num", 0) or 0),
                          "likes": int(getattr(t, "agree", 0) or 0)}

    # ---------------- 内部 ----------------

    def _publish_via_protocol(self, account, forum: str, title: str,
                              body: str) -> PublishResult | None:
        """App 协议发主题帖(2026-11-12 打通)。

        端点 `/c/c/thread/add?cmd=309730&format=protobuf`,
        报文见 `proto/AddThread/DataReq`(tbclient.protobuf),
        传输与签名同 `aiotieba.core.http.pack_proto_request`。
        **全程没有 `_BSK`** —— 那是网页端 `add_pc` 才要的东西;此前
        "贴吧必须过 _BSK 所以纯协议不可行"的结论,只对网页端成立。

        返回值语义(必须分清,否则会把两种完全不同的失败混成一件事):
          - `None`      = 这条路这次用不了(网络异常/凭据取不到),交给浏览器兜底
          - `PublishResult` = 服务端给了明确答复。哪怕是否定答复也不再重试,
            因为再开浏览器只是把同一件事重做一遍,而浏览器那条路本身在失败。
        """
        try:
            from app.infra.tools_bridge import EmptyContentError, publish_thread_sync

            res = publish_thread_sync(account.id, forum, title, body)
        except EmptyContentError as exc:
            # ★ 内容问题不是通道问题：回退浏览器只会白开一次窗口、
            #   多留一次发帖形态，而且同样发不出东西。
            logger.warning("贴吧协议路拒绝（内容为空）：%s", exc)
            return PublishResult(False, needs_human=True, error=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.warning("贴吧协议路不可用，回退浏览器: %s: %s",
                           type(exc).__name__, exc)
            return None

        if res.get("ok"):
            tid = str(res.get("tid") or "")
            logger.info("贴吧发布成功(协议路) tid=%s fid=%s", tid, res.get("fid"))
            return PublishResult(True, url=res.get("url", ""), tid=tid)

        errno = res.get("errno")
        msg = (res.get("errmsg") or "").strip()
        reason = res.get("reason") or "unknown"
        logger.warning("贴吧协议路被拒绝 errno=%s reason=%s msg=%s", errno, reason, msg)

        # ★ 验证码 = 出口级（2026-11-12 二次实证）：
        #   同一时刻同出口，这个号的只读请求（自读/读帖）全正常、养号 5/5 成功，
        #   只有"写"被要求验证码。把它写成 need_verify 就是判无期 ——
        #   need_verify 不在 HARMFUL_STATES、没人捞它，「飞鱼知州」一天之内
        #   因为"文案里带验证"被误判两次。所以**绝不能**不动状态机地罚账号。
        #
        # ★ 2026-11-24 改：**不再直接判失败，改交浏览器兜底试一次**。
        #   理由(当天实测,两条各自成立):
        #   ① 归因被证伪一半:`reason=captcha → 出口脏` 的前提是"只有写被拦"。
        #      实测同出口同号 `follow_forum('考研吧')` **2 秒成功**(写通道通畅),
        #      撞的只有 `cmd=309730` 发主题帖这一个动作。出口脏解释不了这个差异。
        #   ② App 协议要验证码 ≠ 网页端要。协议回 224011 给的是**图片验证码位**
        #      (`vcodeTag`),网页端走的是滑块/百度安全验证 —— 两条不同风控通道。
        #      反方向已有实证:11-12 上午浏览器撞滑块墙、11:42 协议路照样发成功。
        #   代价可控:浏览器 `_publish_in` 自己撞墙会带截图**快速**失败(`env:` 前缀,
        #   不动状态机);且有 `egress_wall` 冷却兜着,同一个号不会被反复拉起来。
        if reason == "captcha":
            # ★ 2026-12-04 新路径：**先就地过一次验证，再重发**。
            #   实测链条：errno=5 → 过掉 pic_url 那道验证 → 同一条协议请求
            #   变成 `230020 标题为空`（业务拒绝），即验证码消失。
            #   验证状态挂在账号会话上，所以不需要把 stk 塞回 DataReq.vcode
            #   （§23 的排除矩阵已证明那条不通，真机也不填）。
            #   只解一次、只重发一次；解不开就落回浏览器兜底，绝不连拖连发。
            pic = ""
            vc = res.get("vcode")
            if isinstance(vc, dict):
                pic = (vc.get("pic_url") or "").strip()
            # ★ 没有票据也照样试：aiCode 页不带 ext 也能出题，验证状态按
            #   BDUSS+出口 记，过一次就把这次发帖救回来了。失败只是白开一次
            #   无头窗口（~20s），代价远小于丢一条帖。
            from app.infra.tieba_vcode import solve as solve_vcode

            vr = solve_vcode(account, pic)
            if vr.get("ok"):
                logger.info("贴吧验证码已过(dx=%s drag=%s)，协议重发一次",
                            vr.get("dx"), vr.get("drag", ""))
                try:
                    from app.infra.tools_bridge import publish_thread_sync

                    again = publish_thread_sync(account.id, forum, title, body)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("过码后重发异常: %s: %s",
                                   type(exc).__name__, str(exc)[:120])
                    again = {}
                if again.get("ok"):
                    tid = str(again.get("tid") or "")
                    logger.info("贴吧发布成功(过码后重发) tid=%s", tid)
                    return PublishResult(True, url=again.get("url", ""),
                                         tid=tid)
                logger.warning("过码后重发仍被拒 errno=%s reason=%s msg=%s",
                               again.get("errno"), again.get("reason"),
                               (again.get("errmsg") or "")[:60])
            else:
                logger.info("贴吧验证码未过(单次，不重试)：%s",
                            (vr.get("note") or "")[:100])
            logger.info("贴吧协议路要验证码(errno=%s),改走浏览器兜底试一次", errno)
            return None
        if reason == "banned":
            return PublishResult(False, needs_human=True,
                                 error=f"账号被封禁: errno={errno} {msg}"[:240])
        return PublishResult(False, needs_human=True,
                             error=f"协议拒绝 errno={errno} {msg}".strip()[:240])

    def _precheck(self, account, forum: str = "") -> str | None:
        """协议预检(2026-11-04):开浏览器之前,协议路能零成本确认的事先确认。

        动机:#14 实证 —— 被吧务封禁/凭据过期的号,浏览器流程要走完
        滑块墙 + 选吧 + 发布 + toast 才暴露问题,一次白折腾 40s 起步还
        吃风控;而这些硬前提里"凭据有效性""目标吧存在性"协议路一次
        GET 就能确认。预检与浏览器走**同一个出口**(该号绑定代理),
        预检都过不去时浏览器只会败得更难看 —— 所以预检失败一律挡下,
        不降级进浏览器。

        返回 None = 预检通过;否则返回错误串(直接作为 PublishResult.error)。
        错误文案**保留服务端/库的原文** —— `AccountHub.from_error` 靠
        关键词映射状态机(aiotieba 的 `(-100, '未登录')` 正好被
        ERROR_MAP 的 `-100`/`登录` 接住 → expired),改写成自己的措辞
        等于把状态机的眼睛蒙上。
        """
        bduss = self._bduss(account)
        if not bduss:
            return "缺 BDUSS 凭据"
        from vendor._compat import run_async

        try:
            run_async(self._precheck_async(bduss, forum,
                                           self.ctx(account).proxy_url),
                      timeout=_PRECHECK_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - 真实原因原样带回
            return f"协议预检:{type(exc).__name__}:{str(exc)[:140]}"
        return None

    async def _precheck_async(self, bduss: str, forum: str,
                              proxy_url: str = "") -> None:
        """预检的两个确认项,失败就抛(异常文案原样上行):

        ① 凭据有效性:get_self_info 走 BDUSS,登录态失效时 `.err` 里是
           服务端原文(如 `(-100, '未登录')`)—— `_unwrap` 抛出后由
           ERROR_MAP 映射成 expired。
        ② 目标吧存在性:get_fid 对**不存在的吧不抛异常而是返回 0**
           (2026-11-04 实测,上游只打 WARN "fid is 0")—— 必须显式判 0,
           否则吧名写错会被静默放行进浏览器。
        """
        async with self._client(bduss, proxy_url) as client:
            _unwrap(await client.get_self_info())
            if forum:
                fid = int(await client.get_fid(forum))
                if not fid:
                    raise ValueError(f"目标吧 {forum!r} 不存在或查询不到"
                                     f"(fid=0)")

    def _client(self, bduss: str, proxy_url: str = ""):
        """★ 建 aiotieba 客户端的**唯一入口**:出口必须走该号绑定的代理。

        贴吧是 aiotieba 协议路,协议细节由 aiotieba 自己管;我们能控、也必须控
        的是**出口 IP**(一号一 IP)和**外观 UA**。

        ★ 2026-11-18:不再直接 `aiotieba.Client(...)`。aiotieba 三套 header 默认
          全发 `aiotieba/4.8.2`,以前只有写路径(`tools/tieba_publish._send`)改过
          UA,读侧(养号/探活/搜索/点赞/关注)一直把库名亮在请求头上 —— 那是最
          容易固定的机器人指纹。改走 `aiotieba_session()` 一处统一。
        """
        from vendor._compat import aiotieba_session

        return aiotieba_session(bduss, proxy_url=proxy_url)

    def _bduss(self, account) -> str:
        """凭据解密后取 BDUSS。**明文只在内存里,不落盘**。"""
        from app.infra.credentials import credential_of

        return credential_of(account, "bduss")
