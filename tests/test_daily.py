# -*- coding: utf-8 -*-
"""每日编排测试（不发网络请求）。

重点覆盖三件真会出事的事：

    * **一个阶段炸了不能拖垮一整天** —— 一次搜索失败不该让今天一条都不发
    * **失败必须出现在日报里** —— 静默跳过是本仓的母题
    * **目标排序与退役** —— 发成功过的优先；存活率归零的摘掉，但**样本不够不动手**
"""

from __future__ import annotations

import asyncio

import pytest

from qqdrive.core.config import AppConfig
from qqdrive.models.entities import Board, Channel
from qqdrive.services import autopause
from qqdrive.services.daily import DailyReport, DailyRunner, write_report
from qqdrive.services.prospector import Prospector
from qqdrive.services.rollout import Target, parse_targets
from qqdrive.store.repository import Store


class _FakeClient:
    def __init__(self, replies: dict | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.replies = replies or {}

    async def call(self, action: str, args: dict):
        self.calls.append((action, args))
        r = self.replies.get(action)
        if isinstance(r, Exception):
            raise r
        return r if r is not None else {}


class _FakeApp:
    def __init__(self, store: Store, client=None, collector=None) -> None:
        self.store = store
        self.config = AppConfig()
        self.client = client
        self.resolver = None
        self.collector = collector


class _FakeCollector:
    def __init__(self) -> None:
        self.called: list[str] = []

    async def collect_guild(self, guild_id: str, pages: int = 2,
                            with_comments: bool = False):
        from qqdrive.models.entities import CollectRun

        self.called.append(guild_id)
        run = CollectRun(guild_id=guild_id)
        run.feeds_new = 1
        return run


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(str(tmp_path / "t.db"))
    yield s
    s.close()


def _run(coro):
    return asyncio.run(coro)


# --- 台账 ---

def test_mark_target_ok_enters_allowlist(store: Store) -> None:
    assert store.allowed_guild_ids() == set()
    store.mark_target_ok("G1", "C1", name="某频道")
    assert store.allowed_guild_ids() == {"G1"}


def test_retired_target_leaves_allowlist(store: Store) -> None:
    """退役了还放行，退役就没意义了。"""
    store.mark_target_ok("G1", "C1")
    store.retire_target("G1", "C1", "存活率 0%")
    assert store.allowed_guild_ids() == set()
    assert store.list_targets()[0]["state"] == "retired"
    assert store.list_targets()[0]["note"] == "存活率 0%"


def test_mark_target_ok_is_idempotent_and_counts(store: Store) -> None:
    for _ in range(3):
        store.mark_target_ok("G1", "C1")
    row = store.list_targets()[0]
    assert row["ok_count"] == 3
    assert row["first_ok_at"] <= row["last_ok_at"]


def test_dead_targets_needs_enough_samples(store: Store) -> None:
    """**样本不够不动手** —— 2 条全删也可能只是运气。"""
    for i in range(2):
        store.record_survival("G1", "C1", f"k{i}", alive=False)
    assert store.dead_targets(min_posts=3) == []

    for i in range(2, 4):
        store.record_survival("G1", "C1", f"k{i}", alive=False)
    dead = store.dead_targets(min_posts=3)
    assert len(dead) == 1 and dead[0]["total"] == 4


def test_dead_targets_ignores_survivors(store: Store) -> None:
    for i in range(5):
        store.record_survival("G2", "C2", f"k{i}", alive=True)
    assert store.dead_targets(min_posts=3) == []


# --- 目标挑选 ---

def test_pick_targets_prefers_proven_boards(store: Store) -> None:
    store.mark_target_ok("G1", "C1", name="已验证")
    store.upsert_channel(Channel(guild_id="G2", name="新手", joined=True))
    store.upsert_boards([Board(guild_id="G2", channel_id="C9", name="版块")])

    app = _FakeApp(store)
    got = DailyRunner(app).pick_targets(10)

    assert [t.guild_id for t in got] == ["G1", "G2"]
    assert got[0].name == "已验证"


def test_pick_targets_skips_blocked_and_unjoined(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="G1", name="没加入", joined=False))
    store.upsert_boards([Board(guild_id="G1", channel_id="C1", name="x")])
    store.upsert_channel(Channel(guild_id="G2", name="已加入", joined=True))
    store.upsert_boards([Board(guild_id="G2", channel_id="C2", name="y")])
    store.block_target("G2", "C2", "暂无权限")

    got = DailyRunner(_FakeApp(store)).pick_targets(10)

    assert got == [], "没加入的不投；进黑名单的不投"


def test_pick_targets_respects_limit(store: Store) -> None:
    for i in range(5):
        store.mark_target_ok(f"G{i}", "C1")
    assert len(DailyRunner(_FakeApp(store)).pick_targets(2)) == 2


# --- 轮内替补 + 反复被封先放一放（2026-10-18）---

def test_pick_targets_can_exclude_this_rounds_picks(store: Store) -> None:
    """替补要靠它：不排除本轮已选过的，替补就会把同一个目标又拎回来（原地打转）。"""
    for i in range(4):
        store.mark_target_ok(f"G{i}", "C1")
    runner = DailyRunner(_FakeApp(store))

    first = runner.pick_targets(2)
    used = {(t.guild_id, t.channel_id) for t in first}
    rest = runner.pick_targets(2, exclude=used)

    assert len(rest) == 2
    assert not ({(t.guild_id, t.channel_id) for t in rest} & used)


def test_pick_targets_skips_repeatedly_banned_boards(store: Store) -> None:
    """连续 `MAX_TARGET_FAILS` 次「账号被封禁」的版块先不投。

    一天 8 轮，每轮都去撞一个"我们这个号池在它那儿不受待见"的版块，
    等于每天固定烧掉 8 次写调用 —— 换别的频道更划算。
    """
    store.mark_target_ok("G1", "C1", name="老被封")
    store.mark_target_ok("G2", "C2", name="好好的")
    for _ in range(DailyRunner.MAX_TARGET_FAILS):
        store.mark_target_fail("G1", "C1")

    got = DailyRunner(_FakeApp(store)).pick_targets(10)

    assert [t.guild_id for t in got] == ["G2"]


def test_success_clears_the_ban_cooldown(store: Store) -> None:
    """发成功一次就清零 —— 这是"先放一放"，不是"永久拉黑"。"""
    store.mark_target_ok("G1", "C1")
    for _ in range(DailyRunner.MAX_TARGET_FAILS):
        store.mark_target_fail("G1", "C1")
    assert DailyRunner(_FakeApp(store)).pick_targets(10) == []

    store.mark_target_ok("G1", "C1")          # 又发成功了

    assert [t.guild_id for t in DailyRunner(_FakeApp(store)).pick_targets(10)] == ["G1"]


def test_fail_only_rows_do_not_jump_the_queue(store: Store) -> None:
    """只失败过的记账行（ok_count=0）不能被当成"发成功过"插到最前面。

    `mark_target_fail` 会建行（`channel` 表里没有的版块也得记下来），
    这些行的 state 也是 'ok'，但它们**从没发成功过** —— 排到优先队列里当靶子，
    就会把真正验证过的目标挤掉。
    """
    store.upsert_channel(Channel(guild_id="G2", name="新频道", joined=True))
    store.upsert_boards([Board(guild_id="G2", channel_id="C2", name="版块")])
    store.mark_target_fail("G1", "C1")        # 只失败过，没成功过

    got = DailyRunner(_FakeApp(store)).pick_targets(10)

    assert [t.guild_id for t in got] == ["G2"]


# --- 阶段隔离 ---

def test_broken_stage_does_not_stop_the_rest(store: Store) -> None:
    """一个阶段炸了，后面的照跑 —— 但必须记进日报。"""
    app = _FakeApp(store)
    runner = DailyRunner(app)
    ran: list[str] = []

    async def boom(_prosp) -> None:
        ran.append("discover")
        raise RuntimeError("搜索挂了")

    async def ok() -> None:
        ran.append("rollout")

    runner._discover = boom          # type: ignore[method-assign]
    runner._rollout = ok             # type: ignore[method-assign]
    runner._retire = lambda: _noop()  # type: ignore[method-assign]
    runner._sync = lambda: _noop()    # type: ignore[method-assign]
    runner._join = lambda _p: _noop()  # type: ignore[method-assign]
    runner._boards = lambda _p: _noop()  # type: ignore[method-assign]
    runner._collect = lambda: _noop()  # type: ignore[method-assign]
    runner._resolve = lambda: _noop()  # type: ignore[method-assign]
    runner._alive = lambda: _noop()   # type: ignore[method-assign]

    rep = _run(runner.run())

    assert ran == ["discover", "rollout"], "后面的阶段必须照跑"
    assert any("搜索挂了" in e for e in rep.errors)


