"""投放编排 + 存活巡检（可复用服务）。

原先这两段写死在 `cli._rollout` / `cli._check_alive` 里。`daily` 也要用，
照抄一遍意味着**以后改投放纪律要改两处** —— 两处迟早会分叉。
这里抽出来，CLI 与 daily 共用同一份。

三个函数：

    rollout()            成批投放（选材 → 拟稿 → 发 → 记台账）
    check_alive()        巡检已发帖子的存活率（**唯一拿得到的真实反馈**）
    retire_dead_targets() 把存活率归零的目标从自动投放里摘掉
"""

from __future__ import annotations

import asyncio
import collections
import random
import threading
from dataclasses import dataclass
from typing import Any, Callable

from qqdrive.core.errors import QQDriveError
from qqdrive.services.composer import compose
from qqdrive.services.source import SourceError, make_source

LogFn = Callable[[str], None]

#: 巡检已发帖时的间隔（秒）—— 读接口 0.4 QPS 是可持续的，2 秒很宽裕。
ALIVE_GAP = 2.0

#: 发帖间隔的抖动系数（相对 `PUBLISH_GAP_SECONDS`）。
#:
#: 固定 30 秒 = 机器节拍。社区（cq-picsearcher / NoneBot 系）一致的实战经验是
#: **间隔要随机**，固定间隔是最容易被识别出来的特征之一。这里取 0.75×–1.6×，
#: 均值约 1.17×，等于顺手把平均节奏也放慢一点。
#:
#: ⚠️ 这只是"少留一份证据"，**不是**封禁的解药：真正的原因是号 × 版块被版主封。
GAP_JITTER = (0.75, 1.6)


def _jitter(gap: float) -> float:
    """给间隔加随机抖动。`gap <= 0`（测试/演示）原样返回，免得跑不动。"""
    if gap <= 0:
        return 0.0
    return gap * random.uniform(*GAP_JITTER)

#: 帖子**真的没了**的特征 —— 只有命中这些才算「已删」。
#:
#: 2026-10-20 实测原文：`ChannelError: 呀，来晚了，数据已被删除`。
#: 只有这一句（以及"不存在/已被屏蔽"这类同义句）是**平台对帖子的回答**。
_DEAD_HINTS = ("已被删除", "不存在", "已被屏蔽", "内容违规", "已被删除或屏蔽")

#: 这次**根本没问到**的特征 —— 不是帖子的答案，是接口/账号的问题。
#:
#: ⚠️ 绝对不能记成「已删」。2026-10-20 18:00 那轮就是这么错的：
#: 原实现 `except QQDriveError: alive = False` —— 任何错误都算"已删"，
#: 于是 `请求失败，请稍后重试`（临时抖动，重试就好）和 `账号被冻结`
#: 全被写成了"帖子已被删"。200 条里被判 180 条已删（存活率 10%），
#: 复核 12 条发现 **4 条是误判**（真删 8 条）⇒ 误判率约 1/3。
#:
#: 后果比"数字难看"严重得多：`retire_dead_targets` 拿这张表算存活率，
#: 存活率 < 30% 就**永久退役**那个频道 —— 一轮坏数据能把投放池清空。
_TRANSIENT_HINTS = ("请稍后重试", "操作过于频繁", "请求失败", "超时", "timeout",
                    "账号被冻结", "账号被封禁", "网络", "连接")

#: 「这个号进不去这个频道」的特征 —— **结构性**的，与"帖子还在不在"无关。
#:
#: ⚠️ 与 `_TRANSIENT_HINTS` 的区别决定了**要不要中止巡检**（2026-10-26）：
#: 全号被冻结 / 接口在限 ⇒ 这轮数据不可信，该停；
#: 三个号都不在这个老频道里 ⇒ 只是我们没覆盖到，记「查不到」就够了，天天如此。
#: 混在一起算，等于只要入群覆盖不够就永远中止 —— 换号修了也白修。
_PERM_HINTS = ("暂无权限", "无权限", "没有权限", "权限不足")

#: 撞到写限流后的**首次**退避秒数，之后翻倍。
#:
#: 实测（2026-10-13 17:00 那轮）：`PUBLISH_GAP_SECONDS=30` 的**固定**间隔已经不够 ——
#: 连续 16 条全部 `操作过于频繁`，而当时的实现只是"记一笔、换下一个目标"，
#: 于是它**一直在撞同一堵墙**，每撞一次都在加深限流。
RATE_BACKOFF = 60.0
RATE_BACKOFF_MAX = 600.0
#: 连续撞几次限流就**结束本轮**。
#: 平台明确在说"太频繁"，继续撞只会把恢复时间推得更远；剩下的留给下一轮。
MAX_RATE_HITS = 5


