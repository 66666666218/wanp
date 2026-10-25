"""QQ 发帖账号池的回归测试。

钉住五条纪律（每条都对应一个实测结论或一个真实踩过的坑）：

1. **单号（或没配）时完全不启用** —— `load()` 返回 None。
   这是最重要的一条：加了这个功能，老的单号部署必须**逐字保持原行为**。
2. **轮换位置落盘** —— 计划任务每轮新起进程，不落盘就每轮都从一号开始，
   多号等于没开。
3. **撞限流立即冷却并换号**（不是"连续几次才冷却"）——
   `操作过于频繁` 是平台明确的额度信号，继续用同一个号只会把恢复时间推远。
4. **全在冷却时也要给出号**（最早恢复的那个）—— 返回 None 会让投放整个停摆，
   而"等一会儿可能就好了"，停着是明确更差的选择。
5. **凭证明文不进 repr**。
"""

from __future__ import annotations

import json

import pytest

from qqdrive.channels.base import BaseChannelClient
from qqdrive.core.errors import ChannelError, RateLimitError
from qqdrive.channels.qq_accounts import (
    COOLDOWN_SECONDS, QQAccount, QQAccountPool, QQAccountsError,
    RotatingTokenProvider, _mask, _read_token_file, scan_qq_accounts,
)


def _write_accounts(tmp_path, items: list[dict]) -> str:
    p = tmp_path / "qq_accounts.json"
    p.write_text(json.dumps({"accounts": items}, ensure_ascii=False), encoding="utf-8")
    return str(p)


def _two(tmp_path) -> tuple[str, str]:
    """两个号 + 一个独立状态文件。"""
    return (_write_accounts(tmp_path, [
        {"label": "主号", "token": "TOKEN-AAAAAAAAAAAA"},
        {"label": "二号", "token": "TOKEN-BBBBBBBBBBBB"},
    ]), str(tmp_path / "qq.state.json"))


# ---------- 纪律 1：单号不启用 ----------

def test_no_file_means_single_account_mode(tmp_path):
    """没配账号文件 ⇒ None ⇒ 上层保持单号行为。"""
    assert QQAccountPool.load(str(tmp_path / "nope.json")) is None


def test_one_account_does_not_enable_rotation(tmp_path):
    """只有 1 个号时**不启用**轮换 —— 轮换/冷却对单号全是负担。"""
    f = _write_accounts(tmp_path, [{"label": "主号", "token": "TOKEN-AAAAAAAAAAAA"}])
    assert QQAccountPool.load(f, str(tmp_path / "s.json")) is None


def test_disabled_accounts_do_not_count(tmp_path):
    """两个号但一个 disabled ⇒ 实际只有 1 个 ⇒ 仍不启用。"""
    f = _write_accounts(tmp_path, [
        {"label": "主号", "token": "TOKEN-AAAAAAAAAAAA"},
        {"label": "二号", "token": "TOKEN-BBBBBBBBBBBB", "enabled": False},
    ])
    assert QQAccountPool.load(f, str(tmp_path / "s.json")) is None


def test_broken_file_raises_instead_of_silently_degrading(tmp_path):
    """凭据文件坏了要**喊出来**，不能静默当"没配" ——
    那会让投放一条都发不出，日志上只看到"没有可用账号"。
    """
    p = tmp_path / "qq_accounts.json"
    p.write_text("{不是合法 json", encoding="utf-8")
    with pytest.raises(QQAccountsError):
        QQAccountPool.load(str(p))


# ---------- 纪律 1b：幽灵号不算号（2026-10-16 补） ----------
# 原来只判 `token_file` 字段非空、不判文件在不在 ⇒ 配了二号但 token2 还没导出时，
# 池子按 2 个号轮换，落到二号那一刻 get() 抛 AuthError，每隔一次发帖就失败。
# 这比单号模式差得多，也正是本项目反复踩过的「留空 = 静默瘫痪」。

def test_missing_token_file_does_not_count(tmp_path):
    """token_file 指向不存在的文件 ⇒ 这个号不算数 ⇒ 回到单号模式。"""
    f = _write_accounts(tmp_path, [
        {"label": "主号", "token": "TOKEN-AAAAAAAAAAAA"},
        {"label": "二号", "token_file": str(tmp_path / "token2-还没导出")},
    ])
    assert QQAccountPool.load(f, str(tmp_path / "s.json")) is None


