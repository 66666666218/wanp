"""纳新：把「新频道」和「新投放位」找出来。

三个阶段，**都是写操作**（会改变我们在别人频道里的状态）：

    sync_joined()        拉一遍"我加入的频道"，校正本地 joined 标记（只读）
    discover(keywords)   按关键词搜频道并登记（只读）
    join_new(limit)      对登记了但没加入的频道执行 join（**写**）
    refresh_boards(...)  拉版块列表落库（只读）

⚠️ **join 是留痕的**：加入会出现在别人频道的成员列表里，频道主看得见。
需求方口径（2026-10-12）是「自动 join」，所以 daily 会自己做；
但 `join_limit` 必须**有限**，一天涌进几十个频道比一天一个更可疑。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from qqdrive.core.errors import QQDriveError
from qqdrive.models.entities import Channel
from qqdrive.services.normalize import normalize_boards, normalize_my_guilds
from qqdrive.store.repository import JOIN_SOURCE_SYNC

LogFn = Callable[[str], None]


@dataclass(slots=True)
class ProspectStats:
    """一轮纳新的结果。"""

    joined_known: int = 0        # 云端报告"我加入的"频道数
    discovered: int = 0          # 新登记（本地首次见到）
    joined: int = 0              # 本次真正加入了几个
    join_failed: int = 0
    boards_found: int = 0        # 落库的版块数
    errors: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []

    def as_dict(self) -> dict[str, Any]:
        return {"joined_known": self.joined_known, "discovered": self.discovered,
                "joined": self.joined, "join_failed": self.join_failed,
                "boards_found": self.boards_found, "errors": self.errors[:5]}


#: 加入失败的**永久**原因 —— 再试一万次也一样，别把每天的额度烧在上面。
#: 实测：「夸克网盘影视4k专区」是"频道成员人数已达上限"。
#: ⚠️ 不含"需要审批"这类 —— 那可能过几天管理员就批了。
_PERMANENT_JOIN_ERRORS = (
    "已达上限", "人数已满", "成员上限", "已被封禁", "频道不存在",
    # 入群答题答错 —— 我们**没有**答案，重试一万次还是错的。
    # 实测（2026-10-13）：「中考高考学习励志交流馆」报"所提交的答案错误"。
    "答案错误", "回答问题",
)


def is_permanent_join_error(msg: str) -> bool:
    """这个加入失败的原因是不是永久的。"""
    return any(h in (msg or "") for h in _PERMANENT_JOIN_ERRORS)


#: 名字/简介里带这些词 ⇒ 大概率**产网盘资源**的频道（我们要的就是这种）。
#:
#: 为什么不用"人数多"排：2026-10-13 实测踩过 —— 按人数取前 10 个，加进来 **9 个小说群**，
#: 采了 212 条新帖只解析出 9 条链接（还全是非网盘链），白占入群额度。
#: 只认**网盘品牌词**，不认"资源/分享/资料"这类泛词 —— 泛词命中一大堆"中考学习资料分享"，
#: 看着像资源群，其实一条网盘链接都不产。
PAN_HINTS = ("夸克", "百度网盘", "百度云", "迅雷", "阿里云盘", "阿里网盘",
             "UC网盘", "115", "天翼", "网盘")


#: 加群被平台挡下、且**根因在账号**的措辞 —— 换号可能就能加，绝不是"这个频道加不了"。
#:
#: 2026-10-18 15:00 实测：一次性加 10 个，除 1 个满员外，**9 个全报
#: `账号被封禁，无法加入频道`**；而同一批号发帖是好的 ⇒ 是"加人"这个动作被限，
#: 跟具体频道无关。所以：换号重试；全被限就本轮停手，别把额度烧在同一堵墙上。
#:
#: 2026-10-20 补：还实测到 **`账号被冻结，无法加入频道`** —— 同一件事的另一种措辞
#: （发帖那边也是 `账号被冻结，无法发帖`）。原来只认"封禁"，于是这天
#: **一整天入群 0 个**：每个候选都拿冻结的那个号去撞，撞完就记成"加入失败"。
_ACCOUNT_BANNED_HINTS = ("账号被封禁", "账号被冻结")


def is_account_ban_error(msg: str) -> bool:
    """这条加群失败是不是"这个号现在不能加人"（而不是"这个频道加不进"）。"""
    return any(h in (msg or "") for h in _ACCOUNT_BANNED_HINTS)


class Prospector:
    """纳新器。"""

    def __init__(self, store: Any, client: Any) -> None:
        self._store = store
        self._client = client

    async def sync_joined(self, *, log: LogFn | None = None) -> int:
        """拉一遍"我加入的频道"并登记。

        这是**唯一可信的**"我到底在哪些频道里"的来源 ——
        搜索结果里的频道不代表我们加入了，本地 `joined` 标记也不会自己更新。

        ⚠️ **必须把所有号都问一遍，取并集**（2026-10-17 改）。
        云端这个接口是**按当前 token 的号**返回的，多号时每个号的列表都不一样；
        改之前这里走共享 client（= 当前游标那个号），`reconcile_joined()` 又做双向校正
        ⇒ 拿**某一个号**的列表当全量真相。实测「已加入」被来回改写成
        `65 → 66 → 85 → 86`：游标落在二号就是 86，落在主号就把二号独有的 20 个
        判成"已退出"，下一轮再被并回来。护栏 `allowed` 跟着一起晃。

        ⚠️ **全部号都答上了才允许"减"**：只要有一个号拉取失败，并集就不完整，
        这时候按并集做减法是**拿残缺数据清池子**。半个答案只加不减。
        """
        log = log or (lambda _m: None)
        views = self._account_views()
        found: dict[str, Channel] = {}
        ok_views = 0
        multi = len(views) > 1
        for label, token in views:
            try:
                data = await self._joined_of(token)
            except QQDriveError as exc:
                log(f"   ⚠️ 拉取已加入频道失败"
                    f"{f'（{label}）' if label else ''}: {exc}")
                continue
            chans = normalize_my_guilds(data)
            ok_views += 1
            for c in chans:
                found.setdefault(c.guild_id, c)
            if multi and label:
                log(f"   {label}: 云端报告已加入 {len(chans)} 个频道")

        if not ok_views:
            # 一个号都没答上 ⇒ 并集是空集。照做会把整个池子清空（fail-open 到最坏）。
            log("   ⚠️ 所有号都拉不到「已加入」列表，本轮跳过校正（不清池子）")
            return 0

        for c in found.values():
            # ⚠️ 来源必须在这里落（`JOIN_SOURCE_SYNC`）：云端列表是**先 upsert 再
            #    reconcile** 的，"从来没加入 → 现在算已加入"这个 0→1 瞬间发生在
            #    upsert 里，reconcile 已经看不到它了。
            self._store.upsert_channel(c, join_source=JOIN_SOURCE_SYNC)
        # ★ 以云端列表**双向**校正：只 upsert 是不够的 —— 搜索那条路会把
        #   "看到过"的频道以 joined=False 写进去，反而把我们已加入的抹掉。
        #   这里用云端并集作准，把不在**任何**号的列表里的降回 0。
        complete = ok_views == len(views)
        gone = self._store.reconcile_joined(set(found), demote=complete)
        scope = f"（{ok_views}/{len(views)} 个号的并集）" if multi else ""
        log(f"   云端报告已加入 {len(found)} 个频道{scope}"
            + (f"；{gone} 个已不在列表里，标记为未加入" if gone else "")
            + ("" if complete else "；有号没答上，本轮只加不减"))
        return len(found)

    # ---------- 多号支持 ----------

    def _account_views(self) -> list[tuple[str, str | None]]:
        """要问哪几个号 —— `[(标签, 指定 token)]`。

        单号/没配账号池时返回 `[("", None)]`（走 client 自己的当前 token），
        行为与多号改造前**逐字一致**。

        ⚠️ **冷却中的号也要列进来**，别顺手过滤掉 —— 过滤会让
        `ok_views == len(views)` 在并集不完整时凭"少问了一个号"而成立，
        于是又回到"拿残缺并集做减法"（真正想避免的就是那个）。
        让它照常失败，`complete` 自然为 False，降级成"只加不减"。
        """
        pool = getattr(self._client, "account_pool", None)
        accounts = list(getattr(pool, "accounts", None) or [])
        if not accounts:
            return [("", None)]
        out: list[tuple[str, str | None]] = []
        for acc in accounts:
            try:
                token = acc.secret()
            except Exception:  # noqa: BLE001 —— 取不到就不问它（幽灵号）
                token = ""
            if token:
                out.append((str(getattr(acc, "label", "") or ""), token))
        # ⚠️ 全都取不到 token 时不能返回空 —— 那会让"一个号都没答上"成为常态，
        #    连正常校正都停了。退回单号路径，让 client 自己报错。
        return out or [("", None)]

    async def _joined_of(self, token: str | None) -> dict[str, Any]:
        """问一次「我加入的频道」。指定了 token 就**用那个号**问。"""
        call_as = getattr(self._client, "call_as", None)
        if token and call_as is not None:
            return await call_as(token, "get-my-join-guild-info", {})
        return await self._client.call("get-my-join-guild-info", {})

    async def discover(self, keywords: tuple[str, ...], *,
                       log: LogFn | None = None) -> list[Channel]:
        """按关键词搜频道并登记。返回**新见到**的频道。"""
        log = log or (lambda _m: None)
        known = {c.guild_id for c in self._store.list_channels()}
        fresh: list[Channel] = []
        for kw in keywords:
            try:
                data = await self._client.call("search-guild-content",
                                               {"keyword": kw, "scope": "channel"})
            except QQDriveError as exc:
                log(f"   ⚠️ 搜索「{kw}」失败: {exc}")
                continue
            hits = self._parse_hits(data)
            new = 0
            for ch in hits:
                self._store.upsert_channel(ch)
                if ch.guild_id not in known:
                    known.add(ch.guild_id)
                    fresh.append(ch)
                    new += 1
            log(f"   搜索「{kw}」: {len(hits)} 个命中，其中 {new} 个是新的")
        return fresh

    def pan_candidates(self) -> list[Channel]:
        """**库里早就有、但一直没去加**的网盘类频道（名字/简介带品牌词）。

        ⭐ 这是 2026-10-18 补的：`discover()` 按关键词搜，而同一个关键词搜出来的
        永远是同一批（搜索结果基本不翻新）⇒ 实测**一连几天「0 个是新的」**，
        于是 `_join` 的候选集恒为空、每天 10 个入群额度**一个都没用掉**
        （装机 15 天，池子只出不进）。而库里躺着 200 多个没加入的频道 ——
        其中 38 个名字/简介带网盘品牌词，正是该加的。

        ⚠️ 仍然只取**品牌词**命中的（见 `PAN_HINTS`），不是"所有未加入的" ——
        10-13 那 9 个小说群的教训不能重演。
        ⚠️ 永久加不进去的（满员/封禁/答题）不返回来，别烧额度。
        """
        out: list[Channel] = []
        for c in self._store.list_channels():
            if c.joined:
                continue
            if is_permanent_join_error(c.join_error):
                continue
            text = f"{c.name or ''} {c.profile or ''}"
            if any(h in text for h in PAN_HINTS):
                out.append(c)
        return out

    async def join_new(self, *, limit: int = 10, log: LogFn | None = None,
                       only_guild_ids: set[str] | None = None) -> tuple[int, int]:
        """对"登记了但没加入"的频道执行 join。返回 (成功, 失败)。

        Args:
            only_guild_ids: 只在这些频道里挑（`None` = 不限）。
                ⚠️ `daily` 传的是**本轮搜索发现**的频道。实测踩过（2026-10-13）：
                原来是"从所有未加入频道里按人数排前 10 个"，于是加进来 **9 个小说群** ——
                采了 212 条新帖却只解析出 9 条链接（还全是非网盘链）。
                它们是真人社区，但**不产网盘资源**，白占额度。
                搜索命中说明名字/简介贴着"网盘资源"，比"人多"靠谱得多。

        ⚠️ `limit` 是**必须**的护栏：一天涌进几十个频道比一天一个更可疑。

        ⚠️ 两条筛选纪律（都是实测踩出来的）：
            · **永久的失败不再试** —— 「频道成员人数已达上限」这种再试一万次也一样，
              不清掉就会每天都把额度烧在同一批满员频道上，真正能加的永远轮不到；
            · **没试过的排前面** —— 否则同一批失败者会一直占满前 `limit` 个位置。
        """
        log = log or (lambda _m: None)
        skipped = 0
        todo: list[Channel] = []
        for c in self._store.list_channels():
            if c.joined:
                continue
            if only_guild_ids is not None and c.guild_id not in only_guild_ids:
                continue
            if is_permanent_join_error(c.join_error):
                skipped += 1
                continue
            todo.append(c)
        # 没试过的（join_error 为空）排前面
        todo.sort(key=lambda c: bool(c.join_error))
        todo = todo[:max(0, limit)]
        if skipped:
            log(f"   （跳过 {skipped} 个永久加不进去的：满员/封禁/不存在）")
        if not todo:
            log("   （没有待加入的频道）")
            return 0, 0

        log(f"   待加入 {len(todo)} 个（上限 {limit}）")
        ok = bad = 0
        #: 还能拿来加群的号 —— 撞「账号被封禁」就把它划掉、换下一个。
        #: 单号/没配号池时是 `[("", None)]`，走 client 自己的 token，行为与以前一致。
        joiners = list(self._account_views())

        def _join(gid: str, token: str | None):
            if token:
                return self._client.call_as(token, "join-guild", {"guild_id": gid})
            return self._client.call("join-guild", {"guild_id": gid})

        for c in todo:
            while True:
                label, token = joiners[0]
                who = label or "当前号"
                try:
                    await _join(c.guild_id, token)
                except QQDriveError as exc:
                    msg = str(exc)
                    if is_account_ban_error(msg):
                        # ★ 加群撞「账号被封禁」不是"这个频道加不了"，是**这个号现在
                        #   不能加人**（2026-10-18 15:00 实测：10 个里 9 个全报这句，
                        #   而同一批号发帖是好的）。所以：先换号，绝不记在频道账上
                        #   （记了就等于把 9 个好频道标成"试过、加不进"，明天排到最后）。
                        if len(joiners) > 1:
                            joiners.pop(0)
                            log(f"   🔁 加群被限（{who}）：{msg[:42]} ⇒ 换下一个号继续")
                            continue
                        log(f"   ⛔ {who} 加群被限（{msg[:42]}）—— "
                            f"本轮停止加群，剩下的额度留到下一轮（别硬撞）")
                        return ok, bad
                    bad += 1
                    self._store.record_join_error(c.guild_id, msg)
                    mark = "（永久，以后不再试）" if is_permanent_join_error(msg) else ""
                    log(f"   ❌ 加入失败 {c.name or c.guild_id}: {msg[:60]}{mark}")
                    break
                else:
                    ok += 1
                    # ⚠️ 走 mark_joined 而不是 upsert_channel —— 它会顺带写 `joined_at`，
                    #    而那是「每天最多加几个」的唯一依据（见 Store.joined_today）。
                    self._store.mark_joined(c.guild_id)
                    log(f"   ✅ 加入 {c.name or c.guild_id}"
                        + (f"（{who}）" if label else ""))
                    break
        return ok, bad

    async def refresh_boards(self, guild_ids: list[str], *,
                             log: LogFn | None = None) -> int:
        """拉取并保存版块列表。返回落库的版块总数。"""
        log = log or (lambda _m: None)
        total = 0
        for gid in guild_ids:
            try:
                data = await self._client.call("get-guild-channel-list",
                                               {"guild_id": gid})
            except QQDriveError as exc:
                log(f"   ⚠️ 拉版块失败 {gid}: {str(exc)[:50]}")
                continue
            boards = normalize_boards(data, gid)
            total += self._store.upsert_boards(boards)
        log(f"   版块落库 {total} 条（{len(guild_ids)} 个频道）")
        return total

    @staticmethod
    def _parse_hits(data: dict[str, Any]) -> list[Channel]:
        from qqdrive.services.normalize import normalize_channel_search

        return normalize_channel_search(data)
