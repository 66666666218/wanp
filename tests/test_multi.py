"""多网盘 × 多账号聚合取材的测试。

钉住四条（每条对应一个真实会踩的坑）：
1. **两层轮转** —— 不能"先用光一个号"，否则同一天里反复写同一个号（撞限流）；
2. **坏号要换下一个**而不是放弃整批；
3. **坏号要通知账号池**（冷却），否则它会一直占着轮换位；
4. **没配账号时仍留一个组合** —— 让它报"未配置 cookie"，而不是静默变成"没素材"。
"""

from __future__ import annotations

import json

import pytest

from qqdrive.services import multi
from qqdrive.services.accounts import Account, AccountRegistry, AccountRotator
from qqdrive.services.source import Resource


class _FakeSource:
    """假的素材源：记录被问了几次、返回什么，或按设定抛错。"""

    def __init__(self, pan: str, cookie: str, results: list[Resource] | None = None,
                 raises: str = "") -> None:
        self.pan = pan
        self.cookie = cookie
        self.results = results or []
        self.raises = raises
        self.calls: list[int] = []

    def pool(self, need, *, log=None, skip_keys=None, skip_dedupe=None):
        self.calls.append(need)
        if self.raises:
            raise RuntimeError(self.raises)
        return self.results[:need]


def _res(name: str) -> Resource:
    return Resource(name, f"https://pan.x/s/{name}", "abcd", (), "", "", origin=name)


@pytest.fixture()
def fake_make(monkeypatch):
    """接管 make_source，返回可控的假源。"""
    made: list[_FakeSource] = []
    plan: dict[str, _FakeSource] = {}

    def _make(pan, cfg, store_path, *, allow_adult=False, own_dir="",
              own_exclude=(), cookie="", exclude_guild=""):
        src = plan.get(f"{pan}|{cookie}") or _FakeSource(pan, cookie)
        src.pan = pan
        src.cookie = cookie
        made.append(src)
        return src

    monkeypatch.setattr(multi, "make_source", _make)
    return made, plan


def _combos(*specs: tuple[str, str, str]) -> list[multi.Combo]:
    return [multi.Combo(pan=p, label=l, cookie=c) for p, l, c in specs]


# --- build_combos ---

def test_build_combos_flattens_platforms_and_accounts() -> None:
    reg = AccountRegistry.load("nope.json", env_fallback=False)
    reg._data["quark"] = [Account("quark", "q1", "ck-1"), Account("quark", "q2", "ck-2")]
    reg._data["baidu"] = [Account("baidu", "b1", "BDUSS=x")]
    combos = multi.build_combos(["quark-own", "baidu-own"], reg)
    assert [(c.pan, c.label) for c in combos] == [
        ("quark-own", "q1"), ("quark-own", "q2"), ("baidu-own", "b1")]


def test_build_combos_keeps_credentialless_combo() -> None:
    """没配账号也要留一个组合 —— 让它报"未配置 cookie"，而不是静默消失。"""
    reg = AccountRegistry.load("nope.json", env_fallback=False)
    combos = multi.build_combos(["baidu-own"], reg)
    assert [(c.pan, c.cookie) for c in combos] == [("baidu-own", "")]


def test_build_combos_packs_extra_as_json() -> None:
    """迅雷的凭据不是 cookie，是三件套 —— 要塞成 JSON 交给 Source 解析。"""
    reg = AccountRegistry.load("nope.json", env_fallback=False)
    reg._data["xunlei"] = [Account("xunlei", "x1", "",
                                   extra={"refresh_token": "rt", "client_id": "ci"})]
    combos = multi.build_combos(["xunlei"], reg)
    assert json.loads(combos[0].cookie)["refresh_token"] == "rt"


# --- MultiSource ---

def test_multi_round_robins_instead_of_draining_one(fake_make) -> None:
    """每个号先取一小份再转下一圈 —— 不能把第一个号取满。"""
    made, plan = fake_make
    plan["quark-own|ck-1"] = _FakeSource("quark-own", "ck-1",
                                         [_res("A1"), _res("A2"), _res("A3")])
    plan["quark-own|ck-2"] = _FakeSource("quark-own", "ck-2",
                                         [_res("B1"), _res("B2"), _res("B3")])
    src = multi.MultiSource(combos=_combos(("quark-own", "q1", "ck-1"),
                                           ("quark-own", "q2", "ck-2")))
    out = src.pool(6)
    asked = {s.cookie: sum(s.calls) for s in made}
    assert asked.get("ck-1", 0) > 0 and asked.get("ck-2", 0) > 0, "两个号都该被用到"
    assert len(out) > 0