def test_existing_token_file_counts(tmp_path):
    """文件真在 ⇒ 算数（与上一条互为对照，证明判据是"文件在不在"）。"""
    tf = tmp_path / "token2"
    tf.write_text("TOKEN=TOKEN-BBBBBBBBBBBB\n", encoding="utf-8")
    f = _write_accounts(tmp_path, [
        {"label": "主号", "token": "TOKEN-AAAAAAAAAAAA"},
        {"label": "二号", "token_file": str(tf)},
    ])
    pool = QQAccountPool.load(f, str(tmp_path / "s.json"))
    assert pool is not None and len(pool) == 2


def test_scan_separates_usable_and_phantom(tmp_path):
    """诊断函数要把"配了但取不到 token"的点出来，不能静默合并。"""
    f = _write_accounts(tmp_path, [
        {"label": "主号", "token": "TOKEN-AAAAAAAAAAAA"},
        {"label": "二号", "token_file": str(tmp_path / "nope")},
        {"label": "三号", "token": "TOKEN-CCCCCCCCCCCC", "enabled": False},
    ])
    usable, phantom = scan_qq_accounts(f)
    assert [a.label for a in usable] == ["主号"]
    assert [a.label for a in phantom] == ["二号"]


def test_phantom_alongside_two_usable_still_rotates(tmp_path):
    """3 个号里 1 个是幽灵 ⇒ 仍按 2 个号启用轮换，幽灵不占位。"""
    tf = tmp_path / "token2"
    tf.write_text("TOKEN=TOKEN-BBBBBBBBBBBB\n", encoding="utf-8")
    f = _write_accounts(tmp_path, [
        {"label": "主号", "token": "TOKEN-AAAAAAAAAAAA"},
        {"label": "二号", "token_file": str(tf)},
        {"label": "三号", "token_file": str(tmp_path / "token3-还没导出")},
    ])
    pool = QQAccountPool.load(f, str(tmp_path / "s.json"))
    assert pool is not None
    assert [a.label for a in pool.accounts] == ["主号", "二号"]
    assert [a.label for a in pool.phantoms] == ["三号"]


# ---------- 纪律 2：轮换落盘 ----------

def test_rotation_continues_across_processes(tmp_path):
    """换个进程重新 load，游标不从 0 开始。"""
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    assert pool is not None
    first = pool.current().label
    pool.rotate()
    second = pool.current().label
    assert first != second

    again = QQAccountPool.load(f, s)          # 模拟计划任务新起的进程
    assert again is not None
    assert again.current().label == second    # 接着转，不是从头来


def test_rotate_cycles_through_all(tmp_path):
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    assert len(pool) == 2
    seen = {pool.current().label}
    for _ in range(5):
        seen.add(pool.rotate().label)
    assert seen == {"主号", "二号"}


# ---------- 纪律 3：撞限流立即冷却并换号 ----------

def test_rate_limit_cools_current_and_switches(tmp_path):
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    victim = pool.current().label
    pool.mark_limited("操作过于频繁")

    assert pool.is_cooling(QQAccount(label=victim))
    # 撞了以后**立刻**切到另一个号，而不是继续用撞了的那个
    assert pool.current().label != victim


def test_one_hit_is_enough_to_cool(tmp_path):
    """`MAX_FAILS` 必须是 1 —— 网盘那边是"连续 3 次"，那边失败可能只是网络抖动；
    这边 `操作过于频繁` 是平台明确的额度信号，撞一次就该换人。
    """
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    pool.mark_limited("操作过于频繁")          # 只撞一次
    assert pool.available() != pool.accounts


def test_mark_ok_clears_the_account_that_just_succeeded(tmp_path):
    """发成功 ⇒ 解除**当前号**（就是刚发帖那个号）的冷却。

    ⚠️ 注意语义：撞限流的号会被 `mark_limited` 冷却**并切走**，
    所以 `mark_ok` 解除的是"这轮实际发帖成功用的号"，不是上一个撞墙的号
    —— 那个号确实该继续冷却。
    """
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    pool.mark_limited("操作过于频繁")          # 主号冷却，切到二号
    pool.mark_limited("操作过于频繁")          # 二号也冷却 ⇒ 全在冷却

    cur = pool.current()                      # 全冷却时给最早恢复的那个
    assert pool.is_cooling(cur)
    pool.mark_ok()                            # 用它发成功了 ⇒ 解除
    assert not pool.is_cooling(cur)