async def _noop() -> None:
    return None


def test_report_markdown_surfaces_errors() -> None:
    rep = DailyReport()
    rep.errors.append("解析口令: TransportError: 签名服务没起")
    md = rep.render_markdown()
    assert "签名服务没起" in md
    assert "出错" in md


def test_report_markdown_has_no_error_section_when_clean() -> None:
    assert "出错" not in DailyReport().render_markdown()


def test_write_report_lands_on_disk(tmp_path) -> None:
    rep = DailyReport()
    p = write_report(rep, str(tmp_path / "daily"))
    assert p.exists() and p.suffix == ".md"


# --- 纳新 ---

def test_sync_joined_marks_channels_joined(store: Store) -> None:
    import base64

    def b64(s: str) -> str:
        return base64.b64encode(s.encode()).decode()

    client = _FakeClient({"get-my-join-guild-info": {
        "msgRspSortGuilds": [{
            "uint64GuildId": "G123",
            "guildUserInfo": {"uint32IsMember": 2},
            "msgGuildInfo": {"bytesGuildName": b64("资源分享站"),
                             "bytesGuildNumber": b64("pd123"),
                             "bytesProfile": b64("各种资源"),
                             "uint32MemberNum": 888},
        }]}})
    n = _run(Prospector(store, client).sync_joined())

    assert n == 1
    ch = store.get_channel("G123")
    assert ch is not None and ch.joined is True
    assert ch.name == "资源分享站", "base64 字段必须解码"
    assert ch.member_count == 888


def test_join_new_skips_already_joined(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="G1", name="已加入", joined=True))
    store.upsert_channel(Channel(guild_id="G2", name="待加入", joined=False))
    client = _FakeClient()

    ok, bad = _run(Prospector(store, client).join_new(limit=10))

    assert (ok, bad) == (1, 0)
    assert [c[1]["guild_id"] for c in client.calls] == ["G2"]
    assert store.get_channel("G2").joined is True


def test_join_new_respects_limit(store: Store) -> None:
    for i in range(5):
        store.upsert_channel(Channel(guild_id=f"G{i}", joined=False))
    client = _FakeClient()
    _run(Prospector(store, client).join_new(limit=2))
    assert len(client.calls) == 2


def test_join_new_counts_failures_without_raising(store: Store) -> None:
    from qqdrive.core.errors import ChannelError

    store.upsert_channel(Channel(guild_id="G1", name="要审批", joined=False))
    client = _FakeClient({"join-guild": ChannelError("需要管理员审批")})

    ok, bad = _run(Prospector(store, client).join_new(limit=10))

    assert (ok, bad) == (0, 1)
    assert store.get_channel("G1").joined is False, "没加进去就不能标成已加入"


def test_discover_counts_only_new(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="OLD", name="老的"))
    client = _FakeClient({"search-guild-content": {"channels": [
        {"guild_id": "OLD", "name": "老的"},
        {"guild_id": "NEW", "name": "新的"},
    ]}})
    fresh = _run(Prospector(store, client).discover(("网盘资源分享",)))

    assert [c.guild_id for c in fresh] == ["NEW"]


def test_discover_survives_search_error(store: Store) -> None:
    from qqdrive.core.errors import ChannelError

    client = _FakeClient({"search-guild-content": ChannelError("搜索失败")})
    assert _run(Prospector(store, client).discover(("x",))) == []


def test_discover_does_not_unjoin_known_channels(store: Store) -> None:
    """实测踩过：搜索结果默认 `joined=False`，upsert 会把已加入的**抹掉**（29→23）。

    后果不是"少一行数据" —— 后面"采集新频道 / 挑投放目标"全都看不见它们，
    表现出来就是"每天发新的频道"这条线莫名断掉。
    """
    store.upsert_channel(Channel(guild_id="G1", name="我们的频道", joined=True))
    client = _FakeClient({"search-guild-content": {"channels": [
        {"guild_id": "G1", "name": "我们的频道"},     # 搜索返回里没有 joined 信息
        {"guild_id": "G2", "name": "新看到的"},
    ]}})
    _run(Prospector(store, client).discover(("x",)))

    assert store.get_channel("G1").joined is True, "看到过 ≠ 没加入"
    assert store.get_channel("G2").joined is False


def test_reconcile_joined_is_the_only_way_back_to_zero(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="G1", joined=True))
    store.upsert_channel(Channel(guild_id="G2", joined=True))

    gone = store.reconcile_joined({"G1"})

    assert gone == 1
    assert store.get_channel("G1").joined is True
    assert store.get_channel("G2").joined is False


def test_sync_joined_reconciles_both_ways(store: Store) -> None:
    import base64

    store.upsert_channel(Channel(guild_id="LEFT", name="退了的", joined=True))
    client = _FakeClient({"get-my-join-guild-info": {"msgRspSortGuilds": [{
        "uint64GuildId": "STAY",
        "msgGuildInfo": {"bytesGuildName": base64.b64encode("还在".encode()).decode()},
    }]}})

    _run(Prospector(store, client).sync_joined())

    assert store.get_channel("STAY").joined is True
    assert store.get_channel("LEFT").joined is False


# --- targets 解析 ---

def test_parse_targets() -> None:
    got = parse_targets("1:2:甲,3:4,坏,5:6:乙")
    assert [(t.guild_id, t.channel_id, t.name) for t in got] == [
        ("1", "2", "甲"), ("3", "4", "3"), ("5", "6", "乙")]


def test_parse_targets_empty() -> None:
    assert parse_targets("") == []
    assert parse_targets(",,:,") == []


# --- 采集轮转 ---

def test_collect_rotates_oldest_first(store: Store) -> None:
    """实测踩过：只挑"从没采过的" ⇒ 采过一次的频道从此再也不采，
    每轮报"没有待采集的频道"，采血阶段等于不存在。

    而新帖是**持续**发出来的 —— 必须反复采同一批频道。
    """
    store.upsert_channel(Channel(guild_id="NEVER", joined=True, last_collected_at=None))
    store.upsert_channel(Channel(guild_id="OLD", joined=True, last_collected_at=1000))
    store.upsert_channel(Channel(guild_id="MID", joined=True, last_collected_at=5000))
    coll = _FakeCollector()

    rep = _run(DailyRunner(_FakeApp(store, collector=coll))._collect())

    assert coll.called == ["NEVER", "OLD", "MID"], "没采过的先来，其余按最久没采排"
    assert rep is None or True          # _collect 只改 report，不返回


def test_collect_skips_unjoined(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="OUT", joined=False))
    coll = _FakeCollector()
    _run(DailyRunner(_FakeApp(store, collector=coll))._collect())
    assert coll.called == []


# --- 入群 ---

def test_join_new_records_failure_reason(store: Store) -> None:
    from qqdrive.core.errors import ChannelError

    store.upsert_channel(Channel(guild_id="G1", name="满员了", joined=False))
    client = _FakeClient({"join-guild": ChannelError("频道成员人数已达上限")})

    _run(Prospector(store, client).join_new(limit=10))

    assert store.get_channel("G1").join_error == "频道成员人数已达上限"


def test_permanently_unjoinable_channels_are_not_retried(store: Store) -> None:
    """满员/封禁这种再试一万次也一样，不能每天烧同一批额度。"""
    for i in range(15):
        c = Channel(guild_id=f"FULL{i}", joined=False)
        c.join_error = "频道成员人数已达上限"
        store.upsert_channel(c)
    store.upsert_channel(Channel(guild_id="FRESH", name="能加的", joined=False))
    client = _FakeClient()

    ok, bad = _run(Prospector(store, client).join_new(limit=10))

    assert (ok, bad) == (1, 0)
    assert [c[1]["guild_id"] for c in client.calls] == ["FRESH"]