def test_multi_spreads_quota_five_per_pan(monkeypatch) -> None:
    """need=15 / 3 个盘 ⇒ 每个盘各取 5。

    2026-10-18 改：上限原来是 3 ⇒ 一轮只能凑 **9 条**（3 盘 × 3），
    而每轮目标是 10 个 ⇒ 第 10 个目标永远没有素材、替补也补不上
    （15:00 那轮实测：备选池 9 条 / 目标 10 个 / 成功 9）。
    """
    asked: dict[str, list[int]] = {}

    class _Src:
        """每次调用都给**新**素材（真源就是这样，重复的会被跨盘去重掉）。

        ⚠️ 名字不能带 latin 编号：`dedupe_key("ck-1-0")` 归一化后就是 `"0"`，
        三个盘的素材会全被去重掉一行（第一版测试就是这么写错的）。
        """

        def __init__(self, ck: str) -> None:
            self.ck, self.i = ck, 0
            self.tag = {"ck-1": "甲", "ck-2": "乙", "ck-3": "丙"}[ck]
            asked[ck] = []

        def pool(self, need, *, log=None, skip_keys=None, skip_dedupe=None):
            asked[self.ck].append(need)
            out = [_res(f"{self.tag}{j}") for j in range(self.i, min(self.i + need, 10))]
            self.i += len(out)
            return out

    monkeypatch.setattr(multi, "make_source",
                        lambda pan, cfg, sp, *, cookie="", **kw: _Src(cookie))
    src = multi.MultiSource(combos=_combos(("quark-own", "a", "ck-1"),
                                           ("quark-own", "b", "ck-2"),
                                           ("quark-own", "c", "ck-3")))

    out = src.pool(15)

    assert len(out) == 15, "15 条要一次铺满，不用转第二圈"
    assert all(v[0] == 5 for v in asked.values()), "三个盘各取 5，别让单号取满"


def test_multi_skips_broken_account_and_continues(fake_make) -> None:
    """一个号炸了 → 换下一个，**不是放弃整批**。"""
    made, plan = fake_make
    plan["quark-own|bad"] = _FakeSource("quark-own", "bad", raises="登录态失效")
    plan["quark-own|good"] = _FakeSource("quark-own", "good", [_res("OK1")])
    src = multi.MultiSource(combos=_combos(("quark-own", "bad", "bad"),
                                           ("quark-own", "good", "good")))
    out = src.pool(2)
    assert [r.name for r in out] == ["OK1"]


def test_multi_reports_failures_to_rotator(fake_make, tmp_path) -> None:
    """坏号必须告诉账号池（冷却），否则它会一直占着轮换位。"""
    made, plan = fake_make
    plan["quark-own|bad"] = _FakeSource("quark-own", "bad", raises="boom")
    reg = AccountRegistry.load("nope.json", env_fallback=False)
    reg._data["quark"] = [Account("quark", "bad", "bad")]
    rot = AccountRotator.load(reg, tmp_path / "st.json")
    src = multi.MultiSource(combos=_combos(("quark-own", "bad", "bad")), rotator=rot)
    src.pool(1)
    assert rot.status()[0]["fails"] >= 1, "失败要记进账号池"


def test_multi_marks_success(fake_make, tmp_path) -> None:
    made, plan = fake_make
    plan["quark-own|ok"] = _FakeSource("quark-own", "ok", [_res("X")])
    reg = AccountRegistry.load("nope.json", env_fallback=False)
    reg._data["quark"] = [Account("quark", "ok", "ok")]
    rot = AccountRotator.load(reg, tmp_path / "st.json")
    rot.mark_fail(Account("quark", "ok", "ok"), "限流")
    src = multi.MultiSource(combos=_combos(("quark-own", "ok", "ok")), rotator=rot)
    src.pool(1)
    assert rot.status()[0]["fails"] == 0, "成功一次要清零失败计数"