@dataclass(slots=True)
class Target:
    """一个投放目标。"""

    name: str
    guild_id: str
    channel_id: str


@dataclass(slots=True)
class RolloutStats:
    """一次成批投放的结果。"""

    ok: int = 0
    dup: int = 0
    blocked: int = 0
    #: 被自家护栏挡下的目标数（白名单 / 每日上限）
    rejected: int = 0
    #: **撞平台写限流的次数**。与 fail 分开：这个数一高就说明该降速了。
    rate_limited: int = 0
    #: 「暂无权限」但**根因是发帖号不在频道里**的次数（账号问题，非版块问题）。
    #:
    #: ⚠️ 单列一项、且**不并入 blocked** —— 二者在日志里长得一模一样，
    #: 混在一起就会把"该去补入群"误读成"版块不可发"（2026-10-16 实测误读）。
    not_joined: int = 0
    #: 「账号被封禁」次数 —— **这个号在这个版块里被封了**。
    #:
    #: ⚠️ 同样单列、不并入 `blocked`：版块本身是好的（换号可能还能发），
    #: 拉黑版块会把"能发的版块"永久扔掉；也**不并入 `fail`**（它不是网络抖动
    #: 那种可重试的失败，换个资源重试没用）。2026-10-18 发现它一直藏在 fail 里，
    #: 轮次表上完全看不见 —— 那天 16 次封禁，一条都没人注意到。
    banned: int = 0
    #: 发帖号被**平台冻结**（`账号被冻结，无法发帖`）的次数 —— 与 `banned` 分开：
    #: `banned` 是号 × 版块（换号还能发），`frozen` 是号的全局状态。
    #: 走到这里意味着**所有号都冻结了**，本轮投放会就此打住（见主循环）。
    #: 2026-10-20 加：主号冻结后每个目标都白撞一次，成功率从 10/10 掉到 5/10。
    frozen: int = 0
    #: 顶替上来的**替补目标**数（某个目标这轮发不出去，换池子里另一个顶上）。
    substituted: int = 0
    fail: int = 0
    pool: int = 0
    targets: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"ok": self.ok, "dup": self.dup, "blocked": self.blocked,
                "rejected": self.rejected, "rate_limited": self.rate_limited,
                "not_joined": self.not_joined, "banned": self.banned,
                "frozen": self.frozen,
                "substituted": self.substituted,
                "fail": self.fail, "pool": self.pool, "targets": self.targets}


#: 命中这些情况时「这个目标这一轮已经废了」⇒ 值得**换一个目标**顶上。
#:
#: ⚠️ 不含 `fail`（网络抖动，换目标也未必好，且可能只是这一条素材的问题）
#:    与 `rate_limited`（平台在压我们，换频道只会撞更多墙）。
_SUBSTITUTE_ON = "blocked", "not_joined", "banned"