def test_never_tried_channels_come_first(store: Store) -> None:
    """否则同一批失败者会一直占满前 limit 个位置。"""
    c = Channel(guild_id="TRIED", joined=False)
    c.join_error = "需要管理员审批"
    store.upsert_channel(c)
    for i in range(3):
        store.upsert_channel(Channel(guild_id=f"NEW{i}", joined=False))
    client = _FakeClient()

    _run(Prospector(store, client).join_new(limit=2))

    tried = [c[1]["guild_id"] for c in client.calls]
    assert "TRIED" not in tried, "试过的排后面，别占满额度"
    assert len(tried) == 2


def test_is_permanent_join_error() -> None:
    from qqdrive.services.prospector import is_permanent_join_error as perm

    assert perm("频道成员人数已达上限") is True
    assert perm("该频道已被封禁") is True
    assert perm("需要管理员审批") is False, "审批可能过几天就过了"
    assert perm("") is False


def test_successful_join_clears_previous_error(store: Store) -> None:
    c = Channel(guild_id="G1", joined=False)
    c.join_error = "网络抖动"
    store.upsert_channel(c)
    _run(Prospector(store, _FakeClient()).join_new(limit=10))

    ch = store.get_channel("G1")
    assert ch.joined is True and ch.join_error == ""


# --- 每日上限（跨进程）---

def test_published_today_is_per_day_not_per_process(store: Store) -> None:
    """实测踩过：`PublishGuard._counts` 是**内存字典**，进程一退就清零 ——
    `PUBLISH_DAILY_LIMIT=3` 实际是"每轮 3 条"，一天跑 N 轮就放大 N 倍。
    """
    import time

    now = int(time.time())
    store.record_publish("G1", "C1", "k1", at=now)
    store.record_publish("G1", "C1", "k2", at=now)
    store.record_publish("G1", "C2", "k3", at=now)      # 别的版块不算
    store.record_publish("G1", "C1", "k9", at=now - 3 * 86400)  # 前天不算

    assert store.published_today("G1", "C1") == 2
    assert store.published_today("G1", "C2") == 1
    assert store.published_today("G2", "C1") == 0


def test_guard_uses_injected_daily_counter(store: Store) -> None:
    """换个进程再跑，上限也还在 —— 这才是"每日"的意思。"""
    import time
    from qqdrive.services.publisher import PublishGuard

    now = int(time.time())
    for i in range(3):
        store.record_publish("G1", "C1", f"k{i}", at=now)

    guard = PublishGuard({"G1"}, daily_limit_per_target=3,
                         count_used=store.published_today)

    assert guard.check("G1", "C1") != "", "已到 3 条就该拒"
    assert guard.check("G1", "C2") == "", "别的版块不受影响"


def test_joined_today_counts_only_today(store: Store) -> None:
    import time

    store.upsert_channel(Channel(guild_id="OLD", joined=True))
    store.mark_joined("OLD", ts=int(time.time()) - 3 * 86400)
    store.upsert_channel(Channel(guild_id="NEW", joined=True))
    store.mark_joined("NEW")

    assert store.joined_today() == 1


def test_reconcile_joined_does_not_restamp_existing_members(store: Store) -> None:
    """实测踩过（2026-10-13 09:00 那轮）：加 `joined_at` 这一列时，
    所有老频道都是 `joined_at=0`，而判据写的是 `joined_at>0` ——
    于是 `reconcile_joined` 把它们**一次性盖成"今天加入"**，
    「今日已加入 47/10，额度用尽」直接把当天额度吃光，入群阶段整个跳过。

    正确判据是**旧的 `joined` 值**：本来就已加入的不该被重新盖章。
    """
    store.upsert_channel(Channel(guild_id="OLD", joined=True))     # joined_at 仍是 0

    store.reconcile_joined({"OLD"})

    assert store.get_channel("OLD").joined is True
    assert store.joined_today() == 0, "老成员不该算成今天加入的"


def test_reconcile_joined_stamps_real_newcomers(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="NEW", joined=False))

    store.reconcile_joined({"NEW"})

    assert store.joined_today() == 1, "真的新加入的要记时刻"


def test_mark_joined_does_not_move_the_timestamp(store: Store) -> None:
    """重复标记不能把 `joined_at` 越推越远，否则「每天几个」永远算不对。"""
    import time

    store.upsert_channel(Channel(guild_id="G1", joined=True))
    first = int(time.time()) - 3 * 86400
    store.mark_joined("G1", ts=first)
    store.mark_joined("G1")                      # 今天又标了一次

    assert store.joined_today() == 0, "还是三天前加的，不算今天"
    assert store.get_channel("G1").joined is True


def test_join_budget_is_daily(store: Store, monkeypatch) -> None:
    """`DAILY_JOIN_LIMIT` 是**每天**的上限，不是每轮。

    加入是这条链上最外部可见的动作，一天跑 4 轮静默变成 40 个是要出事的方向。
    """
    import time

    monkeypatch.setenv("DAILY_JOIN_LIMIT", "3")
    store.upsert_channel(Channel(guild_id="DONE", joined=True))
    store.mark_joined("DONE", ts=int(time.time()))     # 今天已加 1 个
    for i in range(5):
        store.upsert_channel(Channel(guild_id=f"NEW{i}", name=f"网盘资源{i}", joined=False))

    client = _FakeClient()
    runner = DailyRunner(_FakeApp(store, client=client))

    _run(runner._join(Prospector(store, client)))

    assert len(client.calls) == 2, "今日额度 3，已用 1，只剩 2 个"


def test_join_stops_when_daily_budget_exhausted(store: Store, monkeypatch) -> None:
    import time

    monkeypatch.setenv("DAILY_JOIN_LIMIT", "1")
    store.upsert_channel(Channel(guild_id="DONE", joined=True))
    store.mark_joined("DONE", ts=int(time.time()))
    store.upsert_channel(Channel(guild_id="NEW", joined=False))

    client = _FakeClient()
    runner = DailyRunner(_FakeApp(store, client=client))
    _run(runner._join(Prospector(store, client)))

    assert client.calls == [], "额度用尽就不该再发 join 请求"


def test_pick_targets_skips_targets_that_hit_the_daily_cap(store: Store) -> None:
    """轮次越多越容易反复选中已到顶的目标，把真正没发过的挤出去。"""
    import time
    from qqdrive.core.config import AppConfig

    store.mark_target_ok("G1", "C1")
    store.mark_target_ok("G2", "C2")
    now = int(time.time())
    for i in range(AppConfig().publish.daily_limit):
        store.record_publish("G1", "C1", f"k{i}", at=now)

    got = DailyRunner(_FakeApp(store)).pick_targets(10)

    assert [t.guild_id for t in got] == ["G2"], "发满的 G1 不该再占名额"

def test_dead_targets_uses_a_rate_threshold(store: Store) -> None:
    """判据是**比率**不是"存活数 = 0"。

    实测踩过（2026-10-13）：有目标从 2/2（100%）掉到 **1/6（17%）** ——
    那明显不该继续投，但"存活数 = 0"的规则**抓不到它**，它会一直被投下去。
    """
    for i in range(6):
        store.record_survival("G1", "C1", f"k{i}", alive=(i == 0))   # 1/6

    dead = store.dead_targets(min_posts=3, max_rate=0.3)

    assert len(dead) == 1 and dead[0]["rate"] == round(1 / 6, 3)


def test_dead_targets_keeps_decent_ones(store: Store) -> None:
    for i in range(5):
        store.record_survival("G2", "C2", f"k{i}", alive=True)       # 5/5
    for i in range(4):
        store.record_survival("G3", "C3", f"k{i}", alive=(i < 2))    # 2/4 = 50%

    dead = store.dead_targets(min_posts=3, max_rate=0.3)

    assert dead == [], "5/5 与 50% 都该留着"


def test_retire_dead_targets_marks_state(store: Store) -> None:
    from qqdrive.services.rollout import retire_dead_targets

    for i in range(6):
        store.record_survival("G1", "C1", f"k{i}", alive=(i == 0))
    store.mark_target_ok("G1", "C1")

    dead = retire_dead_targets(_FakeApp(store), min_posts=3, max_rate=0.3)

    assert len(dead) == 1
    assert store.allowed_guild_ids() == set(), "退役后不该再放行"
    assert "17%" in store.list_targets()[0]["note"]


