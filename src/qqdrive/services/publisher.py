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
    share_url: str = ""          # 帖子分享短链
    error: str = ""
    elapsed_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "guild_id": self.guild_id, "channel_id": self.channel_id,
                "title": self.title, "feed_id": self.feed_id,
                "post_share_url": self.share_url,
                "duplicated": self.duplicated, "blocked": self.blocked,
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

    def __init__(self, store: Store, client: BaseChannelClient,
                 guard: PublishGuard | None = None, *,
                 max_attempts_per_target: int = 3) -> None:
        self._store = store
        self._client = client
        self._guard = guard or PublishGuard()
        self._max_attempts = max(1, max_attempts_per_target)
        #: 每个目标的连续失败次数 —— 到上限就熔断本轮
        self._fails: dict[str, int] = {}

    def tripped(self, guild_id: str, channel_id: str) -> bool:
        """该目标本轮是否已熔断。"""
        return self._fails.get(f"{guild_id}:{channel_id}", 0) >= self._max_attempts

    async def publish(self, guild_id: str, channel_id: str, draft: Draft,
                      *, dry_run: bool = False) -> PublishResult:
        """发一条草稿。"""
        t0 = time.time()
        res = PublishResult(ok=False, guild_id=guild_id, channel_id=channel_id,
                            title=draft.title)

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
        #   单号时 `account_pool` 是 None，下面三处全部跳过 —— 行为与以前一致。
        pool = getattr(self._client, "account_pool", None)
        if pool is not None:
            pool.rotate()
        try:
            data = await self._client.call("publish-feed", args)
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
            if is_permission_error(msg):
                # 记黑名单，避免反复撞同一个墙
                self._store.block_target(guild_id, channel_id, msg)
                res.blocked = True
            self._bump(guild_id, channel_id)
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
