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


class Prospector:
    """纳新器。"""

    def __init__(self, store: Any, client: Any) -> None:
        self._store = store
        self._client = client

    async def sync_joined(self, *, log: LogFn | None = None) -> int:
        """拉一遍"我加入的频道"并登记。

        这是**唯一可信的**"我到底在哪些频道里"的来源 ——
        搜索结果里的频道不代表我们加入了，本地 `joined` 标记也不会自己更新。
        """
        log = log or (lambda _m: None)
        try:
            data = await self._client.call("get-my-join-guild-info", {})
        except QQDriveError as exc:
            log(f"   ⚠️ 拉取已加入频道失败: {exc}")
            return 0
        chans = normalize_my_guilds(data)
        for c in chans:
            self._store.upsert_channel(c)
        # ★ 以云端列表**双向**校正：只 upsert 是不够的 —— 搜索那条路会把
        #   "看到过"的频道以 joined=False 写进去，反而把我们已加入的抹掉。
        #   这里用云端列表作准，把不在列表里的降回 0。
        gone = self._store.reconcile_joined({c.guild_id for c in chans})
        log(f"   云端报告已加入 {len(chans)} 个频道"
            + (f"；{gone} 个已不在列表里，标记为未加入" if gone else ""))
        return len(chans)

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

    async def join_new(self, *, limit: int = 10, log: LogFn | None = None) -> tuple[int, int]:
        """对"登记了但没加入"的频道执行 join。返回 (成功, 失败)。

        ⚠️ `limit` 是**必须**的护栏：一天涌进几十个频道比一天一个更可疑，
        而且 join 失败往往是"需要审批/答题"，硬撞只是浪费配额。
        """
        log = log or (lambda _m: None)
        todo = [c for c in self._store.list_channels() if not c.joined][:max(0, limit)]
        if not todo:
            log("   （没有待加入的频道）")
            return 0, 0
        log(f"   待加入 {len(todo)} 个（上限 {limit}）")
        ok = bad = 0
        for c in todo:
            try:
                await self._client.call("join-guild", {"guild_id": c.guild_id})
                ok += 1
                c.joined = True
                self._store.upsert_channel(c)
                log(f"   ✅ 加入 {c.name or c.guild_id}")
            except QQDriveError as exc:
                bad += 1
                log(f"   ❌ 加入失败 {c.name or c.guild_id}: {str(exc)[:60]}")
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
