"""「已加入」的**来源标记** + 多号**并集**校正（2026-10-17）。

两个当天实测出来的病：

① `sync_joined()` 走共享 client + `reconcile_joined()` 双向校正
   ⇒ 拿**某一个号**的云端列表当全量真相。「已加入」被来回改写成
   `65 → 66 → 85 → 86`（游标落在二号就是 86，落在主号就把二号独有的 20 个
   判成"已退出"，下一轮再被并回来），护栏 `allowed` 跟着一起晃。
   附带伤害：并回来那一下会把 `joined_at` 重盖成当前时刻，
   直接把 `今日已加入 X/10` 的入群额度吃光。

② 并集里混着各账号**自己的个人订阅**（相亲交友群、C 语言技术群…）。
   它们从没走过我方 `join-guild`，却被并进投放池 ⇒
   拿一个名额换一次 `当前暂无权限`（今天那 2 条黑名单就是这么来的）。
"""

from __future__ import annotations

import asyncio
import base64

import pytest

from qqdrive.core.errors import TransportError
from qqdrive.models.entities import Board, Channel
from qqdrive.services.daily import DailyRunner
from qqdrive.services.prospector import Prospector
from qqdrive.store.repository import (
    JOIN_SOURCE_SELF, JOIN_SOURCE_SYNC, Store,
)


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(str(tmp_path / "t.db"))
    yield s
    s.close()


def _ch(gid: str, name: str = "") -> dict:
    """`get-my-join-guild-info` 里的一条（字段全是 base64）。"""
    return {
        "uint64GuildId": gid,
        "msgGuildInfo": {
            "bytesGuildName": base64.b64encode((name or gid).encode()).decode(),
            "uint32MemberNum": 100,
        },
    }


def _joined(*gids: str) -> dict:
    return {"msgRspSortGuilds": [_ch(g) for g in gids]}


# ---------- 假客户端 ----------

class _Acc:
    def __init__(self, label: str, token: str) -> None:
        self.label = label
        self._token = token

    def secret(self) -> str:
        return self._token


class _Pool:
    def __init__(self, *accs: _Acc) -> None:
        self.accounts = list(accs)


class _MultiClient:
    """按 **token** 区分应答 —— 模拟"每个号看到的频道列表不一样"。"""

    def __init__(self, per_token: dict, pool: _Pool | None = None) -> None:
        self.per_token = per_token
        self.account_pool = pool
        self.seen: list[str] = []

    async def call(self, action: str, args: dict):
        return await self.call_as("", action, args)

    async def call_as(self, token: str, action: str, args: dict):
        self.seen.append(token)
        r = self.per_token.get(token, {})
        if isinstance(r, Exception):
            raise r
        return r


class _SingleClient:
    """单号（没有 account_pool）—— 走 `call`，与改造前逐字一致。"""

    def __init__(self, reply: dict) -> None:
        self.reply = reply

    async def call(self, action: str, args: dict):
        return self.reply


class _App:
    def __init__(self, store: Store) -> None:
        from qqdrive.core.config import AppConfig

        self.store = store
        self.config = AppConfig()
        self.client = None
        self.resolver = None
        self.collector = None


def _run(coro):
    return asyncio.run(coro)


# ---------- 额度保护：并回来不能算"今天加入的" ----------

def test_reconcile_does_not_restamp_after_demote_and_readd(store: Store) -> None:
    """降级 → 下一轮被别的号并回来，**不许**重盖 `joined_at`。

    这就是「已加入」在 66↔86 之间荡时会踩的坑：每荡一次就把 20 个频道
    记成"今天加入"，`今日已加入 X/10` 立刻见底，纳新阶段整个跳过。
    """
    import time

    old = int(time.time()) - 5 * 86400
    store.upsert_channel(Channel(guild_id="G1", joined=True))
    store.mark_joined("G1", ts=old)

    store.reconcile_joined({"G2"})              # G1 被别的号"看不见" ⇒ 降级
    assert store.get_channel("G1").joined is False

    store.reconcile_joined({"G1", "G2"})        # 再被并回来

    assert store.get_channel("G1").joined is True
    assert store.joined_today() == 0, "老成员被并回来不算今天加入的"


def test_reconcile_refuses_empty_list(store: Store) -> None:
    """所有号都拉取失败时并集是空的 —— 照做会把整个池子清空。"""
    store.upsert_channel(Channel(guild_id="G1", joined=True))

    gone = store.reconcile_joined(set())

    assert gone == 0
    assert store.get_channel("G1").joined is True


def test_reconcile_demote_false_only_adds(store: Store) -> None:
    """只拿到半个答案（有号没答上）时：只加不减。"""
    store.upsert_channel(Channel(guild_id="LEFT", joined=True))
    store.upsert_channel(Channel(guild_id="STAY", joined=False))

    gone = store.reconcile_joined({"STAY"}, demote=False)

    assert gone == 0
    assert store.get_channel("LEFT").joined is True, "半个答案不许清池子"
    assert store.get_channel("STAY").joined is True


# ---------- 来源标记 ----------

def test_sync_discovered_channel_is_out_of_publish_pool(store: Store) -> None:
    """仅"在某个号的列表里看到"的频道：登记，但**不进投放池**。"""
    store.upsert_channel(Channel(guild_id="JUNK", joined=True),
                         join_source=JOIN_SOURCE_SYNC)

    assert store.get_channel("JUNK").joined is True, "事实层面它确实在群里"
    assert "JUNK" in store.joined_guild_ids()
    assert store.pool_channel_ids() == set(), "但没走过我方加入动作，不投放"