def test_join_new_can_be_restricted_to_discovered(store: Store) -> None:
    """只加**刚搜索发现**的频道。

    实测踩过（2026-10-13）：原来是"从所有未加入频道里按人数排前 10 个"，
    于是加进来 9 个**小说群** —— 采了 212 条新帖却只解析出 9 条链接
    （还全是非网盘链）。它们不产网盘资源，白占额度。
    """
    store.upsert_channel(Channel(guild_id="COOL", name="热门闲聊群", joined=False))
    store.upsert_channel(Channel(guild_id="FOUND", name="网盘资源分享站", joined=False))
    client = _FakeClient()

    ok, _ = _run(Prospector(store, client).join_new(
        limit=10, only_guild_ids={"FOUND"}))

    assert ok == 1
    assert [c[1]["guild_id"] for c in client.calls] == ["FOUND"]
    assert store.get_channel("COOL").joined is False


def test_join_new_unrestricted_when_none(store: Store) -> None:
    """`only_guild_ids=None` = 不限制（手工 `--stages join` 时的兜底）。"""
    store.upsert_channel(Channel(guild_id="A", joined=False))
    store.upsert_channel(Channel(guild_id="B", joined=False))
    client = _FakeClient()

    ok, _ = _run(Prospector(store, client).join_new(limit=10))

    assert ok == 2


def test_daily_join_uses_fresh_plus_historical_pan_channels(store: Store,
                                                           monkeypatch) -> None:
    """入群候选 = **本轮新发现的** ∪ **库里躺着没加的网盘类频道**。

    为什么要第二条（2026-10-18 加）：`discover()` 按关键词搜，同一个关键词
    搜出来的永远是同一批 ⇒ 实测连着几天「0 个是新的」，候选集恒为空，
    每天 10 个入群额度一个都没用掉，而池子只出不进（退役/拉黑一直在减）。
    库里当时躺着 239 个没加入的频道，其中 38 个名字/简介带网盘品牌词。

    ⚠️ 但**不能**退回"所有未加入的都加"：10-13 就是这么加进来 9 个小说群，
    采了 212 条新帖只解析出 9 条链接。所以只认品牌词（`PAN_HINTS`）。
    """
    monkeypatch.setenv("DAILY_JOIN_LIMIT", "10")
    store.upsert_channel(Channel(guild_id="OLD_CHAT", name="热门闲聊群", joined=False))
    store.upsert_channel(Channel(guild_id="OLD_STUDY", name="中考高考学习资料分享",
                                 joined=False))
    store.upsert_channel(Channel(guild_id="OLD_PAN", name="夸克网盘资源分享", joined=False))
    store.upsert_channel(Channel(guild_id="FRESH", name="某个新发现的站", joined=False))
    client = _FakeClient()
    runner = DailyRunner(_FakeApp(store, client=client))
    runner._fresh_ids = {"FRESH"}

    _run(runner._join(Prospector(store, client)))

    ids = [c[1]["guild_id"] for c in client.calls]
    assert "FRESH" in ids, "本轮新发现的照旧要加"
    assert "OLD_PAN" in ids, "★ 库里躺着的网盘类频道也要加 —— 否则池子只出不进"
    assert "OLD_CHAT" not in ids, "没有品牌词的照样不加"
    assert "OLD_STUDY" not in ids, "★ 「资源/分享」这类泛词不算 —— 它们不产网盘链"


class _JoinAcc:
    """只给 `_account_views()` 用的假账号（它只要求 `.label` 和 `.secret()`）。"""

    def __init__(self, label: str, token: str) -> None:
        self.label, self._token = label, token

    def secret(self) -> str:
        return self._token


class _JoinPool:
    def __init__(self, accs: list[_JoinAcc]) -> None:
        self.accounts = accs


class _JoinClient:
    """加群用的假通道：`banned` 里的 token 一加就报「账号被封禁」。"""

    def __init__(self, banned: set[str], accs: list[_JoinAcc]) -> None:
        self.banned = banned
        self.account_pool = _JoinPool(accs)
        self.used: list[str] = []

    async def call(self, action: str, args: dict):
        self.used.append("(当前号)")
        return {}

    async def call_as(self, token: str, action: str, args: dict):
        from qqdrive.core.errors import ChannelError

        self.used.append(token)
        if token in self.banned:
            raise ChannelError("账号被封禁，无法加入频道")
        return {}


def test_join_switches_account_when_banned(store: Store) -> None:
    """★ 加群撞「账号被封禁」= **这个号现在不能加人** ⇒ 先换号，不是"这个频道加不了"。

    2026-10-18 15:00 实测：一次加 10 个，除 1 个满员外 **9 个全报这句**，
    而同一批号发帖是好的 ⇒ 与频道无关。当时没有换号，10 个额度全烧在同一个号上。
    """
    store.upsert_channel(Channel(guild_id="G1", name="夸克网盘资源分享", joined=False))
    store.upsert_channel(Channel(guild_id="G2", name="百度网盘社区", joined=False))
    client = _JoinClient({"tok-a"}, [_JoinAcc("主号", "tok-a"), _JoinAcc("二号", "tok-b")])

    ok, bad = _run(Prospector(store, client).join_new(limit=5))

    assert (ok, bad) == (2, 0), "换号之后两个都该加进去"
    assert client.used[:2] == ["tok-a", "tok-b"], "第一个号被限就换第二个"
    assert store.get_channel("G1").joined is True
    for c in store.list_channels():
        assert not c.join_error, "★ 账号问题不能记在频道账上（明天会把好频道排到最后）"


def test_join_stops_round_when_every_account_is_banned(store: Store) -> None:
    """所有号都被限 ⇒ 本轮停手，**不要拿后面 9 个频道继续硬撞**。"""
    for i in range(5):
        store.upsert_channel(Channel(guild_id=f"G{i}", name=f"网盘资源{i}", joined=False))
    client = _JoinClient({"tok-a", "tok-b"},
                         [_JoinAcc("主号", "tok-a"), _JoinAcc("二号", "tok-b")])

    ok, bad = _run(Prospector(store, client).join_new(limit=5))

    assert (ok, bad) == (0, 0)
    assert client.used == ["tok-a", "tok-b"], "只该为**第一个**频道各试一个号就收手"
    assert all(not c.join_error for c in store.list_channels())


def test_join_guild_arg_is_uint64_guild_id() -> None:
    """实测踩过：写成 `guildId` 会被服务端 schema 挡回来，
    报 `Error at "/uint64GuildId": property "uint64GuildId" is missing`，
    10 个入群全部失败。这个接口的参数命名跟 get-guild-info 不一样。"""
    from qqdrive.channels.mcp_args import build_mcp_args

    args = build_mcp_args("join-guild", {"guild_id": "592843764045681811"})

    assert args["uint64GuildId"] == "592843764045681811"
    assert "guildId" not in args


# --- 加入即授权 ---

def test_joined_guild_ids(store: Store) -> None:
    store.upsert_channel(Channel(guild_id="IN", joined=True))
    store.upsert_channel(Channel(guild_id="OUT", joined=False))
    assert store.joined_guild_ids() == {"IN"}


def test_joined_channels_are_trusted_by_default(monkeypatch) -> None:
    """实测踩过：`pick_targets` 从「已加入」里挑目标，而护栏只认
    `.env` 白名单 ∪ 台账 —— 新加入的频道第一帖必被自家护栏挡回，
    "每天发新的频道"对真正的新频道从未生效（实测 18 个频道 / 130 个版块卡住）。
    """
    from qqdrive.core.config import PublishConfig
    from qqdrive.services.publisher import PublishGuard

    monkeypatch.delenv("PUBLISH_TRUST_JOINED", raising=False)
    assert PublishConfig().trust_joined is True

    guard = PublishGuard({"G_JOINED"})
    assert guard.check("G_JOINED", "C1") == ""


def test_trust_joined_can_be_turned_off(monkeypatch) -> None:
    from qqdrive.core.config import PublishConfig

    monkeypatch.setenv("PUBLISH_TRUST_JOINED", "false")
    assert PublishConfig().trust_joined is False

    monkeypatch.setenv("PUBLISH_TRUST_JOINED", "true")
    assert PublishConfig().trust_joined is True