def test_cooldown_expires(monkeypatch, tmp_path):
    """冷却是**带到期时间的禁用**，不是永久拉黑。"""
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    pool.mark_limited("操作过于频繁")
    assert pool.available() != pool.accounts

    now = __import__("time").time()
    monkeypatch.setattr("time.time", lambda: now + COOLDOWN_SECONDS + 1)
    assert pool.available() == pool.accounts


# ---------- 纪律 4：全冷却也要给号 ----------

def test_all_cooling_still_returns_earliest(tmp_path):
    """全在冷却时返回**最早恢复**的那个，绝不返回 None。

    None 会让投放整个停摆；而"等一会可能就好了"，停着是明确更差的选择。
    """
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    pool.mark_limited("操作过于频繁")
    pool.mark_limited("操作过于频繁")          # 两个都进冷却
    assert pool.available() == []
    assert pool.current() is not None         # 仍然给得出号


# ---------- 纪律 5：凭据脱敏 ----------

def test_repr_masks_token():
    acc = QQAccount(label="主号", token="TOKEN-AAAAAAAAAAAA")
    assert "TOKEN-AAAAAAAAAAAA" not in repr(acc)
    assert "主号" in repr(acc)


def test_mask_hides_middle():
    assert "SECRET" not in _mask("SECRET-MIDDLE-END")


def test_status_never_leaks_plaintext(tmp_path):
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    blob = json.dumps(pool.status(), ensure_ascii=False)
    assert "TOKEN-AAAAAAAAAAAA" not in blob
    assert "TOKEN-BBBBBBBBBBBB" not in blob


# ---------- token 读取 ----------

def test_token_file_preferred_and_readable(tmp_path):
    tf = tmp_path / "token1"
    tf.write_text("# 注释\nTOKEN=abc123\n", encoding="utf-8")
    assert _read_token_file(tf) == "abc123"
    acc = QQAccount(label="主号", token_file=str(tf))
    assert acc.secret() == "abc123"


def test_missing_token_file_yields_empty(tmp_path):
    assert _read_token_file(tmp_path / "none") == ""


# ---------- TokenProvider ----------

@pytest.mark.asyncio
async def test_provider_returns_current_token(tmp_path):
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    prov = RotatingTokenProvider(pool)                    # type: ignore[arg-type]
    tok = await prov.get()
    assert tok == pool.current().secret()


@pytest.mark.asyncio
async def test_provider_get_does_not_rotate(tmp_path):
    """`get()` 只取当前号，**不推进轮换**。

    否则读操作（采集/巡检）每次 call 都会顺手换一个号，
    发帖时到底用的哪个号就不可控了。
    """
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    prov = RotatingTokenProvider(pool)                    # type: ignore[arg-type]
    before = pool.current().label
    await prov.get()
    await prov.get()
    assert pool.current().label == before


@pytest.mark.asyncio
async def test_invalidate_switches_account(tmp_path):
    """token 失效 ⇒ 当作撞了一次，换号重试。"""
    f, s = _two(tmp_path)
    pool = QQAccountPool.load(f, s)
    prov = RotatingTokenProvider(pool)                    # type: ignore[arg-type]
    before = pool.current().label
    await prov.invalidate()
    assert pool.current().label != before


# ---------- 发布器集成：撞限流必须换号 ----------

def _two_account_pool(tmp_path):
    f, s = _two(tmp_path)
    return QQAccountPool.load(f, s)


class _FakeClient(BaseChannelClient):
    """会按脚本抛错/成功的假通道。"""

    name = "fake"

    def __init__(self, pool=None, fail_times: int = 0) -> None:
        self.account_pool = pool
        self.fail_times = fail_times
        self.calls = 0

    async def call(self, action, arguments):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RateLimitError("平台限流（写操作）：操作过于频繁，请稍候再试")
        return {"feed_id": f"F{self.calls}", "share_url": "https://x"}