async def rollout(app: Any, targets: list[Target], *, per: int = 3,
                  style: str = "minimal", pan: str = "quark",
                  dry_run: bool = False, allow_adult: bool = False,
                  own_dir: str = "", own_exclude: tuple[str, ...] = (),
                  rate_backoff: float = RATE_BACKOFF,
                  rate_backoff_max: float = RATE_BACKOFF_MAX,
                  max_rate_hits: int = MAX_RATE_HITS,
                  source: Any = None, intro: str = "",
                  group_invite: str = "",
                  spare: Callable[[Target], Target | None] | None = None,
                  max_sub: int = 0,
                  log: LogFn | None = None) -> RolloutStats:
    """对一批目标成批投放。

    逐目标推进，每个目标最多成功 `per` 条；去重 / 黑名单 / 熔断 / 配额
    都由 `Publisher` 负责，本函数只负责"换下一个资源 / 换下一个目标"的编排。

    Args:
        spare: **替补目标**的来源（可调用，参数是"刚废掉的那个目标"，
            返回 None 表示池子空了）。
            某个目标这轮一条都没发出去、且原因是"这个目标废了"
            （被封禁 / 未入群 / 版块拉黑）时，用它拎一个顶上。
            2026-10-18 加：12:00 那轮 10 个目标里 5 个被封禁 ⇒ 只发出 5 条，
            而池子里还有 80 多个没试过的频道在排队。
        max_sub: 最多替补几个（防止素材池被吃干）。
    """
    log = log or (lambda _m: None)
    stats = RolloutStats(targets=len(targets))
    if not targets:
        return stats

    # ★ 发帖执行许可（2026-11-02 卡密系统）：每轮投放开始前必须从授权
    #   服务器（wanp.tian1she.xyz）换到一枚服务器私钥签名的短时效令牌。
    #   启动闸跑在客户端、理论上可被 patch；但「发帖的执行许可」在
    #   服务器手里 —— 禁卡 / 盗版客户端在这里现行，离线 patch 没用。
    #   dry_run（测试）与 LICENSE_ENFORCE=0（app.license=None）都放行。
    lm = getattr(app, "license", None)
    if lm is not None and not dry_run:
        ok, why = lm.action_token("publish")
        if not ok:
            log(f"[授权] ❌ {why} —— 本轮不发（执行许可在服务器，重启也没用）")
            return stats
        log("[授权] 发帖许可 ok")

    # ★ 把日志接到 Publisher 上 —— 否则「暂无权限但**不**拉黑」这个判断
    #   在日志里完全看不见，跟版块级拒绝长得一模一样（2026-10-16 就是这样
    #   误读了 21:00 那轮，把"账号没入群"当成"版块不可发"）。
    pub = getattr(app, "publisher", None)
    if pub is not None and hasattr(pub, "set_log"):
        pub.set_log(log)

    # ⚠️ 备选池的余量是 **+5 条**而不是早期的 **×3**：
    #    现在每个名额都要付一次**真实的写操作**（夸克=转存、迅雷=建分享），
    #    ×3 等于为用不上的素材白白转存/建链一堆。
    want = per * len(targets) + 5
    label = getattr(source, "pan", pan)
    if source is not None and label == "multi":
        label = "多账号(" + ",".join(sorted({c.pan for c in source.combos})) + ")"
    log(f"[准备] {len(targets)} 个目标 × {per} 条；源={label}，备选池上限 {want}")
    # ⚠️ 传进来的 `source` 优先（多账号聚合源由调用方装配好），
    #    否则按单个 `pan` 建 —— 两种路径对下游完全一样（都是 `Source`）。
    src = source if source is not None else make_source(
        pan, app.config, app.store.path, allow_adult=allow_adult,
        own_dir=own_dir, own_exclude=own_exclude)
    # ★ 选材时**跳过这些目标已经发过的**。
    #   不跳的话 `pool()` 每轮从头顺序取，第二轮取到的还是同样那几条、
    #   全被判重复，走到池子尽头就没了 —— 于是"扩大取材范围"根本不产生新材料。
    keys_of = [(t.guild_id, t.channel_id) for t in targets]
    skip = app.store.published_keys_for(keys_of)
    # ★ 第二层：`同名异写`（编号/日期/版本前缀不同）也是"已经发过" ——
    #   `61.宝可梦…` 与 `B 宝可梦…` 的 resource_key 不同，但读者看到的是同一个东西。
    skip_d = app.store.published_dedupe_keys_for(keys_of)
    if skip:
        log(f"   目标已发过 {len(skip)} 个资源，选材跳过"
            + (f"（含 {len(skip_d)} 个同名异写键）" if skip_d else ""))
    pool = src.pool(want, log=log, skip_keys=skip, skip_dedupe=skip_d)
    stats.pool = len(pool)
    log(f"[准备] 备选池 {len(pool)} 条")
    if not pool:
        log("[中止] 没有可用素材")
        return stats

    gap = app.config.publish.gap_seconds
    #: **推广尾巴**（简介 + 群引流行）每隔几条带一次（1 = 每条都带）。
    #: 每条都带 = 除了资源名和链接，其余逐字相同 ⇒ 平台数重复度就能判违规。
    promo_every = max(1, int(getattr(app.config.publish, "promo_every", 1) or 1))
    pi = 0
    rate_hits = 0
    #: 进行中的目标队列 —— 用 list 而不是迭代器，替补可以直接 append 进来。
    queue = list(targets)
    subs = 0
    ti = 0
    while ti < len(queue):
        t = queue[ti]
        ti += 1
        log(f"--- {t.name} ({t.guild_id}/{t.channel_id}) ---")
        got = 0
        #: 这个目标"这轮已经废了"的原因（见 `_SUBSTITUTE_ON`）；空串 = 不是目标的问题
        dead = ""
        while got < per and pi < len(pool):
            r = pool[pi]
            # ★ 推广尾巴按比例稀疏（`PUBLISH_PROMO_EVERY`，默认 1 = 每条都带）。
            #   每条都挂同一句简介 + 同一个群号 ⇒ 服务协议 8.2 的「频繁发布相同、
            #   相似形式、内容的广告信息」和「导流到其他平台的联系方式」同时命中。
            #   设成 3 ⇒ 只有「资源名 + 链接」（平台上最主流的正常分享形态）。
            tail = promo_every > 1 and (pi % promo_every) != 0
            draft = compose(r.name, r.share_url, r.passcode, style=style,
                            specs=r.specs, status=r.status,
                            intro="" if tail else intro,
                            group_invite="" if tail else group_invite)
            res = await app.publisher.publish(t.guild_id, t.channel_id, draft,
                                              dry_run=dry_run)
            if res.ok:
                got += 1
                stats.ok += 1
                rate_hits = 0                # 成功了就说明限流过去了
                who = f"[{res.account}] " if res.account else ""
                log(f"   ✅ {who}{draft.title[:26]}  → {res.feed_id or '-'}")
                pi += 1
                await asyncio.sleep(_jitter(gap))
            elif res.duplicated:
                # 纯本地判断，没碰平台 —— **不用等**
                stats.dup += 1
                pi += 1
                continue
            elif res.rejected:
                # ★ **被自家护栏挡下也要停**。实测踩过：2026-10-12 21:00 那轮，
                #   「115网盘影视交流」被白名单拒了 14 次，每次都 `pi += 1`，
                #   **把整个素材池吃干净了** —— 后面所有目标一条都发不出去。
                #   护栏拒绝是"这个目标不该投"，不是"换个资源再试"。
                #   同样是本地判断，不用等。
                stats.rejected += 1
                log(f"   🚫 {res.error[:60]}")
                break
            elif res.blocked:
                stats.blocked += 1
                log(f"   ⛔ {res.error[:60]}")
                dead = "blocked"
                await asyncio.sleep(_jitter(gap))     # blocked 是**平台**回的，占它的写配额
                break                        # 整个目标不可发，换下一个目标
            elif res.account_not_joined:
                # ★ 发帖号不在这个频道里 —— 换素材重试是**纯浪费**（同一句话会回来）。
                #   但**不记黑名单**：版块是好的，号补齐入群就能发。
                stats.not_joined += 1
                log(f"   🔑 {res.error[:100]}")
                dead = "not_joined"
                break                        # 换下一个目标
            elif res.rate_limited:
                # ★ **平台在说"太频繁了" —— 必须真退避，而且不能一直撞。**
                #   实测（2026-10-13 17:00 那轮）：30 秒的固定间隔已经不够了，
                #   连续 16 条全部限流，而实现只是"记一笔、换下一个目标"，
                #   于是它一直在撞同一堵墙 —— 每撞一次都在加深限流。
                stats.rate_limited += 1
                rate_hits += 1
                if rate_hits >= max_rate_hits:
                    log(f"   ⛔ 连续 {rate_hits} 次限流 —— 平台在压我们，"
                        f"本轮就此打住（剩下的留到下一轮）")
                    return stats
                if res.account_switched:
                    # ★ 多 QQ 号：已经换到另一个号了 —— **不再指数退避**。
                    #   退避是"等同一堵墙冷却"，换号后墙已经换了一堵，
                    #   再等 60→120→240 秒纯属浪费。用普通间隔立刻重试。
                    #   ⚠️ `rate_hits` **照样累加**：号再多也不能无限试，
                    #   上面那个熔断上限是所有号的兜底。
                    wait = _jitter(gap)
                    log(f"   🔁 撞限流，已切换 QQ 号（第 {rate_hits} 次），"
                        f"等 {wait:.0f}s 后换号重试")
                    await asyncio.sleep(wait)
                else:
                    wait = min(rate_backoff * (2 ** (rate_hits - 1)), rate_backoff_max)
                    log(f"   ⏳ 撞限流，退避 {wait:.0f}s（第 {rate_hits} 次）")
                    await asyncio.sleep(wait)
                continue                     # ⚠️ 不推进 pi：这条资源还没发出去
            else:
                err = res.error or ""
                # ★ 「账号被冻结」= **号池整体被平台冻住**，跟具体版块、具体素材都没关系。
                #   换目标、换素材都是白烧 —— 本轮直接收手（和"连续限流"同理）。
                #   2026-10-20 加：主号冻结后每个目标先撞它一次，一条素材被吃掉 ⇒
                #   10 条素材池只撑得住 5 个目标，连续 6 轮 5/10。
                if res.frozen:
                    stats.frozen += 1
                    log(f"   🧊 {err[:70]}")
                    log("   ⛔ 所有发帖号都被冻结 —— 本轮投放就此打住，"
                        "剩下的留到下一轮（别拿冻结的号硬撞）")
                    return stats
                # ★ 「账号被封禁」= **这个号在这个版块里被封**，不是"版块不可发"、
                #   也不是限流：换个号可能还能发。所以三件事都要做对 ——
                #   不拉黑版块（会永久扔掉一个能发的版块）、不当作可重试的普通失败
                #   （换素材重试是纯浪费）、**单列计数 + 单独标记**。
                #   2026-10-18 踩：这行原来不带号名，一天 16 次封禁一条都查不出是哪个号
                #   （`ok` 那行有 `[主号]`，失败那行没有），只能靠猜。
                who = f"[{res.account}] " if res.account else ""
                if res.banned or "账号被封禁" in err:
                    stats.banned += 1          # 不并入 fail：它不是可重试的失败
                    log(f"   🚷 {who}{draft.title[:22]}  {err[:52]}")
                    # ★ 走到这里说明**号池里每个号都被这个版块封了**（换号重试已经
                    #   在 `Publisher` 里做过）⇒ 换素材也是同一批号、还会被封。
                    #   所以别再烧素材和 40 秒间隔，直接换目标。
                    dead = "banned"
                    break
                else:
                    stats.fail += 1
                    log(f"   ❌ {who}{draft.title[:22]}  {err[:52]}")
                if app.publisher.tripped(t.guild_id, t.channel_id):
                    log("   [熔断] 该目标连续失败达上限，跳过")
                    await asyncio.sleep(_jitter(gap))
                    break
                pi += 1                      # 失败不算"已发"，换下一个资源
                await asyncio.sleep(_jitter(gap))
        log("")
        # ★ 轮内替补：这个目标一条都没发出去、且原因在目标本身（封禁/未入群/拉黑）
        #   ⇒ 从池子里再拎一个顶上，别让这一轮白白少发几条。
        #   ⚠️ 素材池空了就别补了（补上来也没东西可发）；
        #   ⚠️ 限流/普通失败**不补**（换目标只会撞更多墙，见 `_SUBSTITUTE_ON`）。
        if (got == 0 and dead in _SUBSTITUTE_ON and spare is not None
                and subs < max_sub and pi < len(pool)):
            # ⚠️ 把"死掉的这个目标"传回去：调用方据此把它**整个频道**排除
            #   （而不是只排除这一个版块 —— 同一频道里换下一个版块再撞一遍，
            #    2026-10-18 18:00 白烧了 6 次调用）。
            nt = spare(t)
            if nt is not None:
                subs += 1
                stats.substituted += 1
                log(f"   ↪ {t.name[:14]} 这轮发不出去（{dead}）⇒ 换 "
                    f"{(nt.name or nt.guild_id)[:14]} 顶上")
                queue.append(nt)
    log(f"[投放小结] 目标 {stats.targets} · 成功 {stats.ok} · 封禁 {stats.banned} · "
        f"未入群 {stats.not_joined} · 限流 {stats.rate_limited} · 拉黑 {stats.blocked} · "
        f"其它失败 {stats.fail}"
        + (f" · 冻结 {stats.frozen}" if stats.frozen else "")
        + (f" · 替补 {stats.substituted}" if stats.substituted else ""))
    # ★ 云端记账（2026-11-02）：本轮实际发布数回报授权服务器 —— 用量审计 +
    #   异常量自动打标。fire-and-forget（回执失败不影响任何业务）。
    if lm is not None and not dry_run and getattr(stats, "ok", 0) > 0:
        threading.Thread(target=lm.report_publish, args=(stats.ok,),
                         name="license-report", daemon=True).start()
    return stats