def test_multi_dedupes_names_across_accounts(fake_make) -> None:
    """不同号的盘里可能有同名资源 —— 跨账号也要去重。"""
    made, plan = fake_make
    plan["quark-own|a"] = _FakeSource("quark-own", "a", [_res("同名"), _res("A2")])
    plan["quark-own|b"] = _FakeSource("quark-own", "b", [_res("同名"), _res("B2")])
    src = multi.MultiSource(combos=_combos(("quark-own", "a", "a"),
                                           ("quark-own", "b", "b")))
    names = [r.name for r in src.pool(4)]
    assert len(names) == len(set(names)), names


def test_multi_every_combo_gets_a_share(fake_make) -> None:
    """钉住「三个盘都要发出去」—— 每轮量小于组合数时，排在后面的盘不能被饿死。

    ⚠️ 这是需求方口径「百度里的、迅雷里的也都发出去」的机器化表述。
    实测 `DAILY_ROLLOUT_TARGETS=5 / PER=1` ⇒ `need=5`，三个组合；
    `per_round` 若拍成常数 3，第一圈就被 夸克(3) + 百度(2) 吃满，
    **迅雷一次都轮不到**。所以每份的大小必须按组合数摊。
    """
    made, plan = fake_make
    # ⚠️ 名字别用 `-1` / `-2` 结尾：`resource_key` 会剥掉数字，两个就变成同键、
    #    被判成重复，凑不满 need（写测试时踩过）。
    for pan, ck in (("quark-own", "ck-q"), ("baidu-own", "ck-b"), ("xunlei", "ck-x")):
        plan[f"{pan}|{ck}"] = _FakeSource(pan, ck, [_res(f"{pan}甲"), _res(f"{pan}乙")])
    src = multi.MultiSource(combos=_combos(("quark-own", "q", "ck-q"),
                                           ("baidu-own", "b", "ck-b"),
                                           ("xunlei", "x", "ck-x")))
    out = src.pool(5)
    used = {s.pan for s in made if s.calls}
    assert used == {"quark-own", "baidu-own", "xunlei"}, f"有盘没轮到：{used}"
    assert len(out) == 5


def test_multi_cursor_persists_across_processes(fake_make, tmp_path) -> None:
    """游标必须落盘 —— 计划任务每轮是新进程，只在内存的话每轮都从第一个盘开始。

    ⚠️ 存在账号池那份 state 里，不能另开文件：`AccountRotator._save()`
    写的是**整份** state，两份文件会互相擦掉。
    """
    made, plan = fake_make
    for pan, ck in (("quark-own", "ck-q"), ("baidu-own", "ck-b")):
        plan[f"{pan}|{ck}"] = _FakeSource(pan, ck, [_res(f"{pan}-1")])
    reg = AccountRegistry.load("nope.json", env_fallback=False)
    rot = AccountRotator.load(reg, tmp_path / "st.json")

    first = multi.MultiSource(combos=_combos(("quark-own", "q", "ck-q"),
                                             ("baidu-own", "b", "ck-b")), rotator=rot)
    first.pool(1)
    saved = first.cursor

    # 新进程：重新读状态文件、游标从落盘值恢复
    rot2 = AccountRotator.load(reg, tmp_path / "st.json")
    second = multi.MultiSource(combos=_combos(("quark-own", "q", "ck-q"),
                                              ("baidu-own", "b", "ck-b")), rotator=rot2)
    second.pool(1)
    assert second.cursor != saved, "第二轮应该从下一个盘打头"
    assert rot2.get_marker("multi_cursor") == second.cursor


def test_multi_requires_combos() -> None:
    from qqdrive.services.source import SourceError
    with pytest.raises(SourceError, match="没有可用组合"):
        multi.MultiSource(combos=[]).pool(1)


def test_multi_stops_when_no_account_yields(fake_make) -> None:
    """所有号都取不到时停下，**不要无限转圈**。"""
    made, plan = fake_make
    plan["quark-own|a"] = _FakeSource("quark-own", "a", [])
    src = multi.MultiSource(combos=_combos(("quark-own", "a", "a")))
    assert src.pool(3) == []