@pytest.mark.asyncio
async def test_publish_switches_account_on_rate_limit(tmp_path):
    """撞限流 ⇒ `account_switched=True` 且**立刻换了号**。

    这是整个功能的核心：退避等待是下策（每撞一次都把恢复时间推远），换号才是上策。
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    before = pool.current().label
    fake = _FakeClient(pool=pool, fail_times=1)
    store = Store(str(tmp_path / "p.db"))
    pub = Publisher(store, fake, PublishGuard(allowed_guilds={"G"},
                                              daily_limit_per_target=99))
    draft = compose("兰香如故", "https://pan.quark.cn/s/1", style="minimal")

    r = await pub.publish("G", "C", draft)
    assert r.rate_limited is True
    assert r.account_switched is True, "多号时撞限流必须标记已换号"

    cooling = [a for a in pool.accounts if pool.is_cooling(a)]
    assert len(cooling) == 1, "撞墙的那个号要进冷却，且只冷却它一个"
    # 下一次发帖 rotate 出来的必须是**没在冷却**的号
    assert not pool.is_cooling(pool.rotate()), "换到的号必须是可用的"


@pytest.mark.asyncio
async def test_publish_without_pool_never_switches(tmp_path):
    """**单号时行为必须逐字不变** —— 不换号、不冷却、不标记。

    这是"加功能不能改坏老部署"的护栏：老部署没有 account_pool，
    下面三行任何一条变了都是回归。
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    fake = _FakeClient(pool=None, fail_times=1)     # account_pool = None
    store = Store(str(tmp_path / "p.db"))
    pub = Publisher(store, fake, PublishGuard(allowed_guilds={"G"},
                                              daily_limit_per_target=99))
    draft = compose("兰香如故", "https://pan.quark.cn/s/2", style="minimal")

    r = await pub.publish("G", "C", draft)
    assert r.rate_limited is True
    assert r.account_switched is False, "单号时不该出现换号标记"


@pytest.mark.asyncio
async def test_success_after_switch_clears_cooldown(tmp_path):
    """换号后发成功 ⇒ 那个号解除冷却（别白白压着一个能用的号）。"""
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    fake = _FakeClient(pool=pool, fail_times=1)
    store = Store(str(tmp_path / "p.db"))
    pub = Publisher(store, fake, PublishGuard(allowed_guilds={"G"},
                                              daily_limit_per_target=99))

    await pub.publish("G", "C", compose("甲资源", "https://pan.quark.cn/s/1"))
    assert len(pool.available()) < len(pool)

    r2 = await pub.publish("G", "C2", compose("乙资源", "https://pan.quark.cn/s/2"))
    assert r2.ok is True
    assert not pool.is_cooling(pool.current()), "发成功的号不该还在冷却"


# ---------------------------------------------------------------------------
# 换号重试：当前号进不了这个频道 ⇒ 换下一个号，而不是整轮放弃目标
# ---------------------------------------------------------------------------

class _JoinedAwareClient(BaseChannelClient):
    """按**当前号**决定它在不在频道里 —— 复刻真实约束。

    ⚠️ 必须按号区分：这正是 2026-10-16 实测到的情形 ——
    「频道成员人数已达上限」的频道里**只有老号在**，新号永远加不进去。
    """

    name = "joined-aware"

    def __init__(self, pool, joined_by_label: dict[str, set[str]]) -> None:
        self.account_pool = pool
        self.joined = joined_by_label
        self.publish_calls = 0
        self.probes = 0

    def _cur(self) -> set[str]:
        return self.joined.get(self.account_pool.current().label, set())

    async def call(self, action, arguments):
        if action == "get-my-join-guild-info":
            self.probes += 1
            return {"msgRspSortGuilds": [{"uint64GuildId": g} for g in self._cur()]}
        self.publish_calls += 1
        if str(arguments.get("guild_id")) in self._cur():
            return {"feed_id": f"F{self.publish_calls}", "share_url": "https://x"}
        raise ChannelError("当前暂无权限")


