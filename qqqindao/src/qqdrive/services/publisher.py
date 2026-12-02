"""发布器：把草稿发到频道。

**这是本项目第一个写操作。** 因此它做了三重自我保护：

    1. **只允许发到白名单频道**（`PUBLISH_ALLOWED_GUILDS`）—— 防止手滑发错地方
    2. **配额护栏**（每目标每日上限 + 令牌桶）—— 平台限流约 25 次/分钟
    3. **失败不静默**：返回结构化结果，绝不把"没发出去"说成"发过了"

发帖规则（实测校准，见 `doc/发帖形式分析.md` 与官方文档）：

    * `publish-feed` 成功后**不返回 feed_id**，只回分享短链
    * 短贴 ≤1000 加权字；有标题即长贴
    * @用户必须用 tiny_id（本模块不做 @，避免踩）
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from qqdrive.channels.base import BaseChannelClient
from qqdrive.core.errors import QQDriveError, RateLimitError
from qqdrive.services.composer import Draft, resource_key
from qqdrive.services.dedupe import dedupe_key
from qqdrive.store.repository import Store


def _dig(obj: Any, keys: tuple[str, ...], depth: int = 0) -> str:
    """在嵌套结构里递归找第一个命中的键（值转成字符串）。

    不写死路径的原因：同一个接口在两个通道下的键名不一致、嵌套位置也不定，
    而这两个字段都不是关键路径 —— 取不到不该让发布本身失败。
    """
    if depth > 5 or obj is None:
        return ""
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if isinstance(v, (str, int)) and str(v):
                return str(v)
        for v in obj.values():
            found = _dig(v, keys, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _dig(v, keys, depth + 1)
            if found:
                return found
    return ""


@dataclass(slots=True)
class PublishResult:
    """一次发布的结果。"""

    ok: bool
    guild_id: str = ""
    channel_id: str = ""
    title: str = ""
    feed_id: str = ""            # 帖子 ID（实测**会**返回，与官方文档"不返回"不符）
    #: True = 因去重而跳过（不是失败）
    duplicated: bool = False
    #: True = 该版块不可发，已记入黑名单
    blocked: bool = False
    #: True = **撞到平台写限流**（`操作过于频繁`）。与普通失败分开 ——
    #: 限流必须**退避**，不能按普通间隔继续撞同一堵墙。
    rate_limited: bool = False
    #: True = **被我们自己的护栏挡下**（白名单 / 每日上限）。
    #: 与 blocked 的区别：这不是平台拒绝，是本地策略拒绝 ——
    #: 但**调用方同样必须停止对这个目标的尝试**（见 rollout 里的说明）。
    rejected: bool = False
    #: True = 这次限流**已经换到了另一个 QQ 号**（多号模式才有）。
    #:
    #: 编排层据此**跳过指数退避**：退避的意义是"等同一堵墙冷却"，
    #: 而换号之后墙已经不是那一堵了，再等 60→120→240 秒纯属浪费。
    account_switched: bool = False
    #: True = 「暂无权限」**其实是这个发帖号不在频道里**（账号问题，不是版块问题）。
    #:
    #: ⚠️ 必须与 `blocked` 分开：这种失败**不该记黑名单** —— 版块是好的，
    #:    补齐入群就能发。2026-10-16 实测：轮换把两个未入群的号推上来，
    #:    21:14–21:20 一轮**误拉黑 9 个好版块**，之后这些版块再也不会被选中。
    account_not_joined: bool = False
    #: True = **这个号在这个版块里被封了**（`账号被封禁，无法发帖`）。
    #:
    #: ⚠️ 三个"不许"：不许拉黑版块（版块是好的，换个号就能发）、
    #:    不许当可重试的普通失败（换素材重试还是同一个号、还是封）、
    #:    不许并进 `blocked`（日志里两者长得一模一样，混了就会误读成"版块废了"）。
    #:    多号时先换号重试，全部号都封才落到这里。2026-10-18 定。
    banned: bool = False
    #: True = **发帖号被平台冻结了**（`账号被冻结，无法发帖`）。
    #:
    #: ⚠️ 与 `banned` 分开记：`banned` 是 **号 × 版块**（换号即可，版块也是好的），
    #:    `frozen` 是**号的全局状态** —— 换号的同时要把这个号**送进冷却**，
    #:    否则下一个目标还会挑到它、再白烧一条素材。
    #:    只有**所有号都被冻结**才落到这里（单号时就是这一个号）。
    frozen: bool = False
    #: 这条**实际是哪个号发出去的**（多号轮换时才有意义）。
    #:
    #: ⚠️ 必须记下来：否则"轮换到底有没有生效"只能靠推断 ——
    #: 2026-10-16 实测跑完一轮 6 条全绿，但要确认三号有没有真的被用到，
    #: 只能去翻冷却时间戳倒推，很脆。
    account: str = ""
    share_url: str = ""          # 帖子分享短链
    error: str = ""
    elapsed_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "guild_id": self.guild_id, "channel_id": self.channel_id,
                "title": self.title, "feed_id": self.feed_id,
                "post_share_url": self.share_url, "account": self.account,
                "duplicated": self.duplicated, "blocked": self.blocked,
                "account_not_joined": self.account_not_joined,
                "banned": self.banned,
                "frozen": self.frozen,
                "error": self.error, "elapsed_ms": self.elapsed_ms}


#: 版块**永久**不可发的错误特征 —— 撞到就记黑名单，以后不再试。
#:
#: 两类：
#:   · 权限类：`当前暂无权限`（实测 夸克网盘资源共享社区/资源馆 全频道如此）
#:   · 聚合版块：`发表失败，请选择发表的版块`（实测「全部」版块是聚合视图，不可发）
#: 二者都是**永久状态**，不该被当作临时失败反复重试。
_NO_PERMISSION_HINTS = (
    "暂无权限", "无权限", "权限不足", "没有权限",
    "请选择发表的版块",
)


def is_permission_error(msg: str) -> bool:
    """这条错误是否意味着"该版块永久发不了"。"""
    return any(h in (msg or "") for h in _NO_PERMISSION_HINTS)


#: 「这个号在这个版块里被封了」的错误特征 —— 换号可能还能发。
#:
#: 2026-10-18 从 `docs`/日志里实到的原文：`ChannelError: 账号被封禁，无法发帖`。
#: ⚠️ 别往里加"禁言"这类没实测过的词：判错的代价是把好版块/好号永久废掉。
_BANNED_HINTS = ("账号被封禁",)


def is_banned_error(msg: str) -> bool:
    """这条错误是否意味着"当前这个号被封了"（≠ 版块不可发）。"""
    return any(h in (msg or "") for h in _BANNED_HINTS)


#: 「这个号**整个**被平台冻结了」的错误特征 —— 与上面的"版块内封禁"**不是一回事**。
#:
#: 2026-10-20 实测原文：`ChannelError: 账号被冻结，无法发帖`
#: （同一句还出现在加群上：`账号被冻结，无法加入频道`）。
#:
#: ⚠️ 关键区别，判错两边都亏：
#:   · 「封禁」是 **号 × 版块** ⇒ 只换号、**不能冷却这个号**（它在别的版块好好的）；
#:   · 「冻结」是**号的全局状态** ⇒ 换号 **并且把这个号送进冷却**，
#:     否则下一个目标还会把它拎出来、再白烧一条素材。
#: 2026-10-20 就是漏了这一步：主号被冻结后，每个目标都先撞一次主号 ⇒
#: 一条素材被白白吃掉，10 条素材池只能撑 5 个目标（投放 5/10 连续 6 轮）。
_FROZEN_HINTS = ("账号被冻结",)


def is_frozen_error(msg: str) -> bool:
    """这条错误是否意味着"当前这个号被平台冻结了"（全局，不只是这个版块）。"""
    return any(h in (msg or "") for h in _FROZEN_HINTS)


class PublishGuard:
    """发布护栏：白名单 + 每日配额。

    ⚠️ **"每日"必须是真每日**。原先 `_counts` 是**进程内内存字典**，
    进程一退就清零 —— `PUBLISH_DAILY_LIMIT=3` 实际是"**每轮** 3 条"，
    一天跑 2 轮就是每频道每天 6 条，跑 4 轮就是 12 条。
    现在通过 `count_used` 回调查库（`Store.published_today`），跨进程有效。
    """

    def __init__(self, allowed_guilds: set[str] | None = None,
                 daily_limit_per_target: int = 5,
                 count_used: Callable[[str, str], int] | None = None) -> None:
        self._allowed = allowed_guilds or set()
        self._daily_limit = daily_limit_per_target
        #: (guild, channel) -> 今日已发条数。None = 退回进程内计数（仅测试用）
        self._count_used = count_used
        self._counts: dict[str, int] = {}
        self._day = time.strftime("%Y-%m-%d")

    def _roll(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if today != self._day:
            self._day = today
            self._counts.clear()

    def _used(self, guild_id: str, channel_id: str) -> int:
        if self._count_used is not None:
            return self._count_used(guild_id, channel_id)
        return self._counts.get(f"{guild_id}:{channel_id}", 0)

    def check(self, guild_id: str, channel_id: str) -> str:
        """通过返回空串，否则返回拒绝原因。"""
        self._roll()
        # ⚠️ **失败方向**：白名单为空 = 拒绝一切，而不是放行一切。
        #    配置忘了填，结果应该是"发不出去"，不是"发到别人频道里去了"。
        #    （原实现写反了，被 test_publish_guard_empty_whitelist_blocks_everything 抓到。）
        if not self._allowed:
            return ("发布白名单为空 —— 拒绝一切发布。"
                    "请先配置 PUBLISH_ALLOWED_GUILDS")
        if guild_id not in self._allowed:
            return (f"频道 {guild_id} 不在发布白名单内"
                    f"（PUBLISH_ALLOWED_GUILDS）—— 防手滑发错地方")
        if self._used(guild_id, channel_id) >= self._daily_limit:
            return f"该目标今日已达上限 {self._daily_limit} 条"
        return ""

    def record(self, guild_id: str, channel_id: str) -> None:
        self._roll()
        key = f"{guild_id}:{channel_id}"
        self._counts[key] = self._counts.get(key, 0) + 1

    def usage(self) -> dict[str, int]:
        self._roll()
        return dict(self._counts)


class Publisher:
    """把草稿发到频道。"""

    #: 卡密授权（第二道闸）。`app.build_app` 装配时赋值；None = 未启用授权
    #: （`LICENSE_ENFORCE=0`）或测试里没接 —— 两种都全放行。
    #: ★ 显式声明而不是靠 `getattr` 兜：这是**安全闸**，属性名打错一个字
    #:   就变成静默放行（`getattr(..., None)` 永远拿得到 None，不报错），
    #:   声明成类属性后 `publish()` 里直接 `self.license` 是硬依赖。
    license: Any = None

    def __init__(self, store: Store, client: BaseChannelClient,
                 guard: PublishGuard | None = None, *,
                 max_attempts_per_target: int = 3,
                 log: Callable[[str], None] | None = None) -> None:
        self._store = store
        self._client = client
        self._guard = guard or PublishGuard()
        self._max_attempts = max(1, max_attempts_per_target)
        #: 每个目标的连续失败次数 —— 到上限就熔断本轮
        self._fails: dict[str, int] = {}
        #: 可选日志回调（把"不拉黑是因为账号没入群"这类**判断**打出来，
        #: 否则日志里只有一行 `当前暂无权限`，跟版块级拒绝长得一模一样）。
        #: ⚠️ 名字**不能**叫 `_log` —— 本类已有一个 `_log(res, draft)` 方法
        #:   （发布留痕），属性会把它盖掉，实测报 `'NoneType' object is not callable`。
        self._notice = log

    # ---------- 账号 / 入群判定 ----------

    def set_log(self, log: Callable[[str], None] | None) -> None:
        """注入日志回调（`rollout` 在开跑前调）—— 让"为什么不拉黑"能进日志。"""
        self._notice = log

    def _current_account_name(self) -> str:
        """当前发帖号的名字。

        ⚠️ **单号模式返回空串**，不是"主号"之类的占位 —— 调用方据此决定要不要
        打印 `[号名]` 前缀；单号时打出来只会是噪音（而且容易让人以为"多号已启用"）。
        """
        pool = getattr(self._client, "account_pool", None)
        if pool is None:
            return ""
        try:
            return str(getattr(pool.current(), "name", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    async def _account_out_of_guild(self, guild_id: str) -> bool:
        """当前发帖号是否**不在** ``guild_id`` 里。

        True  ⇒ 「暂无权限」是**账号**问题（没入群），**不能拉黑版块**；
        False ⇒ 要么确实在群里（那就是版块级拒绝，该拉黑），
                要么**查不出来**（接口失败 / 响应形状不对）—— 后者退回原行为，
                宁可保守拉黑也不把黑名单功能整体弄哑。

        ⚠️ **空列表是一个可信答案，不是"查不出来"**：`{"msgRspSortGuilds": []}`
        表示"这个号一个频道都没加"（2026-10-16 的三号实测就是这样）。把它当成
        "无法判断"会让"号没入群"这条最该拦住的路径**恰好漏掉**。
        真正的"查不出来"是**响应里没有这个键**、或调用抛异常。
        """
        try:
            d = await self._client.call("get-my-join-guild-info", {})
        except Exception:  # noqa: BLE001 - 判定失败不该盖住原始发布错误
            return False
        if not isinstance(d, dict) or "msgRspSortGuilds" not in d:
            return False        # 形状不对 ⇒ 不做判断，退回原行为
        joined = {str(r.get("uint64GuildId"))
                  for r in (d.get("msgRspSortGuilds") or [])
                  if r.get("uint64GuildId")}
        return str(guild_id) not in joined

    def tripped(self, guild_id: str, channel_id: str) -> bool:
        """该目标本轮是否已熔断。"""
        return self._fails.get(f"{guild_id}:{channel_id}", 0) >= self._max_attempts

    async def publish(self, guild_id: str, channel_id: str, draft: Draft,
                      *, dry_run: bool = False) -> PublishResult:
        """发一条草稿。"""
        t0 = time.time()
        res = PublishResult(ok=False, guild_id=guild_id, channel_id=channel_id,
                            title=draft.title)

        # ★ 授权第二道闸（2026-11-02；11-03 升级云端判定）：所有发布路径
        #   （rollout 编排之外的直连 publish 也算）都必须持服务器签发的
        #   短时效令牌 —— 之前只查本地 ensure()，调用侧仍是 .py 可被 patch
        #   绕过 rollout 直连这里；现在即使被绕进 publisher，发帖前依然
        #   要过服务器（LicenseManager 内置令牌缓存，TTL 内不重复签发，
        #   不会把每日额度刷爆）。dry_run 与未启用授权放行。
        lm = self.license
        if lm is not None and not dry_run:
            ok, why = lm.action_token("publish")
            if not ok:
                res.error = f"发帖许可被拒：{why}"
                res.rejected = True
                return res

        reason = self._guard.check(guild_id, channel_id)
        if reason:
            res.error = reason
            res.rejected = True
            return res
        if draft.notes and any("没有分享链" in n for n in draft.notes):
            res.error = "草稿没有分享链，拒绝发布"
            return res

        # ★ 熔断：同一目标连续失败到上限就别再试了。
        #   实测踩过：一次限流会把整个备选池耗尽（错误时"已发计数"不增，
        #   脚本就一直重试下一个资源）。
        if self.tripped(guild_id, channel_id):
            res.error = (f"该目标连续失败 {self._max_attempts} 次，本轮熔断")
            return res

        # ★ 黑名单：已知发不了的版块（版块列表不返回权限，只能撞一次记一次）
        blocked_reason = self._store.is_blocked(guild_id, channel_id)
        if blocked_reason:
            res.error = f"该版块已知不可发：{blocked_reason}"
            res.blocked = True
            return res

        # ★ 去重：同一资源不发第二次到同一目标。
        #   实测踩过 —— 连跑几轮后频道里出现同一资源重复
        #   （给你梦想/兰香如故/葬送的芙莉莲 各 2 条）。
        key = resource_key(draft.title)
        if self._store.was_published(guild_id, channel_id, key):
            res.error = f"「{draft.title}」已发过该目标，跳过（去重）"
            res.duplicated = True
            return res

        if dry_run:
            res.ok = True
            res.error = "(dry-run，未实际发布)"
            res.elapsed_ms = int((time.time() - t0) * 1000)
            return res

        args: dict[str, Any] = {
            "guild_id": guild_id,
            "channel_id": channel_id,
            "title": draft.title,
            "content": draft.content,
            "feed_type": draft.feed_type,
        }
        # ★ 多 QQ 号：发帖前换一个号。限流是**账号维度**的（2026-10-14 实测：
        #   换今天没发过的频道照样被限），所以轮着用能把配额叠加起来。
        #   单号时 `account_pool` 是 None，下面这些逻辑全部跳过 —— 行为与以前一致。
        pool = getattr(self._client, "account_pool", None)
        # ★ 多号时给**每个号各一次机会**：某个号进不了这个频道（没入群 /
        #   频道满员）不代表别的号也不行。实测（2026-10-16）：「频道成员人数已达上限」
        #   的频道里**只有老号在**，新号永远加不进去 —— 不换号就是"这个目标本轮
        #   必然发空"，而调用方会当成"这个目标不可发"整轮跳过。
        #   次数 = 号的个数（单号时恰好 1 次，与加多号之前逐字一致）。
        tries = len(pool) if pool is not None else 1
        published = False
        for attempt in range(tries):
            if pool is not None:
                pool.rotate()
            # 记下这一发用的是哪个号 —— 成功与失败都要能回答"是谁发的/谁失败的"。
            res.account = self._current_account_name()
            try:
                data = await self._client.call("publish-feed", args)
                published = True
                break
            except RateLimitError as exc:
                res.error = f"触发限流: {exc}"
                res.rate_limited = True
                # ★ 撞限流 = 这个号的额度用完了。退避等待是下策（每撞一次都会把
                #   恢复时间推远），换号才是上策 —— 所以这里立刻冷却并切换。
                if pool is not None:
                    pool.mark_limited(str(exc)[:80])
                    res.account_switched = True
                self._bump(guild_id, channel_id)
                return res
            except QQDriveError as exc:
                msg = str(exc)
                res.error = f"{type(exc).__name__}: {msg}"
                # ★ 「账号被冻结，无法发帖」= **这个号被平台全局冻结了**（2026-10-20 实测）。
                #   与下面「账号被封禁」（号 × 版块）不是一回事，所以先处理它：
                #   ① 换号 —— 冻结是号自己的状态，换个号就能发；
                #   ② **把这个号送进冷却** —— 不冷却的话，下一个目标还会挑到它、
                #      再白烧一条素材。10-20 就是这样：主号冻结后每个目标都先撞
                #      一次，一条素材被吃掉 ⇒ 10 条素材池只能撑 5 个目标，连续 6 轮 5/10。
                #   ⚠️ 不拉黑版块、不并进 blocked / banned。
                if is_frozen_error(msg):
                    who = self._current_account_name()
                    if pool is not None:
                        pool.mark_frozen(msg[:80], log=self._notice)
                    if attempt + 1 < tries:
                        if self._notice:
                            self._notice(f"   🧊 发帖号「{who}」被冻结（全局）⇒ "
                                         f"冷却它、换下一个号重试")
                        continue          # 换号在循环开头做，这里不用自己 rotate
                    # 所有号都冻结了 —— 本轮没号可用，继续烧素材和间隔毫无意义
                    res.frozen = True
                    res.error += (f"（⚠️ {tries} 个号都被冻结 ⇒ 未拉黑；"
                                  f"本轮投放应当停下）")
                    self._bump(guild_id, channel_id)
                    return res
                # ★ 「账号被封禁，无法发帖」= **这个号在这个版块里被封**（2026-10-18 定案）。
                #   版块是好的、素材也是好的 —— 换个号就能发，所以先去换号：
                #   · 当天证据：同一目标连换 3 个素材仍连封 3 次（换素材没用）；
                #     另一目标"换素材后成功"其实是轮换把号换掉了（每次尝试都会 rotate）。
                #   · 反过来也**绝不能**拉黑版块 —— 那就是把能发的版块永久扔掉。
                if is_banned_error(msg):
                    who = self._current_account_name()
                    # ★ 记一笔「这个号在这个版块被封」。单次只是号×版块，**不动号**；
                    #   但累计到若干个**不同**版块，说明是这个号被大面积处置了
                    #   ⇒ `mark_board_banned` 会把它冷却掉，别再天天挑它出来撞墙。
                    #   2026-10-25：三号在 16 个不同频道全封（8 个是没发过的新频道），
                    #   而当时只认「冻结」才冷却 ⇒ 它每轮被轮换出来撞 20 次。
                    if pool is not None:
                        pool.mark_board_banned(guild_id, msg, log=self._notice)
                    if attempt + 1 < tries:
                        if self._notice:
                            self._notice(f"   🔁 发帖号「{who}」在 {guild_id} 被封禁，"
                                         f"换下一个号重试")
                        continue          # 换号在循环开头做，这里不用自己 rotate
                    # 每个号都封了 —— 换素材重试也是白费，但不拉黑
                    res.banned = True
                    # ★ 记账：连续几次「全号被封」之后，`daily.pick_targets` 会先不投它
                    #   （见 `DailyRunner.MAX_TARGET_FAILS`）。这不是拉黑 —— 下次发成功
                    #   `mark_target_ok` 会把 fail_count 清零，它自然会回到投放池。
                    self._store.mark_target_fail(guild_id, channel_id)
                    res.error += (f"（⚠️ {tries} 个号都被封禁 ⇒ 未拉黑；"
                                  f"该版块这一轮先放一放）")
                    self._bump(guild_id, channel_id)
                    return res
                if not is_permission_error(msg):
                    self._bump(guild_id, channel_id)
                    return res
                # ⚠️ 「暂无权限」有两种完全不同的成因，QQ 给的是**同一句话**：
                #    ① 版块本身永久不可发（聚合视图/官方限制）→ 该拉黑；
                #    ② **这个发帖号不在频道里** → 版块是好的，拉黑就是永久废掉它。
                # 用"当前号是否在该频道"来区分。② 在多号轮换下高频发生：
                # 轮到一个没入群的号，整轮的好版块会被成片拉黑（实测一次 9 个）。
                if await self._account_out_of_guild(guild_id):
                    who = self._current_account_name()
                    if attempt + 1 < tries:
                        if self._notice:
                            self._notice(f"   🔁 发帖号「{who}」不在 {guild_id} 内，"
                                         f"换下一个号重试")
                        continue
                    # 所有号都不在里面 —— 换素材重试也是白费，但**不拉黑**
                    res.account_not_joined = True
                    res.error += (f"（⚠️ 全部 {tries} 个号都不在该频道内 ⇒ 未拉黑；"
                                  f"补齐入群：python tools/join_pool.py <该号 token>）")
                    if self._notice:
                        self._notice(f"   🔑 {guild_id} 「暂无权限」实为发帖号未入群 "
                                     f"—— **不拉黑**（版块是好的）")
                    self._bump(guild_id, channel_id)
                    return res
                # 号确实在群里 ⇒ 是**版块级**拒绝，记黑名单避免反复撞墙
                self._store.block_target(guild_id, channel_id, msg)
                res.blocked = True
                self._bump(guild_id, channel_id)
                return res

        if not published:
            # 理论上到不了（每条分支都有 return/break），留个兜底别让它静默成功
            res.error = res.error or "发布未产生结果"
            return res

        self._guard.record(guild_id, channel_id)
        self._fails[f"{guild_id}:{channel_id}"] = 0        # 成功即清零
        # ★ 发成功 = 这个号是好的：清零它的失败计数并解除冷却。
        #   不解除的话，冷却期内被证明可用的号会被白白压着不用。
        if pool is not None:
            pool.mark_ok()
        res.ok = True
        # ⚠️ 实测 publish_feed **会**返回 feed_id 与分享短链
        #（官方文档说"不返回 feed_id"，与实测不符）。
        # 键名在两个通道下不一致（camelCase / snake_case），且嵌套位置不定，
        # 所以用递归查找而不是写死路径。
        res.feed_id = _dig(data, ("feedId", "feed_id", "id")) or ""
        res.share_url = _dig(data, ("shareUrl", "share_url", "url")) or ""
        # 落去重记录 —— 只有成功才记，失败的不占位
        # ⚠️ `dedupe_key` 要一起落库：它是「同名异写」那一层判重的依据，
        #    不在库里就没有跨轮效力（下一轮是新进程，`seen` 早没了）。
        self._store.record_publish(
            guild_id, channel_id, key,
            resource_name=draft.title, feed_id=res.feed_id, share_url=res.share_url,
            dedupe_key=dedupe_key(draft.title))
        # ★ 登记"这个版块发成功过" —— 台账是"每天发新的频道"的入口：
        #   下一轮的发布白名单会自动包含它（见 app.build_app）。
        self._store.mark_target_ok(guild_id, channel_id)
        res.elapsed_ms = int((time.time() - t0) * 1000)
        self._log(res, draft)
        return res

    def _bump(self, guild_id: str, channel_id: str) -> None:
        k = f"{guild_id}:{channel_id}"
        self._fails[k] = self._fails.get(k, 0) + 1

    def _log(self, res: PublishResult, draft: Draft) -> None:
        """发布留痕（供日后核对"到底发没发"）。"""
        try:
            path = self._store.path + ".publish.log"
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t"
                    f"{res.guild_id}\t{res.channel_id}\t"
                    f"{'OK' if res.ok else 'FAIL'}\t{res.title}\t"
                    f"{res.share_url}\t{res.error}\n")
        except OSError:
            pass          # 留痕失败不该影响发布本身