def test_guard_still_fail_closed_with_trust_joined(monkeypatch) -> None:
    """三个来源都空时**仍然拒绝一切** —— "加入即授权"不能让护栏变成 fail-open。"""
    from qqdrive.services.publisher import PublishGuard

    guard = PublishGuard(set())
    assert guard.check("ANY", "ANY") != "", "空集合必须拒绝一切"


def test_rollout_stops_target_on_guard_rejection(store: Store, monkeypatch) -> None:
    """护栏拒绝是"这个目标不该投"，不是"换个资源再试"。

    实测踩过（2026-10-12 21:00 那轮）：「115网盘影视交流」被白名单拒了 14 次，
    每次都 `pi += 1`，**把整个素材池吃干净** —— 后面所有目标一条都发不出去。
    """
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(20)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())

    tried: list[str] = []

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            tried.append(draft.title)
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title,
                                 error="频道 X 不在发布白名单内", rejected=True)

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    stats = _run(R.rollout(app, [Target("甲", "G1", "C1")], per=2))

    assert len(tried) == 1, "被自家护栏拒了就该停，不能烧掉池子"
    assert stats.rejected == 1 and stats.fail == 0


def test_rollout_backs_off_and_aborts_on_sustained_rate_limit(
        store: Store, monkeypatch) -> None:
    """实测踩过（2026-10-13 17:00）：30 秒的**固定**间隔已经不够，
    连续 16 条全部限流 —— 而当时的实现只是"记一笔、换下一个目标"，
    于是它**一直在撞同一堵墙**，每撞一次都在加深限流。
    """
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(30)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    tried: list[str] = []

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            tried.append(draft.title)
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, error="触发限流: 操作过于频繁",
                                 rate_limited=True)

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    targets = [Target("甲", "G1", "C1"), Target("乙", "G2", "C2")]
    stats = _run(R.rollout(app, targets, per=2, rate_backoff=0.01,
                           rate_backoff_max=0.02, max_rate_hits=3))

    assert len(tried) == 3, "撞够上限就该**结束本轮**，别再撞"
    assert stats.rate_limited == 3
    assert stats.ok == 0


def test_rollout_resets_rate_counter_after_a_success(store: Store, monkeypatch) -> None:
    """限流偶尔来一下不该直接结束本轮 —— 成功即清零。"""
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(30)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    seq = iter([True, False, True, False] * 10)     # 限流 / 成功 交替
    calls = {"n": 0}

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            calls["n"] += 1
            rl = next(seq)
            return PublishResult(ok=not rl, guild_id=gid, channel_id=ch,
                                 title=draft.title, feed_id="" if rl else "F",
                                 error="触发限流" if rl else "",
                                 rate_limited=rl)

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    stats = _run(R.rollout(app, [Target("甲", "G1", "C1")], per=3,
                           rate_backoff=0.01, max_rate_hits=2))

    assert stats.ok == 3, "交替出现时限流计数会被清零，不该提前结束"
    assert stats.rate_limited >= 1


def test_duplicated_does_not_wait(store: Store, monkeypatch) -> None:
    """`duplicated` 是**纯本地**判断（查库），没碰平台 —— 不用等间隔。"""
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(50)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    # gap 设成很大：只要有 sleep 就会明显拖慢；本地跳过就不该有
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "30")

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, duplicated=True)

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    t0 = __import__("time").time()
    stats = _run(R.rollout(app, [Target("甲", "G1", "C1")], per=2))
    elapsed = __import__("time").time() - t0

    assert stats.dup == len(pool), "全判重就把池子走完（都是本地判断）"
    assert elapsed < 5, "本地判重不该按平台间隔等（实测踩过：白等 30 秒）"


def test_rollout_treats_plain_failure_as_retry_with_next_resource(
        store: Store, monkeypatch) -> None:
    """对照组：普通失败（非护栏、非黑名单）**应该**换下一个资源继续试。"""
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(5)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    tried: list[str] = []
    # 普通失败那条路会 sleep(PUBLISH_GAP_SECONDS)，默认 30 秒 —— 设 0 免得测试白等
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            tried.append(draft.title)
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, error="网络抖动")

        def tripped(self, gid, ch):
            return len(tried) >= 3

    app = _FakeApp(store)
    app.publisher = _Pub()
    _run(R.rollout(app, [Target("甲", "G1", "C1")], per=2))

    assert len(tried) == 3, "普通失败要换资源；到熔断上限才停"


def test_rollout_counts_account_ban_separately(store: Store, monkeypatch) -> None:
    """「账号被封禁」必须**单列**，而且日志里要带号名。

    这是"号在这个版块里被封"，不是"版块不可发"（换号可能还能发 ⇒ 不能拉黑版块），
    也不是网络抖动那种可重试的失败（换素材重试没用）。
    2026-10-18 实测：一天 16 次封禁全藏在 `fail` 里，轮次表上一点看不出来；
    而且 ❌ 那行不带号名，根本查不出是哪个号被封的（`✅` 那行是带的）。
    """
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(3)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    seen: list[str] = []

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, account="二号",
                                 error="ChannelError: 账号被封禁，无法发帖")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    stats = _run(R.rollout(app, [Target("甲", "G1", "C1")], per=1, log=seen.append))

    assert stats.banned >= 1, "封禁要单独计数"
    assert stats.fail == 0, "封禁不能混进「其它失败」—— 那个数是可重试的意思"
    assert stats.blocked == 0, "更不能当拉黑：版块是好的，换号可能还能发"
    assert any("🚷" in ln and "[二号]" in ln for ln in seen), \
        "日志必须带号名（否则查不出是哪个号被封）"
    assert any("投放小结" in ln for ln in seen), "每轮要有一行小结，别让人自己去数"


def test_rollout_substitutes_a_dead_target(store: Store, monkeypatch) -> None:
    """★ 目标这轮发不出去（被封禁/未入群/拉黑）⇒ 从池子里再拎一个顶上。

    2026-10-18 的背景：12:00 那轮 10 个目标里 5 个「账号被封禁」⇒ 只发出 5 条，
    而池子里还有 80 多个没试过的频道在排队。目标死了就该换，不该让这一轮少发。
    """
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(20)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    hits: list[str] = []

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            hits.append(gid)
            if gid == "DEAD":
                return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                     title=draft.title, account="主号", banned=True,
                                     error="ChannelError: 账号被封禁，无法发帖")
            return PublishResult(ok=True, guild_id=gid, channel_id=ch,
                                 title=draft.title, feed_id="F1", account="二号")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    spares = iter([Target("替补", "GOOD", "C2")])
    seen: list[str] = []
    stats = _run(R.rollout(app, [Target("坏的", "DEAD", "C1")], per=1,
                           spare=lambda _t=None: next(spares, None), max_sub=2,
                           log=seen.append))

    assert stats.banned == 1 and stats.substituted == 1
    assert stats.ok == 1, "替补目标顶上后要真的发出这条"
    assert hits == ["DEAD", "GOOD"], "封禁的只碰一次（换素材没用），然后换目标"
    assert any("↪" in ln and "顶上" in ln for ln in seen)
    assert any("替补 1" in ln for ln in seen), "小结里要看得到替补了几个"


def test_rollout_does_not_substitute_on_rate_limit(store: Store, monkeypatch) -> None:
    """限流**不换目标** —— 平台在压我们，换频道只会撞更多墙。"""
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(20)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, rate_limited=True,
                                 error="触发限流: 操作过于频繁")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    called: list[int] = []
    stats = _run(R.rollout(app, [Target("甲", "G1", "C1")], per=1, max_rate_hits=1,
                           spare=lambda _t=None: called.append(1), max_sub=2))

    assert stats.rate_limited == 1
    assert stats.substituted == 0
    assert called == [], "限流时不该去要替补"


def test_rollout_substitution_is_capped(store: Store, monkeypatch) -> None:
    """替补有上限 —— 不设上限会把素材池（每条都是真实转存/建链）吃干。"""
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(20)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, account_not_joined=True,
                                 error="当前暂无权限")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    spares = iter([Target("替补1", "G2", "C2"), Target("替补2", "G3", "C3")])
    stats = _run(R.rollout(app, [Target("甲", "G1", "C1")], per=1,
                           spare=lambda _t=None: next(spares, None), max_sub=1))

    assert stats.not_joined == 2, "原来那个 + 一个替补，都发不出去"
    assert stats.substituted == 1, "上限 1 就只补一个"