@pytest.mark.asyncio
async def test_publish_retries_with_another_account_when_not_joined(tmp_path):
    """★ 当前号没入群 ⇒ **换号重试**，不能整轮放弃这个目标。

    实测（2026-10-16）：满员频道只有老号在里面，新号永远加不进 ——
    不换号意味着"轮到新号时这个目标本轮必然发空"，而调用方会把它当成
    "这个目标不可发"直接跳过。
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    labels = [a.label for a in pool.accounts]
    # ⚠️ 顺序有讲究：`publish()` 会先 `rotate()` 再发，而 `rotate()` 从 cursor=0
    #    推进到 1 ⇒ **第一发用的是 accounts[1]**。所以把"不在群里"的那个放在 1 号位，
    #    才能真的测到"换号"这一步。
    fake = _JoinedAwareClient(pool, {labels[0]: {"G"}, labels[1]: set()})
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        r = await pub.publish("G", "C", compose("某资源", "https://pan.quark.cn/s/1"))

        assert r.ok is True, "换了号之后应该发成功"
        assert fake.publish_calls == 2, "第一个号不行 → 换第二个号重试"
        assert r.blocked is False
        assert not store.is_blocked("G", "C")
        assert r.account == labels[0], "要记下**实际是哪个号发出去的**"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_publish_gives_up_without_blocking_when_no_account_joined(tmp_path):
    """所有号都不在频道里 ⇒ 放弃这个目标，但**绝不拉黑版块**。"""
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    fake = _JoinedAwareClient(pool, {a.label: set() for a in pool.accounts})
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        r = await pub.publish("G", "C", compose("某资源", "https://pan.quark.cn/s/1"))

        assert r.ok is False
        assert r.account_not_joined is True
        assert r.blocked is False
        assert fake.publish_calls == 2, "两个号各试一次"
        assert not store.is_blocked("G", "C"), "★ 版块是好的，不能拉黑"
    finally:
        store.close()


# ---------- 「账号被封禁」= 号×版块，换号重试（2026-10-18）----------

class _BanAwareClient(BaseChannelClient):
    """按号判封禁：`banned` 里的号发帖就抛「账号被封禁，无法发帖」。"""

    name = "ban-aware"

    def __init__(self, pool, banned_labels: set[str]) -> None:
        self.account_pool = pool
        self.banned_labels = banned_labels
        self.publish_calls = 0
        self.used: list[str] = []

    async def call(self, action, arguments):
        who = self.account_pool.current().label if self.account_pool else ""
        self.used.append(who)
        self.publish_calls += 1
        if who in self.banned_labels:
            raise ChannelError("账号被封禁，无法发帖")
        return {"feed_id": f"F{self.publish_calls}", "share_url": "https://x"}


@pytest.mark.asyncio
async def test_publish_switches_account_when_banned(tmp_path):
    """★ 一个号在这个版块被封 ⇒ **换号重发同一条**，不换素材、不拉黑。

    2026-10-18 定案：封禁是「号×版块」的事（同一目标连换 3 个素材仍连封 3 次；
    另一目标"换素材后成功"其实是轮换把号换掉了）。所以正确的动作是换号。
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    first_label = pool.rotate().label          # publish 里第一次也是先 rotate
    pool.rotate()                              # 转回去，保持起点一致
    fake = _BanAwareClient(pool, {first_label})
    notices: list[str] = []
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99),
                        log=notices.append)
        r = await pub.publish("G", "C", compose("某资源", "https://pan.quark.cn/s/1"))

        assert r.ok is True, "第二个号是好的 ⇒ 必须发出去"
        assert r.banned is False, "救回来了就不算封禁失败"
        assert fake.publish_calls == 2, "被封的那个号 + 换上的那个号，各一次"
        assert r.account == fake.used[-1], "记下来的号要是真正发出去的那个"
        assert not store.is_blocked("G", "C"), "★ 版块是好的，绝不能拉黑"
        assert any("被封禁" in n and first_label in n for n in notices), \
            "日志要写清是哪个号被封、正在换号"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_publish_marks_banned_when_no_account_escapes(tmp_path):
    """所有号都封 ⇒ `banned=True`、**不拉黑**、错误文案自解释。"""
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    fake = _BanAwareClient(pool, {a.label for a in pool.accounts})
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        r = await pub.publish("G", "C", compose("某资源", "https://pan.quark.cn/s/1"))

        assert r.ok is False
        assert r.banned is True
        assert r.blocked is False, "封禁不是版块不可发"
        assert fake.publish_calls == len(pool.accounts), "每个号各试一次"
        assert "未拉黑" in r.error
        assert not store.is_blocked("G", "C")
    finally:
        store.close()