def _account_tokens(app: Any) -> list[str]:
    """发帖号池里**能取到 token** 的那些号。单号 / 没配池 ⇒ 空列表。

    空列表代表"用 client 自己那个号问"（行为与多号改造前逐字一致）。
    """
    pool = getattr(getattr(app, "client", None), "account_pool", None)
    out: list[str] = []
    for acc in (getattr(pool, "accounts", None) or []):
        try:
            tk = str(acc.secret() or "")
        except Exception:  # noqa: BLE001 —— 取不到就当没这个号（幽灵号）
            tk = ""
        if tk:
            out.append(tk)
    return out


async def _probe_feed(app: Any, guild_id: str, feed_id: str, tokens: list[str],
                      cache: dict[str, tuple[str, str]]) -> tuple[str, str]:
    """查一条帖子的存活 → `(结论, 提问用的 token)`。

    结论四选一：`alive` / `dead` / `perm`（号没入群，结构性）/ `unknown`（没问到，可疑）。

    ⚠️ **必须换着号问**（2026-10-26 修）。`get-feed-detail` 的权限是**按号**判的：
    三个号的入群覆盖并不相同（实测四号 22 / 五号 10 / 六号 10，并集 31），
    用轮换号去问一个"只有别的号在里面"的频道，拿回来的是「当前暂无权限」——
    这句话既不是"帖子还在"也不是"帖子没了"，只能算**没问到**。

    修之前它被当成「查不到」，实测 200 条里 120+ 条落进这个桶，
    过半就触发中止 ⇒ **存活率从 2026-10-25 起一直没再更新过**，
    而 `retire_dead_targets` 全靠这张表下架频道。

    ⚠️ **`perm` 与 `unknown` 必须分开**（同一轮修的第二步）。中止闸的原意是
    "多半是号被冻 / 接口在限，这轮数据不可信"；而"三个号都不在这个老频道里"
    是**结构性的、每天都在的**，拿它去触发中止，等于只要覆盖率不够就永远中止
    ⇒ 换号修了也白修（实测 45 条里 23 条是 perm，51% 又踩线）。

    `cache` 按**频道**记住本轮结论：`("ok", token)` 表示这个号问得通，
    后面同一频道的记录直接用它；`("perm"/"unknown", "")` 表示三个号都不行，
    后面同频道的记录不再白试（一次巡检只付一次试错成本）。

    ⚠️ 缓存里第二档存的**就是结论本身**（`perm` / `unknown`），不是 `"miss"` ——
    写成 `("miss", why)` 的话，命中缓存时要再从第二格还原一次，漏掉就会
    把"没入群"错算成「已删」（2026-10-26 踩过，11 条全判死）。
    """
    hit = cache.get(guild_id)
    if hit is not None:
        kind, token = hit
        if kind != "ok":
            return kind, ""        # "perm" / "unknown" 原样透传
        order: list[str] = [token]
    else:
        order = list(tokens)

    call_as = getattr(app.client, "call_as", None)
    last = ""                      # 最后一次的错误串，用来区分"没入群"和"没问到"
    for tk in order:
        try:
            if tk and call_as is not None:
                await call_as(tk, "get-feed-detail",
                              {"feed_id": feed_id, "guild_id": guild_id})
            else:
                await app.client.call("get-feed-detail",
                                      {"feed_id": feed_id, "guild_id": guild_id})
        except QQDriveError as exc:
            last = str(exc)
            if any(h in last for h in _DEAD_HINTS):
                cache[guild_id] = ("ok", tk)
                return "dead", tk
            continue          # 没入群 / 被冻结 / 在限 —— 这个号没答上来，换下一个
        cache[guild_id] = ("ok", tk)
        return "alive", tk
    why = "perm" if any(h in last for h in _PERM_HINTS) else "unknown"
    cache[guild_id] = (why, "")
    return why, ""