def test_legacy_empty_source_stays_in_pool(store: Store) -> None:
    """本列上线前的历史数据（空串）**视同可信** —— 不许静默缩小池子。"""
    store.upsert_channel(Channel(guild_id="OLD", joined=True))

    assert store.pool_channel_ids() == {"OLD"}


def test_self_joined_channel_is_in_pool(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="MINE", joined=False))
    store.mark_joined("MINE")

    assert store.pool_channel_ids() == {"MINE"}


def test_upsert_does_not_downgrade_self_to_sync(store: Store) -> None:
    """已经在池里的频道，被下一次同步"重新发现"时标签不能掉。

    掉了的后果：它下一轮就从投放池里消失 —— 而且没有任何日志提示。
    """
    store.upsert_channel(Channel(guild_id="MINE", joined=False))
    store.mark_joined("MINE")                                  # → self

    store.upsert_channel(Channel(guild_id="MINE", joined=True),
                         join_source=JOIN_SOURCE_SYNC)         # 云端又见到它

    row = store._conn.execute(
        "SELECT join_source FROM channel WHERE guild_id='MINE'").fetchone()
    assert row[0] == JOIN_SOURCE_SELF
    assert store.pool_channel_ids() == {"MINE"}


def test_mark_joined_upgrades_sync_to_self(store: Store) -> None:
    """先被同步发现（sync），之后我方**真的加入了** ⇒ 升级成 self。"""
    store.upsert_channel(Channel(guild_id="G1", joined=True),
                         join_source=JOIN_SOURCE_SYNC)
    assert store.pool_channel_ids() == set()

    store.mark_joined("G1")

    assert store.pool_channel_ids() == {"G1"}


def test_set_join_source_demotes_out_of_pool(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="JUNK", joined=True))

    assert store.set_join_source("JUNK", JOIN_SOURCE_SYNC) is True

    assert store.get_channel("JUNK").joined is True, "只改标签，不动 joined"
    assert store.pool_channel_ids() == set()
    assert store.set_join_source("NOPE", JOIN_SOURCE_SYNC) is False


# ---------- 多号并集 ----------

def test_sync_joined_takes_union_of_all_accounts(store: Store) -> None:
    """三个号各自的列表不一样 —— 必须取**并集**，否则互相覆盖。"""
    store.upsert_channel(Channel(guild_id="ONLY_MAIN", joined=True))
    pool = _Pool(_Acc("主号", "t1"), _Acc("二号", "t2"))
    client = _MultiClient({"t1": _joined("ONLY_MAIN"), "t2": _joined("ONLY_TWO")},
                          pool)

    n = _run(Prospector(store, client).sync_joined())

    assert n == 2
    assert store.get_channel("ONLY_MAIN").joined is True, "主号的不能被二号视角抹掉"
    assert store.get_channel("ONLY_TWO").joined is True
    assert client.seen == ["t1", "t2"], "每个号都要问一遍"


def test_sync_joined_only_adds_when_one_account_fails(store: Store) -> None:
    """有号没答上 ⇒ 并集不完整 ⇒ 只加不减。"""
    store.upsert_channel(Channel(guild_id="ONLY_MAIN", joined=True))
    pool = _Pool(_Acc("主号", "t1"), _Acc("三号", "t3"))
    client = _MultiClient({"t1": _joined("ONLY_MAIN"),
                           "t3": TransportError("boom")}, pool)

    _run(Prospector(store, client).sync_joined())

    assert store.get_channel("ONLY_MAIN").joined is True


def test_sync_joined_never_wipes_when_all_accounts_fail(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="G1", joined=True))
    pool = _Pool(_Acc("主号", "t1"), _Acc("二号", "t2"))
    client = _MultiClient({"t1": TransportError("boom"), "t2": TransportError("boom")},
                          pool)
    logs: list[str] = []

    n = _run(Prospector(store, client).sync_joined(log=logs.append))

    assert n == 0
    assert store.get_channel("G1").joined is True, "全挂时绝不能清池子"
    assert any("跳过校正" in m for m in logs)


def test_sync_joined_single_account_behaves_as_before(store: Store) -> None:
    """没配账号池 ⇒ 单号路径，行为与多号改造前一致。"""
    store.upsert_channel(Channel(guild_id="LEFT", joined=True))
    client = _SingleClient(_joined("STAY"))

    _run(Prospector(store, client).sync_joined())

    assert store.get_channel("STAY").joined is True
    assert store.get_channel("LEFT").joined is False, "单号时仍然双向校正"


# ---------- 选目标 ----------

def test_pick_targets_skips_sync_only_channels(store: Store) -> None:
    """今天那 2 条 `当前暂无权限` 的成因：把个人订阅频道当投放目标。"""
    store.upsert_channel(Channel(guild_id="JUNK", name="相亲交友群", joined=True),
                         join_source=JOIN_SOURCE_SYNC)
    store.upsert_boards([Board(guild_id="JUNK", channel_id="C1", name="版块")])
    store.upsert_channel(Channel(guild_id="GOOD", name="网盘资源", joined=True))
    store.upsert_boards([Board(guild_id="GOOD", channel_id="C2", name="版块")])

    got = DailyRunner(_App(store)).pick_targets(10)

    assert [t.guild_id for t in got] == ["GOOD"]