@pytest.mark.asyncio
async def test_publish_single_account_banned_keeps_old_behaviour(tmp_path):
    """单号（没有号池）时封禁 ⇒ 一次调用即返回，只是多了 `banned` 标记。

    单号部署的调用次数必须与加这个功能之前逐字一致 —— 没号可换，重试是空转。
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    fake = _BanAwareClient(None, {""})
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        r = await pub.publish("G", "C", compose("某资源", "https://pan.quark.cn/s/1"))

        assert r.ok is False and r.banned is True
        assert fake.publish_calls == 1, "单号没有换号的余地，不许重试"
        assert r.account == ""
        assert not store.is_blocked("G", "C")
    finally:
        store.close()



# ---------- 「账号被冻结」= 号的全局状态，冷却 + 换号（2026-10-20）----------

class _FrozenAwareClient(BaseChannelClient):
    """按号判冻结：`frozen_labels` 里的号发帖就抛「账号被冻结，无法发帖」。

    ⚠️ 与 `_BanAwareClient`（「封禁」= 号×版块）刻意分开：
    冻结是号的全局状态，处理动作多一步 —— 光换号不够，还得把这个号冷却掉。
    """

    name = "frozen-aware"

    def __init__(self, pool, frozen_labels: set[str]) -> None:
        self.account_pool = pool
        self.frozen_labels = frozen_labels
        self.publish_calls = 0
        self.used: list[str] = []

    async def call(self, action, arguments):
        who = self.account_pool.current().label if self.account_pool else ""
        self.used.append(who)
        self.publish_calls += 1
        if who in self.frozen_labels:
            raise ChannelError("账号被冻结，无法发帖")
        return {"feed_id": f"F{self.publish_calls}", "share_url": "https://x"}


@pytest.mark.asyncio
async def test_publish_cools_frozen_account_so_later_targets_skip_it(tmp_path):
    """★ 冻结的号必须**被冷却掉**，否则每个目标都要先撞它一次、白烧一条素材。

    2026-10-20 的实况：主号被冻结后，10 个目标每个都先撞一次主号 ⇒
    一条素材被吃掉 ⇒ 10 条素材池只撑得住 5 个目标（连续 6 轮 5/10）。
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    first_label = pool.rotate().label          # publish 里第一次也是先 rotate
    pool.rotate()                              # 转回去，保持起点一致
    fake = _FrozenAwareClient(pool, {first_label})
    notices: list[str] = []
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99),
                        log=notices.append)
        draft = compose("某资源", "https://pan.quark.cn/s/1")

        r1 = await pub.publish("G", "C1", draft)
        assert r1.ok is True, "另一个号是好的 ⇒ 必须发出去"
        assert r1.frozen is False, "救回来了就不算冻结失败"
        assert fake.publish_calls == 2, "冻结的那个号 + 换上的那个号，各一次"
        assert not store.is_blocked("G", "C1"), "★ 版块是好的，绝不能拉黑"

        frozen_acc = next(a for a in pool.accounts if a.label == first_label)
        assert pool.is_cooling(frozen_acc), "★ 冻结的号必须被冷却，不能下一轮又挑到它"
        assert any("冻结" in n and first_label in n for n in notices), \
            "日志要写清是哪个号被冻结、正在冷却并换号"

        # 关键：下一个目标**只调用一次** —— 冻结的号已被冷却，不会再被挑出来白撞
        before = fake.publish_calls
        r2 = await pub.publish("G", "C2", draft)
        assert r2.ok is True
        assert fake.publish_calls - before == 1, \
            "★ 冻结号已冷却 ⇒ 第二个目标不许再撞它一次（那等于白烧一条素材）"
        assert fake.used[-1] != first_label
    finally:
        store.close()


