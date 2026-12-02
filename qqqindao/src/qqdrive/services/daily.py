"""每日运营编排：把"血液"从别人频道搬进我们的盘，再把我们的帖子铺出去。

## 为什么要有它

需求方口径（2026-10-12）：

> 「每天发新的频道，每天需要获取新鲜的血液来维持运转」

存量是**会耗尽的**：迅雷盘里现成素材 44 条、夸克已解析链 143 条，
按每天几十条的量三两天就见底。真正源源不断的入口是**新频道里的口令** ——
采集 → 解析 → 转存 → 换成我方链 → 投放，这条线不断，才有得发。

## 八个阶段

| 阶段 | 动作 | 性质 |
| --- | --- | --- |
| ① 退役 | 存活率归零的目标从自动投放里摘掉 | 写（本地库） |
| ② 校正 | 拉"我加入的频道"，修正本地标记 | 读 |
| ③ 纳新 | 按关键词搜频道并登记 | 读 |
| ④ 入群 | 对未加入的频道执行 join | **写（外部可见）** |
| ⑤ 版块 | 拉版块列表落库 | 读 |
| ⑥ 采集 | 采新频道帖子（评论里常藏口令） | 读 |
| ⑦ 解析 | 口令 → 分享链 | 读（本地签名服务） |
| ⑧ 投放 | 按台账排序 rollout | **写（外部可见）** |
| ⑨ 巡检 | 存活率回收，供明日退役用 | 读 |

⚠️ **阶段之间互不阻塞**：任何一个阶段炸了，后面的照跑。
一次搜索失败不该让今天一条都不发 —— 但失败必须**出现在日报里**，
不能悄悄跳过（本仓母题）。

⚠️ **每个阶段都有上限**（见 `DailyConfig`）。④⑧ 是外部可见的写操作，
"一天涌进几十个频道"比"一天一个"可疑得多。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from qqdrive.core.errors import QQDriveError
from qqdrive.services import autopause
from qqdrive.services.prospector import Prospector
from qqdrive.services.rollout import (
    Target,
    check_alive,
    retire_dead_targets,
    rollout,
)

LogFn = Callable[[str], None]


@dataclass(slots=True)
class DailyReport:
    """一天一轮的量化记录。"""

    started_at: int = field(default_factory=lambda: int(time.time()))
    finished_at: int = 0
    retired: int = 0
    joined_known: int = 0
    discovered: int = 0
    joined: int = 0
    join_failed: int = 0
    boards: int = 0
    collected: int = 0
    feeds_new: int = 0
    resolved: dict[str, Any] = field(default_factory=dict)
    rollout: dict[str, Any] = field(default_factory=dict)
    alive: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"started_at": self.started_at, "finished_at": self.finished_at,
                "retired": self.retired, "joined_known": self.joined_known,
                "discovered": self.discovered, "joined": self.joined,
                "join_failed": self.join_failed, "boards": self.boards,
                "collected": self.collected, "feeds_new": self.feeds_new,
                "resolved": self.resolved, "rollout": self.rollout,
                "alive": self.alive, "errors": self.errors}

    def render_markdown(self) -> str:
        """日报正文（落盘，供第二天对照）。"""
        t0 = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.started_at))
        t1 = time.strftime("%H:%M", time.localtime(self.finished_at or self.started_at))
        lines = [
            f"# 每日运营日报 {time.strftime('%Y-%m-%d', time.localtime(self.started_at))}",
            "",
            f"运行窗口：{t0} → {t1}",
            "",
            "## 纳新",
            "",
            f"- 云端报告已加入：**{self.joined_known}** 个频道",
            f"- 新发现并登记：**{self.discovered}** 个",
            f"- 本轮加入：**{self.joined}** 个（失败 {self.join_failed}）",
            f"- 版块落库：**{self.boards}** 条",
            "",
            "## 采血",
            "",
            f"- 采集频道：{self.collected} 个，新帖 {self.feeds_new} 条",
            f"- 口令解析：`{self.resolved}`",
            "",
            "## 投放",
            "",
            f"- `{self.rollout}`",
            "",
        ]
        # ⚠️ 「暂无权限」里最容易被误读的一类：**发帖号不在频道里**（账号问题，
        #    不是版块问题）。单列出来并给出可执行动作 —— 否则只会被当成"版块不可发"，
        #    而那些版块**并没有被拉黑**，下一轮还会再撞一次，无限循环。
        if int((self.rollout or {}).get("not_joined") or 0) > 0:
            lines += [
                f"> 🔑 **发帖号未入群 {self.rollout['not_joined']} 次** —— "
                "这些目标的版块是好的，只是当前 QQ 号没加入该频道（**未拉黑**）。",
                "> 补齐：`python tools/join_pool.py <该号的 token 文件>`，"
                "然后用 `python -m qqdrive qq-accounts --joins` 复核。",
                "",
            ]
        lines += [
            "## 存活巡检",
            "",
            f"- `{self.alive}`",
            f"- 本轮退役目标：{self.retired} 个",
            "",
        ]
        if self.errors:
            lines += ["## ⚠️ 出错（这些阶段没能完成）", ""]
            lines += [f"- {e}" for e in self.errors]
            lines.append("")
        return "\n".join(lines)


class DailyRunner:
    """每日一轮的编排器。"""

    def __init__(self, app: Any, *, dry_run: bool = False,
                 log: LogFn | None = None, pan: str = "", style: str = "",
                 rollout_targets: int = 0, rollout_per: int = 0) -> None:
        self._app = app
        self._cfg = app.config.daily
        self._dry = dry_run
        self._log: LogFn = log or (lambda _m: None)
        #: 本轮**搜索发现**的频道 id（`_join` 只加这些）。
        #: None = 没跑纳新阶段 → 不限制（手工 `--stages join` 时的兜底）。
        self._fresh_ids: set[str] | None = None
        # 命令行覆盖（配置是 frozen dataclass，不能就地改）
        self._pan = pan or self._cfg.pan
        self._style = style or self._cfg.style
        self._target_limit = rollout_targets or self._cfg.rollout_targets
        self._per = rollout_per or self._cfg.rollout_per
        self.report = DailyReport()
        #: 停机中的**试探轮**（1 个目标、不替补）—— 由 `autopause.decision()` 打开。
        self._probe = False
        #: 多账号池（按需加载；加载失败**不致命**，退回单账号）
        self._registry: Any = None
        self._rotator: Any = None

    # --- 阶段包装 ---

    async def _stage(self, name: str, fn: Callable[[], Any]) -> Any:
        """跑一个阶段；炸了记进日报，**不打断后面的阶段**。"""
        self._log(f"=== [{name}] ===")
        try:
            return await fn()
        except Exception as exc:  # noqa: BLE001 - 一个阶段不该拖垮一整天
            msg = f"{name}: {type(exc).__name__}: {exc}"
            self._log(f"   ⛔ {msg}")
            self.report.errors.append(msg)
            return None

    # --- 编排 ---

    async def run(self, *, stages: set[str] | None = None) -> DailyReport:
        """跑一轮。

        Args:
            stages: 只跑指定阶段（名字见下）。None = 全跑。
                用在"今天只想补一次解析"这种场景。
        """
        want = stages or {"retire", "sync", "discover", "join", "boards",
                          "collect", "resolve", "rollout", "alive"}
        # ★ 自动停机闸（2026-10-25）：连续几轮一条都发不出去（且全是封禁/冻结）
        #   就停下来。理由是那些空转不是白费，而是在给平台递"屡教不改"的证据 ——
        #   规则里那是加重条款（7 天 → 30 天 + 黑名单 + 永久禁止入群）。
        #   只在跑**全流程**时检查：单跑采集/解析这类局部阶段不该被拦。
        #   停机后还有两条自动恢复路径（加号 / 12 小时一次的试探轮），见 autopause。
        if stages is None:
            go, msg, probe = autopause.decision(self._daily_dir(),
                                                labels=self._account_labels())
            if msg:
                self._log(msg if msg.startswith("[") else f"[停机] {msg}")
            if not go:
                # 停机轮必须**清空**上一轮的投放数字：同一个 runner 复用时报文
                # 会留着旧值，界面读出来就像"这一轮又发了 10 条"（假进度）。
                self.report.rollout = {}
                self.report.finished_at = int(time.time())
                return self.report
            self._probe = probe
            if probe:
                # 试探轮只做一件事：发一条看看。纳新/入群/采集/巡检全都跳过 ——
                # 那些阶段撞的都是同一批被封的号，多跑一次就多一条"屡教不改"。
                want = {"rollout"}
        prosp = Prospector(self._app.store, self._app.client)

        if "retire" in want:
            await self._stage("退役", self._retire)
        if "sync" in want:
            await self._stage("校正已加入", self._sync)
        if "discover" in want:
            await self._stage("纳新", lambda: self._discover(prosp))
        if "join" in want:
            await self._stage("入群", lambda: self._join(prosp))
        if "boards" in want:
            await self._stage("版块", lambda: self._boards(prosp))
        if "collect" in want:
            await self._stage("采集", self._collect)
        if "resolve" in want:
            await self._stage("解析口令", self._resolve)
        if "rollout" in want:
            await self._stage("投放", self._rollout)
        if "alive" in want:
            await self._stage("存活巡检", self._alive)

        self.report.finished_at = int(time.time())
        self._log(f"[完成] {self.report.as_dict()}")
        return self.report

    # --- 各阶段 ---

    async def _retire(self) -> None:
        dead = retire_dead_targets(self._app, min_posts=self._cfg.retire_min_posts,
                                   max_rate=self._cfg.retire_max_rate, log=self._log)
        self.report.retired = len(dead)

    async def _sync(self) -> None:
        n = await Prospector(self._app.store, self._app.client).sync_joined(log=self._log)
        self.report.joined_known = n

    async def _discover(self, prosp: Prospector) -> None:
        fresh = await prosp.discover(self._cfg.keywords, log=self._log)
        self.report.discovered = len(fresh)
        # ★ 记下来给 `_join` 用：**只加刚发现的**。
        #   实测踩过（2026-10-13）：原来是"从所有未加入频道里按人数排前 10 个"，
        #   于是加进来 9 个**小说群** —— 采了 212 条新帖却只解析出 9 条链接
        #   （还全是非网盘链）。它们是真人社区但**不产网盘资源**，白占额度。
        #   搜索命中说明名字/简介贴着"网盘资源"，比"人多"靠谱得多。
        self._fresh_ids = {c.guild_id for c in fresh}
        for c in fresh[:10]:
            self._log(f"   + {c.name or c.guild_id}  ({c.member_count} 人)")

    async def _join(self, prosp: Prospector) -> None:
        if self._dry:
            self._log("   (dry-run，跳过 join)")
            return
        # ⚠️ `DAILY_JOIN_LIMIT` 是**每天**的上限，不是每轮。
        #    原先只作用在单轮里 —— 一天跑 2 轮就是 20 个、4 轮就是 40 个，
        #    而**加入是这条链上最外部可见的动作**，静默翻几倍是要出事的方向。
        used = self._app.store.joined_today()
        budget = max(0, self._cfg.join_limit - used)
        if budget <= 0:
            self._log(f"   （今日已加入 {used}/{self._cfg.join_limit} 个，额度用尽）")
            return
        if budget > self.JOIN_PER_ROUND:
            # 摊到后面几轮，别在一轮里把额度打光（见 JOIN_PER_ROUND 的实测教训）
            self._log(f"   今日已加入 {used}/{self._cfg.join_limit}，"
                      f"本轮最多加 {self.JOIN_PER_ROUND} 个（额度 {budget} 摊到整天）")
            budget = self.JOIN_PER_ROUND
        else:
            self._log(f"   今日已加入 {used}/{self._cfg.join_limit}，本轮额度 {budget}")
        # ★ 候选 = **本轮新发现的** ∪ **库里躺着没加的网盘类频道**（2026-10-18 加）。
        #   只取前者的话：关键词搜索结果几乎不翻新 ⇒ 实测连着几天「0 个是新的」，
        #   入群额度天天 0/10 用不掉，而池子只出不进（退役/拉黑一直在减）。
        #   后者有品牌词过滤（见 `Prospector.pan_candidates`），不会重演 9 个小说群那次。
        hist = {c.guild_id for c in prosp.pan_candidates()}
        fresh = self._fresh_ids or set()
        cand = fresh | hist
        if not cand:
            self._log("   （没有待加入的频道 —— 新发现 0 个，库里也没有待加的网盘类频道）")
            return
        self._log(f"   候选 {len(cand)} 个：本轮新发现 {len(fresh)} · 库里待加 {len(hist)}")
        ok, bad = await prosp.join_new(limit=budget, log=self._log,
                                       only_guild_ids=cand)
        self.report.joined, self.report.join_failed = ok, bad

    async def _boards(self, prosp: Prospector) -> None:
        # 只拉"已加入但还没版块记录"的 —— 全量重拉是白烧配额
        todo = [c.guild_id for c in self._app.store.list_channels()
                if c.joined and not self._app.store.list_boards(c.guild_id)]
        self.report.boards = await prosp.refresh_boards(todo, log=self._log)

    async def _collect(self) -> None:
        app, cfg = self._app, self._cfg
        # ⚠️ **不能只挑"从没采过的"**（实测踩过：那一版条件恒为空，
        #    每轮都报"没有待采集的频道"，采血阶段等于不存在）。
        #    新帖是**持续**发出来的，"每天获取新鲜血液"恰恰要求**反复采同一批频道**。
        #    改成按"最久没采的优先"轮转 —— 从没采过的排最前。
        joined = [c for c in app.store.list_channels() if c.joined]
        joined.sort(key=lambda c: (c.last_collected_at is not None,
                                   c.last_collected_at or 0))
        todo = joined[:max(0, cfg.collect_limit)]
        if not todo:
            self._log("   （没有已加入的频道可采 —— 先让 ④入群 跑）")
            return
        self._log(f"   采集 {len(todo)} 个频道（每频道 {cfg.collect_pages} 页），"
                  f"最久没采的优先")
        new = 0
        for c in todo:
            try:
                run = await app.collector.collect_guild(
                    c.guild_id, pages=cfg.collect_pages, with_comments=True)
            except QQDriveError as exc:
                self._log(f"   ⚠️ {c.name or c.guild_id}: {str(exc)[:50]}")
                continue
            self.report.collected += 1
            fresh = int(getattr(run, "feeds_new", 0) or 0)
            new += fresh
            self._log(f"   ✅ {c.name or c.guild_id}: 新帖 {fresh}")
        self.report.feeds_new = new

    async def _resolve(self) -> None:
        stats = await self._app.resolver.resolve_pending(limit=self._cfg.resolve_limit)
        self.report.resolved = stats.as_dict()
        self._log(f"   {self.report.resolved}")
        if stats.env_error and stats.ok == 0:
            # 一条都没成、全是环境错误 ⇒ 签名服务多半没起。
            # 单列一条 error，免得日报上只看到一串 0 却不知道原因。
            self._log("   ⚠️ 全部是环境错误 —— 检查本机签名服务（127.0.0.1:29341）")

    #: 同一个版块连续「账号被封禁」多少次之后就先不投它了。
    #:
    #: 3 次 = 约半天（一天 8 轮，每轮最多试它一次）。封禁是 号×版块 的事
    #: （见 `publisher.is_banned_error`），一个版块连封三次说明**这个号池在它那儿
    #: 不受待见**，继续投只是每天烧掉 8 次调用 —— 换别的频道更划算。
    #: 台账里 `fail_count` 会在下一次发成功时清零（`mark_target_ok`），不是永久拉黑。
    MAX_TARGET_FAILS = 3

    #: 一轮最多真加几个频道 —— 每天总额度仍然由 `DAILY_JOIN_LIMIT` 管，
    #: 这一条只负责**摊开**：8 轮 × 3 也够用满 10，但不会在 15:00 那一轮
    #: 一口气加 10 个。2026-10-18 实测的教训：一次加 10 个，9 个当场报
    #: 「账号被封禁，无法加入频道」—— 那是"加人"这个动作被风控，与频道无关。
    JOIN_PER_ROUND = 3

    def pick_targets(self, limit: int,
                     exclude: set[tuple[str, str]] | None = None,
                     exclude_guilds: set[str] | None = None) -> list[Target]:
        """挑本轮要投的目标。

        两个来源，按可信度排：
            ① 台账里**发成功过**的版块（`publish_target.state='ok'`）
            ② 已加入、但还没试过的频道 —— 各取第一个未进黑名单的版块

        ② 是"每天发新的频道"的入口：试成了就进 ①（`Publisher` 会自动登记），
        试失败（无权限）就进黑名单，下一轮换下一个版块。

        Args:
            exclude: 本轮已经选过的目标 —— 用于**替补**（某个目标这轮发不出去，
                换一个顶上；见 `_rollout`）。不排除的话会把自己又选回来。
            exclude_guilds: 本轮已经证明发不出去的**频道** —— 连它的其它版块
                一起跳过。2026-10-18 18:00 实测：一个频道里 6 个版块全报
                「当前暂无权限」，替补挨个撞了一遍（白烧 6 次调用 + 3 分钟）。
                版块不可发多半是**整个频道**的权限设置，不是单个版块。
        """
        store = self._app.store
        cap = self._app.config.publish.daily_limit
        skip_keys = exclude or set()
        skip_guilds = exclude_guilds or set()
        #: (guild, channel) -> 连续失败次数。只用来跳过「反复被封」的版块。
        fails = {(r["guild_id"], r["channel_id"]): int(r.get("fail_count") or 0)
                 for r in store.list_targets()}
        out: list[Target] = []
        seen: set[tuple[str, str]] = set()
        #: 因「反复被封」被跳过的目标（去重：同一个 key 在两轮筛选里都可能被看到）
        dropped: set[tuple[str, str]] = set()

        def _spent(gid: str, cid: str) -> bool:
            """今天这个目标已经发满了 —— 选它进来只会被护栏挡回，白占一个名额。

            ⚠️ 这条在"一天跑几轮"下才变得重要：轮次越多，
            越容易反复选中同几个已经到顶的目标，而真正没发过的新目标排不上。
            """
            return store.published_today(gid, cid) >= cap

        def _bad(gid: str, cid: str) -> bool:
            """不能用：本轮已选过 / 整频道已废 / 已拉黑 / 今天发满 / 反复被封。"""
            key = (gid, cid)
            if (gid in skip_guilds or key in seen or key in skip_keys
                    or store.is_blocked(*key) or _spent(*key)):
                return True
            if fails.get(key, 0) >= self.MAX_TARGET_FAILS:
                dropped.add(key)
                return True
            return False

        for t in store.list_targets(state="ok"):
            # ⚠️ `ok_count=0` 的行是"只失败过"的记账行（`mark_target_fail` 会建行），
            #    不是"发成功过"的目标 —— 混进优先队列会让只失败过的版块插队。
            if not t.get("ok_count"):
                continue
            key = (t["guild_id"], t["channel_id"])
            if _bad(*key):
                continue
            seen.add(key)
            out.append(Target(name=t["name"] or t["guild_id"],
                              guild_id=t["guild_id"], channel_id=t["channel_id"]))
            if len(out) >= limit:
                return out

        tried = {t.guild_id for t in out}
        # ⚠️ 只从「可投放」的已加入频道里挑（排掉 `join_source='sync'`）——
        #    见 `Store.pool_channel_ids`：那批是"某个号的个人订阅"，
        #    往里发只会换回 `当前暂无权限`。
        pool = store.pool_channel_ids()
        for ch in store.list_channels():
            if not ch.joined or ch.guild_id in tried or ch.guild_id not in pool:
                continue
            for b in store.list_boards(ch.guild_id):
                key = (b.guild_id, b.channel_id)
                if _bad(*key):
                    continue
                seen.add(key)
                out.append(Target(name=ch.name or ch.guild_id,
                                  guild_id=b.guild_id, channel_id=b.channel_id))
                break
            if len(out) >= limit:
                break
        if dropped and not skip_keys:
            self._log(f"   （跳过 {len(dropped)} 个反复被封禁的版块 —— "
                      f"连续 {self.MAX_TARGET_FAILS} 次「账号被封禁」就先不投它）")
        return out

    async def _rollout(self) -> None:
        # 停机中的试探轮：只投 1 个目标、不替补 —— 目的只是问一句"现在能不能发"，
        # 不是要把这一轮铺满。发出去一条 `note_success()` 就自动解除停机。
        limit = 1 if self._probe else self._target_limit
        # ★ 足迹预算（2026-10-25）：每号每天最多发几条，超了就今天收手。
        #   三个号是按"条数"废掉的（主号 18 条/天 → 第 4 天冻结，二号 26 条/天
        #   → 第 5 天冻结），而"高频异常发帖"是平台调整账号权限的明文依据。
        room = self._footprint_room()
        if room is not None:
            left, cap, used = room
            if left <= 0:
                self._log(f"   [足迹] 今天已发 {used}/{cap} 条 —— 额度用完，"
                          f"今天不再发（高频异常发帖是冻结的明文依据）")
                return
            if left < limit:
                self._log(f"   [足迹] 今天已发 {used}/{cap} 条 ⇒ 本轮只投 {left} 个目标")
                limit = left
        targets = self.pick_targets(limit)
        if not targets:
            self._log("   （没有可投目标 —— 先让 ④入群 / ⑤版块 跑起来）")
            return
        self._log(f"   目标 {len(targets)} 个：" +
                  ", ".join(f"{t.name[:12]}" for t in targets[:8]))
        # ★ 轮内替补（2026-10-18 加）：某个目标这轮发不出去（被封禁/未入群/拉黑），
        #   就从池子里再拎一个顶上，别让这一轮白白少发几条。
        #   实测背景：12:00 那轮 10 个目标里 5 个「账号被封禁」⇒ 只发出 5 条，
        #   而池子里还有 80 多个没试过的频道在排队。
        used = {(t.guild_id, t.channel_id) for t in targets}
        #: 本轮已经证明发不出去的**频道** —— 连它的其它版块一起跳过。
        #: 2026-10-18 18:00 实测：一个频道里 6 个版块全报「当前暂无权限」，
        #: 替补挨个撞了一遍（白烧 6 次调用 + 3 分钟），日志里还是同一个频道名。
        dead_guilds: set[str] = set()

        def _spare(died: Any = None) -> Target | None:
            gid = getattr(died, "guild_id", "") if died is not None else ""
            if gid:
                dead_guilds.add(gid)
            more = self.pick_targets(1, exclude=used, exclude_guilds=dead_guilds)
            if not more:
                return None
            used.add((more[0].guild_id, more[0].channel_id))
            return more[0]
        # 群引流：文案 / 链接 / 二维码三种来源合成一行，**每轮只算一次**
        # （二维码要读图解码，不必每条帖子都解一遍）
        invite = self._invite_line()
        if invite.warning:
            self._log(f"   ⚠️ 群引流：{invite.warning}")
        if invite.text:
            self._log(f"   群引流：{invite.text[:60]}（来源 {invite.source}）")
        stats = await rollout(self._app, targets, per=self._per,
                              style=self._style, pan=self._pan,
                              dry_run=self._dry, log=self._log,
                              intro=self._app.config.publish.intro,
                              group_invite=invite.text,
                              own_dir=self._cfg.own_dir,
                              own_exclude=self._cfg.own_exclude,
                              max_rate_hits=self._app.config.publish.max_rate_hits,
                              rate_backoff=self._app.config.publish.rate_backoff,
                              rate_backoff_max=self._app.config.publish.rate_backoff_max,
                              source=self._build_source(),
                              spare=None if self._probe else _spare,
                              max_sub=limit)
        self.report.rollout = stats.as_dict()
        # ★ 记一轮结果，必要时自动停机（见 services/autopause.py 的说明）。
        d = self._daily_dir()
        if stats.ok > 0:
            msg = autopause.note_success(d)
            if msg:
                self._log(msg)
        else:
            msg = autopause.record_round(d, ok=stats.ok, banned=stats.banned,
                                         frozen=stats.frozen,
                                         targets=len(targets),
                                         labels=self._account_labels())
            if msg:
                self._log(msg)

    def _daily_dir(self) -> Path:
        """`data/daily` —— run.log、日报、停机标记都放这里。"""
        return Path(self._cfg.report_dir)

    def _account_labels(self) -> list[str]:
        """发帖号池里现在配置着的号（按 label）。

        ⚠️ 号池挂在 `app.client.account_pool` 上（`app.account_pool` 是 None，
        本项目踩过这个坑）。单号模式下没有池子 ⇒ 返回空表，`decision()` 就当
        "没有新号"，不影响停机判定。
        """
        pool = getattr(getattr(self._app, "client", None), "account_pool", None)
        return [a.label for a in (getattr(pool, "accounts", None) or [])]

    def _footprint_room(self) -> tuple[int, int, int] | None:
        """今天还剩几条额度：`(剩余, 上限, 已发)`。`None` = 没开足迹预算。

        上限 = `DAILY_FOOTPRINT_PER_ACCOUNT × 号数`。为什么按号数乘：平台的处罚
        落点是"账号"，号越多越该多投，号越少越该收着发 —— 这个乘法人自己算
        会算错，也让"加号"这件事自动换来更多产出。
        """
        per = getattr(self._cfg, "footprint_per_account", 0) or 0
        if per <= 0:
            return None
        from qqdrive.store.repository import midnight

        n = max(1, len(self._account_labels()))
        cap = per * n
        used = self._app.store.published_since(midnight())
        return max(0, cap - used), cap, used

    def _invite_line(self) -> Any:
        """合成「加群」那一行（文案 / 链接 / 二维码解出来的链接，取优先级最高的）。"""
        from qqdrive.services.group_invite import resolve

        pub = self._app.config.publish
        return resolve(caption=pub.group_invite, url=pub.group_url, qr_path=pub.group_qr)

    def _build_source(self) -> Any:
        """装配多账号聚合源；**用不上时返回 None**（退回单源，行为与以前一致）。

        只在两种情况下启用：
        · `DAILY_PAN` 写了多个源；
        · 或账号池里**真的配了多个号**（配一个号时没必要绕一层）。
        """
        pans = list(self._cfg.pans)
        if not pans:
            return None
        try:
            from qqdrive.services.accounts import AccountRegistry, AccountRotator
            from qqdrive.services.multi import MultiSource, build_combos

            if self._registry is None:
                self._registry = AccountRegistry.load()
                self._rotator = AccountRotator.load(self._registry)
        except Exception as exc:  # noqa: BLE001
            # 账号池加载失败不该让今天一条都发不出 —— 退回单源并留痕
            self._log(f"   ⚠️ 账号池加载失败，退回单源：{type(exc).__name__}: {exc}")
            return None

        total = self._registry.count()
        if len(pans) == 1 and total <= 1:
            return None
        combos = build_combos(pans, self._registry, cfg=self._app.config)
        if not combos:
            return None
        self._log(f"   多账号循环：{len(combos)} 个组合（{', '.join(c.name for c in combos[:6])}"
                  + ("…" if len(combos) > 6 else "") + "）")
        return MultiSource(cfg=self._app.config,
                           store_path=self._app.store.path,
                           combos=combos, rotator=self._rotator,
                           allow_adult=False, own_dir=self._cfg.own_dir,
                           own_exclude=self._cfg.own_exclude)

    async def _alive(self) -> None:
        stat = await check_alive(self._app, limit=self._cfg.alive_limit, log=self._log)
        self.report.alive = stat
        for x in self._app.store.survival_report():
            self._log("   %s / %s : %d/%d (%.0f%%)" % (
                x["guild_id"], x["channel_id"], x["alive"], x["total"],
                x["rate"] * 100))


def write_report(report: DailyReport, directory: str = "data/daily") -> Path:
    """把日报落盘。返回写出的路径。"""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.localtime(report.started_at))
    path = d / f"{day}.md"
    path.write_text(report.render_markdown(), encoding="utf-8")
    return path