async def check_alive(app: Any, *, limit: int = 200, gap: float = ALIVE_GAP,
                      log: LogFn | None = None,
                      tokens: list[str] | None = None) -> dict[str, int]:
    """巡检已发帖子的存活率。

    **这是本项目唯一拿得到的真实反馈** —— 平台不给点赞/评论数，
    但"帖子还在不在"可以查。它能回答：哪个频道愿意留我们的帖。

    `tokens` 不给就从号池里取（多号时一个频道会换着号问，见 `_probe_feed`）。
    """
    log = log or (lambda _m: None)
    recs = app.store.list_published(limit=limit)
    views = list(tokens) if tokens is not None else _account_tokens(app)
    views = views or [""]
    log(f"[巡检] {len(recs)} 条已发帖记录"
        + (f"（{len(views)} 个号换着问）" if len(views) > 1 else ""))
    stat: collections.Counter[str] = collections.Counter()
    cache: dict[str, tuple[str, str]] = {}
    blind = 0          # 「没问到」的条数（口径见下方中止闸，不含"号没入群"）
    for i, r in enumerate(recs, 1):
        gid, ch = r["guild_id"], r["channel_id"]
        fid = r.get("feed_id") or ""
        name = r.get("resource_name") or ""
        if not fid:
            stat["(无 feed_id，跳过)"] += 1
            continue
        status, _tk = await _probe_feed(app, gid, fid, views, cache)
        if status in ("perm", "unknown"):
            # ★ **没问到答案，就什么结论都不下。**
            #   不写 `record_survival`：那条帖子的旧结论原样保留。
            #   写 0 等于替平台宣布"这帖没了"，而这个判断会一路传到
            #   `retire_dead_targets` 去**永久下架**一个频道（见 _TRANSIENT_HINTS 说明）。
            stat["查不到(未覆盖)"] += 1
            if status == "unknown":
                blind += 1
            # 中止闸只看 `blind`（号被冻 / 接口在限这类**临时**的没问到）：
            # "三个号都不在这个老频道里"是结构性的、天天如此，拿它触发中止
            # 就等于覆盖率不够时巡检永远不干活（2026-10-26 实测 45 条里 23 条
            # 是 perm，51% 又踩线）。继续跑只会把剩下的也糟蹋掉，且要多花几十分钟。
            if i >= 20 and blind > i * 0.5:
                log(f"   ⛔ 已查 {i} 条，其中 {blind} 条问不到（号被冻/接口在限，"
                    f"过半）—— 本轮巡检不可信，就此中止，不覆盖已有结论")
                log(f"[巡检完成] {dict(stat)}")
                return dict(stat)
        else:
            stat["存活" if status == "alive" else "已删"] += 1
            app.store.record_survival(gid, ch, r["resource_key"], feed_id=fid,
                                      resource_name=name, alive=(status == "alive"))
            if i % 10 == 0:
                log(f"   …{i}/{len(recs)}")
        await asyncio.sleep(gap)
    log(f"[巡检完成] {dict(stat)}")
    return dict(stat)