@pytest.mark.asyncio
async def test_publish_reports_frozen_when_every_account_is_frozen(tmp_path):
    """所有号都冻结 ⇒ `frozen=True`、**不拉黑**、错误文案自解释。"""
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    pool = _two_account_pool(tmp_path)
    fake = _FrozenAwareClient(pool, {a.label for a in pool.accounts})
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        r = await pub.publish("G", "C", compose("某资源", "https://pan.quark.cn/s/1"))

        assert r.ok is False
        assert r.frozen is True
        assert r.banned is False, "冻结不是封禁 —— 别混进 banned 里"
        assert r.account_not_joined is False
        assert "未拉黑" in r.error
        assert not store.is_blocked("G", "C")
    finally:
        store.close()


@pytest.mark.asyncio
async def test_publish_single_account_frozen_never_cools_down(tmp_path):
    """单号（没有号池）冻结 ⇒ 一次调用即返回，且**不会**冷却那个号。

    ⚠️ 单号场景压住它等于完全停发 —— 比"偶尔撞一次冻结"更差。
    这条纪律与 `mark_limited` 一致（见 qq_accounts 模块文档）。
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher
    from qqdrive.store.repository import Store

    fake = _FrozenAwareClient(None, {""})
    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        r = await pub.publish("G", "C", compose("某资源", "https://pan.quark.cn/s/1"))

        assert r.ok is False and r.frozen is True
        assert fake.publish_calls == 1, "单号没有换号的余地，不许重试"
        assert r.account == ""
        assert not store.is_blocked("G", "C")
    finally:
        store.close()

# ---------- 「在多个不同版块被封」= 号的问题，冷掉它（2026-10-25）----------

def test_board_bans_cool_the_account_after_threshold(tmp_path):
    """★ 同一个号在 **5 个不同版块** 被封 ⇒ 判定是号的问题，把它冷却掉。

    单次封禁是「号 × 版块」（那个版块不许它发），不该动号本身；
    但 2026-10-25 实测三号在 **16 个不同频道** 全封（其中 8 个是从没发过的
    新频道）—— 那是号被大面积处置了。原来的代码只认「冻结」才冷却，
    于是三号每轮都被轮换出来、每轮撞 20 次，5 天 800+ 次。
    """
    from qqdrive.channels.qq_accounts import BOARD_BANS_TO_COOL

    pool = _two_account_pool(tmp_path)
    acc = pool.current()
    for i in range(BOARD_BANS_TO_COOL - 1):
        assert pool.mark_board_banned(f"G{i}", "账号被封禁，无法发帖") is False
    assert not pool.is_cooling(acc), "还没到阈值，不许冷"
    assert pool.mark_board_banned("G-last", "账号被封禁，无法发帖") is True
    assert pool.is_cooling(acc), "★ 到阈值必须冷却"


def test_board_ban_counts_distinct_guilds_only(tmp_path):
    """同一个版块反复被封**只算一次** —— 否则在一个版块撞几下就被误冷却。"""
    pool = _two_account_pool(tmp_path)
    acc = pool.current()
    for _ in range(20):
        assert pool.mark_board_banned("SAME_GUILD", "账号被封禁，无法发帖") is False
    assert not pool.is_cooling(acc)


def test_board_ban_never_cools_a_single_account(tmp_path):
    """单号时绝不冷却 —— 压住它等于完全停发，比偶尔撞一次更差。"""
    from qqdrive.channels.qq_accounts import QQAccount, QQAccountPool

    # ⚠️ 不能用 `load()`：只有 1 个号时它返回 None（不启用轮换）。
    #    这条要钉的是"即使强行构造出单号池，也不该冷却"。
    pool = QQAccountPool(accounts=[QQAccount(label="唯一", token="tok-x")],
                         state_path=tmp_path / "one.state.json")
    for i in range(10):
        assert pool.mark_board_banned(f"G{i}", "封") is False
    assert not pool.is_cooling(pool.accounts[0])


def test_clear_board_bans_resets_the_ledger(tmp_path):
    """号恢复后要能清账，否则旧账会一直压着它（到阈值就冷）。"""
    from qqdrive.channels.qq_accounts import BOARD_BANS_TO_COOL

    pool = _two_account_pool(tmp_path)
    for i in range(BOARD_BANS_TO_COOL):
        pool.mark_board_banned(f"G{i}", "封")
    pool.clear_board_bans()
    acc = next(a for a in pool.accounts if not pool.is_cooling(a))
    # 清账后重新累计，不该一进来就到阈值
    assert pool.mark_board_banned("G-new", "封") is False