def test_rollout_substitution_gets_the_dead_target(store: Store,
                                                   monkeypatch) -> None:
    """替补回调要收到"刚废掉的那个目标" —— 不然调用方没法排除**整个频道**。

    2026-10-18 18:00 实测：一个频道里 6 个版块全报「当前暂无权限」，
    替补挨个撞了一遍（6 次调用 + 3 分钟），日志里还是同一个频道名。
    """
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(20)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, blocked=True,
                                 error="当前暂无权限")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    seen: list[str] = []

    def _spare(died=None):
        seen.append(died.guild_id if died is not None else "")
        return None

    _run(R.rollout(app, [Target("甲", "DEAD", "C1")], per=1, spare=_spare, max_sub=3))

    assert seen == ["DEAD"], "替补回调要拿到死掉目标的 guild_id"


def test_pick_targets_can_exclude_a_whole_guild(store: Store) -> None:
    """整频道排除：替补时只要这个频道里有一个版块报「暂无权限」，
    它的其它版块也不再试（否则同一句话要撞 6 次）。"""
    store.mark_target_ok("BAD", "C1", name="坏频道1")
    store.mark_target_ok("BAD", "C2", name="坏频道2")
    store.mark_target_ok("GOOD", "C9", name="好频道")

    got = DailyRunner(_FakeApp(store)).pick_targets(10, exclude_guilds={"BAD"})

    assert [t.guild_id for t in got] == ["GOOD"]

def test_rollout_stops_the_round_when_every_account_is_frozen(store: Store,
                                                            monkeypatch) -> None:
    """★ 所有发帖号都被冻结 ⇒ **本轮直接打住**，别拿冻结的号去撞剩下的目标。

    2026-10-20 的实况：主号冻结后，10 个目标每个都先撞它一次 ⇒ 一条素材被
    白白吃掉 ⇒ 10 条素材池只撑得住 5 个目标（连续 6 轮 5/10）。

    ⚠️ 动作是**收手**，不是替补：冻结不是"这个目标废了"（换目标就好），
    而是"根本没号可用"（换目标还是同一批冻结的号）。和连续限流同一类。
    """
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(20)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    hits: list[str] = []

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            hits.append(gid)
            return PublishResult(ok=False, guild_id=gid, channel_id=ch,
                                 title=draft.title, account="主号", frozen=True,
                                 error="ChannelError: 账号被冻结，无法发帖")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    seen: list[str] = []
    targets = [Target("一", "G1", "C1"), Target("二", "G2", "C2"),
               Target("三", "G3", "C3")]
    stats = _run(R.rollout(app, targets, per=1,
                           spare=lambda _t=None: Target("替补", "G9", "C9"),
                           max_sub=3, log=seen.append))

    assert stats.frozen == 1
    assert stats.ok == 0
    assert stats.fail == 0, "★ 冻结不许算进普通失败（那会让人以为是素材/网络问题）"
    assert stats.substituted == 0, "没号可用时替补毫无意义"
    assert hits == ["G1"], "★ 第一个目标撞到冻结就收手，不许再撞第二个"
    assert any("打住" in ln for ln in seen)

class _FrozenJoinClient(_JoinClient):
    """同 `_JoinClient`，但报的是 **「账号被冻结，无法加入频道」**。"""

    async def call_as(self, token: str, action: str, args: dict):
        from qqdrive.core.errors import ChannelError

        self.used.append(token)
        if token in self.banned:
            raise ChannelError("账号被冻结，无法加入频道")
        return {}


def test_join_switches_account_when_frozen(store: Store) -> None:
    """★ 加群撞「账号被冻结」**同样要换号** —— 2026-10-20 漏了这条。

    原来只认「账号被封禁」，冻结是另一句措辞 ⇒ 冻结的号被反复拿去撞：
    这天 **一整天入群 0 个**（10-20 每轮都是 `今日已加入 0/10` +
    3 条「加入失败: 账号被冻结」），额度一个都没花出去。
    """
    store.upsert_channel(Channel(guild_id="G1", name="夸克网盘资源分享", joined=False))
    store.upsert_channel(Channel(guild_id="G2", name="百度网盘社区", joined=False))
    client = _FrozenJoinClient({"tok-a"},
                                [_JoinAcc("主号", "tok-a"), _JoinAcc("二号", "tok-b")])

    ok, bad = _run(Prospector(store, client).join_new(limit=5))

    assert (ok, bad) == (2, 0), "换号之后两个都该加进去"
    assert client.used[:2] == ["tok-a", "tok-b"], "第一个号被冻结就换第二个"
    for c in store.list_channels():
        assert not c.join_error, "★ 账号问题不能记在频道账上"

def test_check_alive_does_not_treat_transient_errors_as_deleted(store: Store,
                                                                monkeypatch) -> None:
    """★ 「查不到」≠「已删」—— 临时错误必须**不覆盖**已有结论。

    2026-10-20 18:00 那轮的实况：原实现 `except QQDriveError: alive = False`，
    把 `请求失败，请稍后重试`（临时抖动）和 `账号被冻结` 全写成"帖子已被删"。
    200 条判了 180 条已删（存活率 10%），复核 12 条发现 **4 条是误判**。

    后果不是"数字难看"：`retire_dead_targets` 拿这张表算存活率，<30% 就
    **永久退役**那个频道 —— 一轮坏数据能把投放池清掉大半。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)   # 上次是活的

    class _Client:
        async def call(self, action, args):
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删", 0) == 0, "★ 临时错误不许记成已删"
    assert stat.get("查不到(未覆盖)") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 1, "★ 查不到时旧结论必须原样保留（不能替平台宣布帖子没了）"


def test_check_alive_counts_a_real_deletion(store: Store, monkeypatch) -> None:
    """明确的「数据已被删除」才写 `alive=0` —— 这句是平台对帖子的回答。"""
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)

    class _Client:
        async def call(self, action, args):
            raise ChannelError("呀，来晚了，数据已被删除")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 0, "确认已删就该记 0"


def test_check_alive_aborts_when_most_checks_fail(store: Store, monkeypatch) -> None:
    """过半查不到 ⇒ **本轮巡检整体不可信**，提前中止，别再糟蹋剩下的记录。

    号被冻结 / 接口在限的时候，继续跑只会把更多"活的"写成"死的"，
    而且要多花几十分钟 —— 停手是最省的选择。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    for i in range(60):
        store.record_publish("G", "C", f"k{i}", resource_name=f"资源{i}",
                             feed_id=f"F{i}")
        store.record_survival("G", "C", f"k{i}", feed_id=f"F{i}", alive=True)

    calls = {"n": 0}

    class _Client:
        async def call(self, action, args):
            calls["n"] += 1
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    seen: list[str] = []
    stat = _run(R.check_alive(app, gap=0, limit=60, log=seen.append))

    assert calls["n"] < 60, f"过半之后要停手，实际打了 {calls['n']} 次"
    assert any("不可信" in ln for ln in seen), "日志要说清为什么停"
    rows = store._conn.execute(
        "SELECT SUM(alive), COUNT(*) FROM publish_survival").fetchone()
    assert rows[0] == rows[1], "★ 一条都不许被改成「已删」"

