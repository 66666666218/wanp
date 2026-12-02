"""运营台「补入频道」（`qqdrive.webui.join`）的回归测试。

钉三类事，都是**静默搞坏**的那种：

  ① `msgRspSortGuilds` 缺键 ≠ 空列表。缺键当成"一个都没加"，就会把整个投放池
     当缺口重加一遍 —— 那是烧额度 + 撞风控的连锁反应，界面上还看不出异常。
  ② 加入成功必须落 `join_source='self'`。漏了的话下一轮 `sync_joined` 会把它
     判成"仅在某号列表里看到"，然后从投放池踢出去 —— 白加一遍。
  ③ 补入频道和跑一轮不能同时跑（都打 QQ、都写库）。

另外钉住「失败要停」的口径：满员等永久原因跳过继续，其它原因立刻停 ——
不做"重试到成功为止"，那正是把风控撞出来的方式。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from qqdrive.core.config import load_config
from qqdrive.models.entities import Channel
from qqdrive.store.repository import Store
from qqdrive.webui import join as J


# ---------- 夹具 ----------

@pytest.fixture()
def env(tmp_path, monkeypatch):
    """DB / 白名单 / 号池全指到 tmp —— 绝不碰真数据、绝不联网。"""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("PUBLISH_ALLOWED_GUILDS", "g1,g2")
    monkeypatch.setenv("PUBLISH_TRUST_JOINED", "1")

    tok = tmp_path / "token1"
    tok.write_text("TOKEN=secrettok-xyz\n", encoding="utf-8")
    acc = tmp_path / "qq_accounts.json"
    acc.write_text(json.dumps({"accounts": [
        {"label": "主号", "token_file": str(tok), "enabled": True},
        {"label": "二号", "token_file": str(tmp_path / "missing"), "enabled": True},
        {"label": "三号", "token_file": str(tok), "enabled": False},
    ]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("QQ_ACCOUNTS_FILE", str(acc))
    return tmp_path


@pytest.fixture()
def fast(monkeypatch):
    """把 25 秒的间隔压到 10ms（只改夹取上下界，脚本逻辑一字不动）。"""
    monkeypatch.setattr(J, "GAP_MIN", 0.01)
    monkeypatch.setattr(J, "GAP_MAX", 0.01)


def _patch_client(monkeypatch, *, joined=(), fail=None, gate=None):
    """把 `MCPClient` 换成假的，返回可观察的 state。"""
    state = {"joined": set(joined), "calls": [], "gate": gate}

    class Fake:
        def __init__(self, cfg, provider):
            pass

        async def call_as(self, token, action, args):
            state["calls"].append((action, dict(args)))
            if action == "get-my-join-guild-info":
                return {"msgRspSortGuilds": [
                    {"uint64GuildId": g} for g in sorted(state["joined"])]}
            gid = str(args.get("guild_id"))
            if state["gate"] is not None:
                await asyncio.to_thread(state["gate"].wait, 5)
            exc = (fail or {}).get(gid)
            if exc is not None:
                raise exc
            state["joined"].add(gid)
            return {}

        async def aclose(self):
            pass

    monkeypatch.setattr("qqdrive.channels.mcp_client.MCPClient", Fake)
    return state


def _store() -> Store:
    return Store(load_config().store.db_path)


def _wait_done(runner, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = runner.status(-1)
        if not st["running"]:
            return st
        time.sleep(0.02)
    raise AssertionError(f"补入频道没有在 {timeout}s 内结束：{runner.status(0)}")


def _wait_until(fn, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if fn():
            return True
        time.sleep(0.01)
    return False


# ---------- 口径：投放池 ----------

def test_pool_of_is_the_three_way_union(env):
    """白名单 ∪ 台账 state=ok ∪ 已加入（来源不是 sync）。"""
    s = _store()
    s.mark_target_ok("g5", "c5")                                   # 台账
    s.upsert_channel(Channel(guild_id="g1", joined=True), join_source="self")
    s.upsert_channel(Channel(guild_id="g9", joined=True), join_source="sync")
    s.close()

    assert J.pool_of(load_config()) == {"g1", "g2", "g5"}


def test_pool_of_drops_joined_when_trust_joined_off(env, monkeypatch):
    """关掉「加入即授权」时只剩白名单 ∪ 台账 —— 与护栏保持一致。"""
    monkeypatch.setenv("PUBLISH_TRUST_JOINED", "0")
    s = _store()
    s.upsert_channel(Channel(guild_id="g1", joined=True), join_source="self")
    s.close()

    assert J.pool_of(load_config()) == {"g1", "g2"}


# ---------- 号池取 token ----------

def test_account_token_ok(env):
    assert J.account_token("主号") == "secrettok-xyz"


@pytest.mark.parametrize("label,expect", [
    ("不存在的号", "号池里没有"),
    ("三号", "已停用"),
    ("二号", "token 取不到"),
])
def test_account_token_errors_are_readable(env, label, expect):
    with pytest.raises(J.JoinError) as ei:
        J.account_token(label)
    assert expect in str(ei.value)


def test_account_token_missing_file(env, monkeypatch, tmp_path):
    monkeypatch.setenv("QQ_ACCOUNTS_FILE", str(tmp_path / "nope.json"))
    with pytest.raises(J.JoinError) as ei:
        J.account_token("主号")
    assert "找不到号池文件" in str(ei.value)


# ---------- 「查不出来」≠「一个都没加」 ----------

def test_joined_of_missing_key_raises():
    class C:
        async def call_as(self, token, action, args):
            return {}

    with pytest.raises(RuntimeError):
        asyncio.run(J._joined_of(C(), "t"))


def test_joined_of_empty_list_is_a_trusted_answer():
    class C:
        async def call_as(self, token, action, args):
            return {"msgRspSortGuilds": []}

    assert asyncio.run(J._joined_of(C(), "t")) == set()


def test_joined_of_ignores_entries_without_id():
    class C:
        async def call_as(self, token, action, args):
            return {"msgRspSortGuilds": [{"uint64GuildId": "1"}, {"uint64GuildId": ""}, {}]}

    assert asyncio.run(J._joined_of(C(), "t")) == {"1"}


# ---------- 缺口预览 ----------

def test_plan_reports_gap(env, monkeypatch):
    _patch_client(monkeypatch, joined={"g1"})
    d = J.plan("主号")
    assert (d["pool"], d["joined"], d["todo"]) == (2, 1, 1)
    assert d["label"] == "主号"
    assert len(d["sample"]) == 1


def test_plan_raises_join_error_when_list_unavailable(env, monkeypatch):
    class Broken:
        def __init__(self, cfg, provider):
            pass

        async def call_as(self, token, action, args):
            raise RuntimeError("网络炸了")

        async def aclose(self):
            pass

    monkeypatch.setattr("qqdrive.channels.mcp_client.MCPClient", Broken)
    with pytest.raises(J.JoinError) as ei:
        J.plan("主号")
    assert "查不到该号的频道列表" in str(ei.value)


# ---------- 真跑 ----------

def test_run_joins_gaps_and_records_self_source(env, fast, monkeypatch):
    s = _store()
    s.mark_target_ok("g5", "c5")          # g5 只在台账里，channel 表里**没有**这一行
    s.close()
    state = _patch_client(monkeypatch, joined={"g1"})

    r = J.JoinRunner()
    ok, msg = r.start("主号", gap=0.01)
    assert ok, msg
    st = _wait_done(r)

    assert st["plan"]["pool"] == 3          # g1,g2 白名单 + g5 台账
    assert st["counters"]["ok"] == 2
    assert st["counters"]["failed"] == 0
    assert state["joined"] == {"g1", "g2", "g5"}

    s2 = _store()
    try:
        # ⚠️ g5 原先不在 channel 表里：必须建行 + 落 self，否则下一轮 sync 会踢掉它
        row = s2._conn.execute(  # noqa: SLF001
            "SELECT joined, join_source FROM channel WHERE guild_id='g5'").fetchone()
        assert row is not None and row[0] == 1 and row[1] == "self"
        g2 = s2._conn.execute(  # noqa: SLF001
            "SELECT joined, join_source FROM channel WHERE guild_id='g2'").fetchone()
        assert g2 is not None and g2[0] == 1 and g2[1] == "self"
    finally:
        s2.close()


def test_run_says_already_covered(env, fast, monkeypatch):
    _patch_client(monkeypatch, joined={"g1", "g2"})
    r = J.JoinRunner()
    ok, msg = r.start("主号", gap=0.01)
    assert ok, msg
    st = _wait_done(r)
    assert any("已全覆盖" in ln for ln in st["lines"])
    assert st["counters"]["total"] == 0


def test_run_stops_immediately_on_non_permanent_error(env, fast, monkeypatch):
    s = _store()
    s.mark_target_ok("g5", "c5")
    s.close()
    _patch_client(monkeypatch, joined={"g1"},
                  fail={"g2": RuntimeError("something odd")})

    r = J.JoinRunner()
    assert r.start("主号", gap=0.01)[0]
    st = _wait_done(r)

    assert st["counters"]["failed"] == 1
    assert st["counters"]["ok"] == 0
    assert st["counters"]["done"] == 1     # 立刻停：后面的 g5 没再试
    assert any("非永久原因" in ln for ln in st["lines"])


def test_run_skips_permanent_error_and_continues(env, fast, monkeypatch):
    s = _store()
    s.mark_target_ok("g5", "c5")
    s.close()
    _patch_client(monkeypatch, joined={"g1"},
                  fail={"g2": RuntimeError("频道成员人数已达上限")})

    r = J.JoinRunner()
    assert r.start("主号", gap=0.01)[0]
    st = _wait_done(r)

    assert st["counters"]["skipped"] == 1
    assert st["counters"]["ok"] == 1        # g5 补上了
    assert st["error"] == ""

    s2 = _store()
    try:
        err = s2._conn.execute(  # noqa: SLF001
            "SELECT join_error FROM channel WHERE guild_id='g2'").fetchone()
        assert "上限" in (err[0] or "")
    finally:
        s2.close()


def test_cancel_stops_after_current_item(env, monkeypatch):
    """点「停止」后不再开新的（正在等的那个间隔会被立刻打断，不会干等）。"""
    s = _store()
    s.mark_target_ok("g5", "c5")
    s.close()
    _patch_client(monkeypatch, joined={"g1"})

    r = J.JoinRunner()
    assert r.start("主号", gap=0.6)[0]      # 间隔够长，来得及在中途点停止
    assert _wait_until(lambda: r.status(-1)["counters"]["done"] >= 1)
    assert r.cancel() is True
    st = _wait_done(r, timeout=5)

    assert st["counters"]["done"] < st["counters"]["total"]
    assert any("已停止" in ln for ln in st["lines"])


def test_cancel_when_idle_returns_false(env):
    assert J.JoinRunner().cancel() is False


def test_start_rejects_second_run(env, fast, monkeypatch):
    """同一时刻只允许补一个号：第二次直接拒，而不是排队。"""
    s = _store()
    s.mark_target_ok("g5", "c5")
    s.close()
    gate = threading.Event()
    _patch_client(monkeypatch, joined={"g1"}, gate=gate)

    r = J.JoinRunner()
    assert r.start("主号", gap=0.01)[0]
    ok, msg = r.start("主号", gap=0.01)
    assert ok is False and "补" in msg
    gate.set()
    _wait_done(r)


def test_start_rejects_unknown_account(env):
    r = J.JoinRunner()
    ok, msg = r.start("不存在", gap=0.01)
    assert ok is False and "号池里没有" in msg


def test_start_clamps_gap(env, fast, monkeypatch):
    """间隔有上下界：太急（<5s）和没意义（>120s）都会被夹住。"""
    _patch_client(monkeypatch, joined={"g1", "g2"})
    monkeypatch.setattr(J, "GAP_MIN", 5.0)
    monkeypatch.setattr(J, "GAP_MAX", 120.0)
    r = J.JoinRunner()
    assert r.start("主号", gap=0.1)[0]
    st = _wait_done(r)
    assert st["opts"]["gap"] == 5.0


# ---------- 状态续读 ----------

def test_status_since_returns_only_new_lines(env, fast, monkeypatch):
    _patch_client(monkeypatch, joined={"g1"})
    r = J.JoinRunner()
    assert r.start("主号", gap=0.01)[0]
    st = _wait_done(r)
    n = st["next"]
    assert n > 0 and len(st["lines"]) == n
    assert r.status(n)["lines"] == []
    assert len(r.status(0)["lines"]) == n


def test_status_never_leaks_token(env, fast, monkeypatch):
    _patch_client(monkeypatch, joined={"g1"})
    r = J.JoinRunner()
    assert r.start("主号", gap=0.01)[0]
    st = _wait_done(r)
    blob = json.dumps(st, ensure_ascii=False)
    assert "secrettok-xyz" not in blob       # token 内容不许出现在给页面的数据里


# ---------- 与「跑一轮」互斥 ----------

def test_server_guards_track_both_runners(monkeypatch):
    from qqdrive.webui import server

    monkeypatch.setattr(server._JOIN, "running", lambda: True)
    monkeypatch.setattr(server._RUNNER, "running", lambda: False)
    assert server._join_busy() is True
    assert server._round_busy() is False

    monkeypatch.setattr(server._JOIN, "running", lambda: False)
    monkeypatch.setattr(server._RUNNER, "running", lambda: True)
    assert server._join_busy() is False
    assert server._round_busy() is True