def retire_dead_targets(app: Any, *, min_posts: int = 3, max_rate: float = 0.3,
                        log: LogFn | None = None) -> list[dict]:
    """把**存活率过低**的目标从自动投放里摘掉。

    ⚠️ 判据是**比率**不是"存活数 = 0"：实测有目标从 2/2 掉到 **1/6（17%）**，
    "存活数 = 0"抓不到它，它会一直被投下去。

    ⚠️ **样本不够不动手**（`min_posts`）：2 条帖子全被删也可能只是运气，
    拿它下架一个频道是过拟合。实测「二次元动漫资源库」6 条全删才是可信信号。

    ⚠️ 退役**不是删除** —— 台账里留 `state='retired'` 与原因，
    以后能回答"当初为什么把它摘了"。
    """
    log = log or (lambda _m: None)
    dead = app.store.dead_targets(min_posts=min_posts, max_rate=max_rate)
    for d in dead:
        reason = f"存活率 {d['rate']*100:.0f}%（{d['alive']}/{d['total']}）"
        app.store.retire_target(d["guild_id"], d["channel_id"], reason)
        log(f"   [退役] {d['guild_id']}/{d['channel_id']}  {reason}")
    if not dead:
        log("   （没有需要退役的目标）")
    return dead


def parse_targets(spec: str) -> list[Target]:
    """`guild_id:channel_id[:名称],...` → `[Target]`。"""
    out: list[Target] = []
    for item in (spec or "").split(","):
        parts = item.strip().split(":")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            continue
        out.append(Target(name=parts[2] if len(parts) > 2 else parts[0],
                          guild_id=parts[0], channel_id=parts[1]))
    return out


__all__ = ["Target", "RolloutStats", "rollout", "check_alive",
           "retire_dead_targets", "parse_targets", "SourceError"]