def test_check_alive_does_not_treat_transient_errors_as_deleted(store: Store,
                                                                monkeypatch) -> None:
    """★ 「查不到」≠「已删」—— 临时错误必须**不覆盖**已有结论。

    2026-10-20 18:00 那轮的实况：原实现 `except QQDriveError: alive = False`，
    把 `请求失败，请稍后重试`（临时抖动）和 `账号被冻结` 全写成"帖子已被删"。
    200 条判了 180 条已删（存活率 10%），复核 12 条发现 **4 条是误判**。

    后果不是"数字难看"：`retire_dead_targets` 拿这张表算存活率，<30% 就
    **永久退役**那个频道 —— 一轮坏数据能把投放池清掉大半。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)   # 上次是活的

    class _Client:
        async def call(self, action, args):
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删", 0) == 0, "★ 临时错误不许记成已删"
    assert stat.get("查不到(未覆盖)") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 1, "★ 查不到时旧结论必须原样保留（不能替平台宣布帖子没了）"


def test_check_alive_counts_a_real_deletion(store: Store, monkeypatch) -> None:
    """明确的「数据已被删除」才写 `alive=0` —— 这句是平台对帖子的回答。"""
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)

    class _Client:
        async def call(self, action, args):
            raise ChannelError("呀，来晚了，数据已被删除")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 0, "确认已删就该记 0"


def test_check_alive_aborts_when_most_checks_fail(store: Store, monkeypatch) -> None:
    """过半查不到 ⇒ **本轮巡检整体不可信**，提前中止，别再糟蹋剩下的记录。

    号被冻结 / 接口在限的时候，继续跑只会把更多"活的"写成"死的"，
    而且要多花几十分钟 —— 停手是最省的选择。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    for i in range(60):
        store.record_publish("G", "C", f"k{i}", resource_name=f"资源{i}",
                             feed_id=f"F{i}")
        store.record_survival("G", "C", f"k{i}", feed_id=f"F{i}", alive=True)

    calls = {"n": 0}

    class _Client:
        async def call(self, action, args):
            calls["n"] += 1
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    seen: list[str] = []
    stat = _run(R.check_alive(app, gap=0, limit=60, log=seen.append))

    assert calls["n"] < 60, f"过半之后要停手，实际打了 {calls['n']} 次"
    assert any("不可信" in ln for ln in seen), "日志要说清为什么停"
    rows = store._conn.execute(
        "SELECT SUM(alive), COUNT(*) FROM publish_survival").fetchone()
    assert rows[0] == rows[1], "★ 一条都不许被改成「已删」"

def test_check_alive_does_not_treat_transient_errors_as_deleted(store: Store,
                                                                monkeypatch) -> None:
    """★ 「查不到」≠「已删」—— 临时错误必须**不覆盖**已有结论。

    2026-10-20 18:00 那轮的实况：原实现 `except QQDriveError: alive = False`，
    把 `请求失败，请稍后重试`（临时抖动）和 `账号被冻结` 全写成"帖子已被删"。
    200 条判了 180 条已删（存活率 10%），复核 12 条发现 **4 条是误判**。

    后果不是"数字难看"：`retire_dead_targets` 拿这张表算存活率，<30% 就
    **永久退役**那个频道 —— 一轮坏数据能把投放池清掉大半。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)

    class _Client:
        async def call(self, action, args):
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删", 0) == 0, "★ 临时错误不许记成已删"
    assert stat.get("查不到(未覆盖)") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 1, "★ 查不到时旧结论必须原样保留（不能替平台宣布帖子没了）"


def test_check_alive_counts_a_real_deletion(store: Store, monkeypatch) -> None:
    """明确的「数据已被删除」才写 `alive=0` —— 这句是平台对帖子的回答。"""
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)

    class _Client:
        async def call(self, action, args):
            raise ChannelError("呀，来晚了，数据已被删除")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 0, "确认已删就该记 0"


def test_check_alive_aborts_when_most_checks_fail(store: Store, monkeypatch) -> None:
    """过半查不到 ⇒ **本轮巡检整体不可信**，提前中止，别再糟蹋剩下的记录。

    号被冻结 / 接口在限的时候，继续跑只会把更多"活的"写成"死的"，
    而且要多花几十分钟 —— 停手是最省的选择。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    for i in range(60):
        store.record_publish("G", "C", f"k{i}", resource_name=f"资源{i}",
                             feed_id=f"F{i}")
        store.record_survival("G", "C", f"k{i}", feed_id=f"F{i}", alive=True)

    calls = {"n": 0}

    class _Client:
        async def call(self, action, args):
            calls["n"] += 1
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    seen = []
    stat = _run(R.check_alive(app, gap=0, limit=60, log=seen.append))

    assert calls["n"] < 60, f"过半之后要停手，实际打了 {calls['n']} 次"
    assert any("不可信" in ln for ln in seen), "日志要说清为什么停"
    rows = store._conn.execute(
        "SELECT SUM(alive), COUNT(*) FROM publish_survival").fetchone()
    assert rows[0] == rows[1], "★ 一条都不许被改成「已删」"

