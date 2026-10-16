"""账号池的回归测试。

钉住四条纪律（每条都对应一个真实踩过的坑）：
1. 轮换位置**落盘**，新起进程接着转 —— 否则计划任务每轮都从第一个号开始；
2. 凭据**不进日志**（`repr` 脱敏）；
3. 失败是**冷却**不是永久拉黑，到点自动放回；
4. `.env` 单账号向后兼容（没配 accounts.json 时老部署仍能跑）。
"""

from __future__ import annotations

import json
import time

import pytest

from qqdrive.services.accounts import (
    COOLDOWN_SECONDS, MAX_FAILS, Account, AccountRegistry, AccountRotator, AccountsError,
)


@pytest.fixture()
def reg(tmp_path, monkeypatch):
    monkeypatch.delenv("QUARK_COOKIE", raising=False)
    monkeypatch.delenv("BAIDU_COOKIE", raising=False)
    p = tmp_path / "accounts.json"
    p.write_text(json.dumps({
        "quark": [{"label": "a", "cookie": "ck-aaaaaaaaaaaa"},
                  {"label": "b", "cookie": "ck-bbbbbbbbbbbb"}],
        "baidu": [{"label": "bd", "cookie": "BDUSS=xxxxxxxxxxxx"}],
    }, ensure_ascii=False), encoding="utf-8")
    return AccountRegistry.load(p, env_fallback=False)


def test_load_and_counts(reg):
    assert reg.count("quark") == 2
    assert reg.count("baidu") == 1
    assert reg.count("xunlei") == 0
    assert reg.count() == 3


def test_rotation_round_robin(reg, tmp_path):
    rot = AccountRotator.load(reg, tmp_path / "st.json")
    got = [rot.next("quark").label for _ in range(5)]
    assert got == ["a", "b", "a", "b", "a"]


def test_cursor_persists_across_processes(reg, tmp_path):
    """新起一个 rotator 必须接着转 —— 计划任务是每轮新进程。"""
    st = tmp_path / "st.json"
    r1 = AccountRotator.load(reg, st)
    assert r1.next("quark").label == "a"
    r2 = AccountRotator.load(reg, st)      # 模拟下一个进程
    assert r2.next("quark").label == "b"


def test_credential_never_printed(reg):
    a = reg.accounts("quark")[0]
    text = f"{a!r} {a!s}"
    assert "ck-aaaaaaaaaaaa" not in text
    assert "字符" in text or "…" in text


def test_cooldown_is_temporary_not_permanent(reg, tmp_path):
    """连续失败 MAX_FAILS 次进冷却，但**不是永久拉黑**。"""
    rot = AccountRotator.load(reg, tmp_path / "st.json")
    a = rot.next("quark")
    for _ in range(MAX_FAILS):
        rot.mark_fail(a, "操作过于频繁")
    assert rot.is_cooling(a)
    assert rot.available("quark") == [x for x in reg.accounts("quark") if x.label != a.label]

    # 时间推过冷却期 → 自动回到池子里
    rot._state["cooldown"][rot._key(a)]["until"] = time.time() - 1
    assert not rot.is_cooling(a)
    assert len(rot.available("quark")) == 2


def test_mark_ok_clears_cooldown(reg, tmp_path):
    rot = AccountRotator.load(reg, tmp_path / "st.json")
    a = rot.next("quark")
    for _ in range(MAX_FAILS):
        rot.mark_fail(a, "限流")
    assert rot.is_cooling(a)
    rot.mark_ok(a)
    assert not rot.is_cooling(a)


def test_next_returns_none_when_all_cooling(reg, tmp_path):
    """全在冷却时返回 None（让调用方换网盘），**不是抛异常终止整轮**。"""
    rot = AccountRotator.load(reg, tmp_path / "st.json")
    for a in reg.accounts("quark"):
        for _ in range(MAX_FAILS):
            rot.mark_fail(a, "x")
    assert rot.next("quark") is None
    assert rot.next("baidu") is not None       # 别的网盘照常可用


def test_env_fallback_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("QUARK_COOKIE", "ck-from-env-123456")
    reg = AccountRegistry.load(tmp_path / "nope.json")
    accs = reg.accounts("quark")
    assert len(accs) == 1 and accs[0].cookie == "ck-from-env-123456"


def test_env_fallback_does_not_duplicate(tmp_path, monkeypatch):
    monkeypatch.setenv("QUARK_COOKIE", "ck-from-env-123456")
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"quark": [{"label": "real", "cookie": "ck-real"}]}),
                 encoding="utf-8")
    reg = AccountRegistry.load(p)
    assert [a.label for a in reg.accounts("quark")] == ["real"]


def test_broken_file_raises(tmp_path):
    """凭据文件坏了要喊出来 —— 静默当"没配账号"会让投放一条都发不出。"""
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(AccountsError):
        AccountRegistry.load(p, env_fallback=False)


def test_add_and_save(tmp_path, monkeypatch):
    monkeypatch.delenv("QUARK_COOKIE", raising=False)
    p = tmp_path / "acc.json"
    reg = AccountRegistry.load(p, env_fallback=False)
    reg.add("quark", "ck-new-000000", label="n1")
    reg.add("quark", "ck-new-000001", label="n1")      # 同 label 覆盖，不叠加
    assert reg.count("quark") == 1
    assert reg.accounts("quark")[0].cookie == "ck-new-000001"
    reg.save()
    assert json.loads(p.read_text(encoding="utf-8"))["quark"][0]["cookie"] == "ck-new-000001"


def test_add_rejects_unknown_platform(tmp_path, monkeypatch):
    monkeypatch.delenv("QUARK_COOKIE", raising=False)
    reg = AccountRegistry.load(tmp_path / "x.json", env_fallback=False)
    with pytest.raises(AccountsError):
        reg.add("115", "cookie")


def test_status_has_no_credentials(reg, tmp_path):
    rot = AccountRotator.load(reg, tmp_path / "st.json")
    blob = json.dumps(rot.status(), ensure_ascii=False)
    assert "ck-aaaaaaaaaaaa" not in blob
    assert "BDUSS=xxxxxxxxxxxx" not in blob