def test_check_alive_does_not_treat_transient_errors_as_deleted(store: Store,
                                                                monkeypatch) -> None:
    """★ 「查不到」≠「已删」—— 临时错误必须**不覆盖**已有结论。

    2026-10-20 18:00 那轮的实况：原实现 `except QQDriveError: alive = False`，
    把 `请求失败，请稍后重试`（临时抖动）和 `账号被冻结` 全写成"帖子已被删"。
    200 条判了 180 条已删（存活率 10%），复核 12 条发现 **4 条是误判**。

    后果不是"数字难看"：`retire_dead_targets` 拿这张表算存活率，<30% 就
    **永久退役**那个频道 —— 一轮坏数据能把投放池清掉大半。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)

    class _Client:
        async def call(self, action, args):
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删", 0) == 0, "★ 临时错误不许记成已删"
    assert stat.get("查不到(未覆盖)") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 1, "★ 查不到时旧结论必须原样保留（不能替平台宣布帖子没了）"


def test_check_alive_counts_a_real_deletion(store: Store, monkeypatch) -> None:
    """明确的「数据已被删除」才写 `alive=0` —— 这句是平台对帖子的回答。"""
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    store.record_publish("G", "C", "k1", resource_name="资源1", feed_id="F1")
    store.record_survival("G", "C", "k1", feed_id="F1", alive=True)

    class _Client:
        async def call(self, action, args):
            raise ChannelError("呀，来晚了，数据已被删除")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    stat = _run(R.check_alive(app, gap=0))

    assert stat.get("已删") == 1
    alive = store._conn.execute(
        "SELECT alive FROM publish_survival WHERE resource_key='k1'").fetchone()[0]
    assert alive == 0, "确认已删就该记 0"


def test_check_alive_aborts_when_most_checks_fail(store: Store, monkeypatch) -> None:
    """过半查不到 ⇒ **本轮巡检整体不可信**，提前中止，别再糟蹋剩下的记录。

    号被冻结 / 接口在限的时候，继续跑只会把更多"活的"写成"死的"，
    而且要多花几十分钟 —— 停手是最省的选择。
    """
    from qqdrive.core.errors import ChannelError
    from qqdrive.services import rollout as R

    for i in range(60):
        store.record_publish("G", "C", f"k{i}", resource_name=f"资源{i}",
                             feed_id=f"F{i}")
        store.record_survival("G", "C", f"k{i}", feed_id=f"F{i}", alive=True)

    calls = {"n": 0}

    class _Client:
        async def call(self, action, args):
            calls["n"] += 1
            raise ChannelError("请求失败，请稍后重试")

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    app = _FakeApp(store)
    app.client = _Client()
    seen = []
    stat = _run(R.check_alive(app, gap=0, limit=60, log=seen.append))

    assert calls["n"] < 60, f"过半之后要停手，实际打了 {calls['n']} 次"
    assert any("不可信" in ln for ln in seen), "日志要说清为什么停"
    rows = store._conn.execute(
        "SELECT SUM(alive), COUNT(*) FROM publish_survival").fetchone()
    assert rows[0] == rows[1], "★ 一条都不许被改成「已删」"


# --- 自动停机闸（2026-10-25） ---

def test_paused_round_returns_before_any_call(store: Store, tmp_path, monkeypatch) -> None:
    """停机中 ⇒ 一个接口都别调。当初就是每轮 20 次空撞撞出了加重处罚的风险。"""
    app = _FakeApp(store, client=_FakeClient())
    runner = DailyRunner(app)
    for _ in range(3):
        autopause.record_round(tmp_path, ok=0, banned=10, frozen=0, targets=10)
    monkeypatch.setattr(runner, "_daily_dir", lambda: tmp_path)
    rep = _run(runner.run())
    assert app.client.calls == []
    assert rep.rollout == {}
    assert rep.finished_at, "被拦下的轮次也要有结束时间（界面按这个判活）"


def test_probe_round_runs_only_the_rollout_stage(store: Store, tmp_path,
                                                 monkeypatch) -> None:
    """试探轮只发一条、只跑投放 —— 纳新/入群/采集/巡检全跳过。"""
    app = _FakeApp(store, client=_FakeClient())
    runner = DailyRunner(app)
    monkeypatch.setattr(runner, "_daily_dir", lambda: tmp_path)
    monkeypatch.setattr(autopause, "decision",
                        lambda d, labels=None, now=None: (True, "[试探] 测一下", True))
    seen: dict = {}

    async def fake_rollout() -> None:
        seen["probe"] = runner._probe

    monkeypatch.setattr(runner, "_rollout", fake_rollout)
    rep = _run(runner.run())
    assert seen.get("probe") is True
    assert app.client.calls == [], "试探轮不该去撞那些被封的号"
    assert rep.collected == 0 and rep.boards == 0 and rep.alive == {}


def test_dead_round_pauses_the_next_run(store: Store, tmp_path, monkeypatch) -> None:
    """端到端：投放零产出连着 3 轮 ⇒ 第 4 轮开跑就被拦。"""
    app = _FakeApp(store, client=_FakeClient())
    runner = DailyRunner(app)
    monkeypatch.setattr(runner, "_daily_dir", lambda: tmp_path)
    monkeypatch.setattr(runner, "pick_targets",
                        lambda *a, **k: [Target(name="某频道", guild_id="G1",
                                                  channel_id="C1")])

    class _Stats:
        ok = 0
        banned = 10
        frozen = 0

        def as_dict(self):
            return {"ok": 0, "banned": 10}

    async def fake_rollout(app_, targets, **kw):
        return _Stats()

    async def empty() -> None:
        return None

    for name in ("_retire", "_sync", "_discover", "_join", "_boards",
                 "_collect", "_resolve", "_alive"):
        monkeypatch.setattr(runner, name, empty)
    monkeypatch.setattr(runner, "_invite_line", lambda: type(
        "I", (), {"warning": "", "text": "", "source": ""})())
    import qqdrive.services.daily as daily_mod
    monkeypatch.setattr(daily_mod, "rollout", fake_rollout)

    for _ in range(3):
        _run(runner.run())
    assert autopause.skip_reason(tmp_path), "3 轮死轮之后必须停机"
    rep = _run(runner.run())
    assert rep.rollout == {}


def test_publish_gap_gets_jitter() -> None:
    """发帖间隔必须随机 —— 固定 30 秒是最容易被识别出来的机器节拍。"""
    from qqdrive.services import rollout as R

    lo, hi = R.GAP_JITTER
    seen = {round(R._jitter(30), 3) for _ in range(30)}
    assert len(seen) > 1, "30 次采样全是同一个值 = 没抖动"
    assert all(30 * lo <= v <= 30 * hi for v in seen)
    assert R._jitter(0) == 0.0, "0 间隔要原样返回，否则测试/演示会跑不动"
    assert R._jitter(-5) == 0.0


def test_publish_gap_gets_jitter() -> None:
    """发帖间隔必须随机 —— 固定 30 秒是最容易被识别出来的机器节拍。"""
    from qqdrive.services import rollout as R

    lo, hi = R.GAP_JITTER
    seen = {round(R._jitter(30), 3) for _ in range(30)}
    assert len(seen) > 1, "30 次采样全是同一个值 = 没抖动"
    assert all(30 * lo <= v <= 30 * hi for v in seen)
    assert R._jitter(0) == 0.0, "0 间隔要原样返回，否则测试/演示会跑不动"
    assert R._jitter(-5) == 0.0


# --- 足迹预算（2026-10-25，避免"高频异常发帖"） ---

def _runner_with_cfg(app, per_account: int) -> DailyRunner:
    """造一个开着足迹预算的 runner（配置是 frozen，只能整体换）。"""
    import dataclasses

    runner = DailyRunner(app)
    runner._cfg = dataclasses.replace(runner._cfg,
                                      footprint_per_account=per_account)
    return runner


def test_footprint_disabled_by_default(store: Store) -> None:
    """默认 0 = 不限制 —— 老部署升级后行为一个字都不许变。"""
    runner = DailyRunner(_FakeApp(store))
    assert runner._cfg.footprint_per_account == 0
    assert runner._footprint_room() is None


def test_footprint_counts_today_posts(store: Store) -> None:
    runner = _runner_with_cfg(_FakeApp(store), 10)
    runner._account_labels = lambda: ["主号", "二号", "三号"]
    assert runner._footprint_room() == (30, 30, 0)
    for i in range(4):
        store.record_publish("G1", f"C{i}", f"k{i}")
    left, cap, used = runner._footprint_room()
    assert (left, cap, used) == (26, 30, 4)


def test_footprint_ignores_yesterday(store: Store) -> None:
    """昨天发的不算今天的额度 —— 否则每天刚开始就已经"超了"。"""
    import time

    from qqdrive.store.repository import midnight

    runner = _runner_with_cfg(_FakeApp(store), 5)
    runner._account_labels = lambda: ["主号"]
    store.record_publish("G1", "C1", "k1", at=midnight() - 3600)
    assert runner._footprint_room() == (5, 5, 0)
    assert time.time() > 0


def test_footprint_exhausted_stops_the_round(store: Store) -> None:
    app = _FakeApp(store, client=_FakeClient())
    runner = _runner_with_cfg(app, 10)
    runner._account_labels = lambda: ["主号"]
    seen: list[str] = []
    runner._log = seen.append
    for i in range(10):
        store.record_publish("G1", f"C{i}", f"k{i}")
    _run(runner._rollout())
    assert any("[足迹]" in m and "额度用完" in m for m in seen), seen
    assert app.client.calls == [], "额度用完连选材都不该开始"


def test_footprint_clamps_the_target_count(store: Store) -> None:
    app = _FakeApp(store, client=_FakeClient())
    runner = _runner_with_cfg(app, 10)
    runner._account_labels = lambda: ["主号", "二号"]
    asked: list[int] = []
    runner.pick_targets = lambda limit, **k: (asked.append(limit), [])[1]
    for i in range(18):
        store.record_publish("G1", f"C{i}", f"k{i}")
    _run(runner._rollout())
    assert asked == [2], f"20 - 18 还剩 2 条，应该只投 2 个目标，实际 {asked}"
def test_invite_line_is_sparse_when_configured(store: Store, monkeypatch) -> None:
    """`PUBLISH_INVITE_EVERY=3` ⇒ 三条帖子只有一条带群号。

    每条都挂同一个群号，《QQ频道服务协议》8.2 里「导流到其他平台的联系方式」
    和「频繁发布相同、相似形式、内容的广告信息」会同时命中 —— 机器数重复度
    就能判，不需要读懂内容。
    """
    import dataclasses

    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(9)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())

    with_invite: list[bool] = []

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            with_invite.append(("👥" in draft.content, "我们的简介" in draft.content))
            return PublishResult(ok=True, guild_id=gid, channel_id=ch,
                                 title=draft.title, feed_id="F")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    app.config = dataclasses.replace(
        app.config,
        publish=dataclasses.replace(app.config.publish, promo_every=3))
    stats = _run(R.rollout(app, [Target("甲", "G1", "C1")], per=9,
                           group_invite="加群：123456789", intro="我们的简介"))
    assert stats.ok == 9
    assert sum(x[0] for x in with_invite) == 3, f"9 条里只有 3 条该带群号：{with_invite}"
    assert sum(x[1] for x in with_invite) == 3, f"简介也要一起稀疏：{with_invite}"
    assert with_invite[0] == (True, True), "第 1 条要带尾巴（不然等于砍掉一半引流）"


def test_invite_line_every_post_by_default(store: Store, monkeypatch) -> None:
    """默认 1 = 每条都带（老行为一个字都不许变）。"""
    from qqdrive.services import rollout as R
    from qqdrive.services.publisher import PublishResult
    from qqdrive.services.source import Resource

    monkeypatch.setenv("PUBLISH_GAP_SECONDS", "0")
    pool = [Resource(name=f"资源{i}", share_url="u") for i in range(3)]

    class _Src:
        def pool(self, need, log=None, skip_keys=None, skip_dedupe=None):
            return pool

    monkeypatch.setattr(R, "make_source", lambda *a, **k: _Src())
    seen: list[bool] = []

    class _Pub:
        async def publish(self, gid, ch, draft, dry_run=False):
            seen.append("👥" in draft.content)
            return PublishResult(ok=True, guild_id=gid, channel_id=ch,
                                 title=draft.title, feed_id="F")

        def tripped(self, gid, ch):
            return False

    app = _FakeApp(store)
    app.publisher = _Pub()
    assert app.config.publish.promo_every == 1
    _run(R.rollout(app, [Target("甲", "G1", "C1")], per=3,
                   group_invite="加群：123456789"))
    assert all(seen), "默认每条都要带引流行"
