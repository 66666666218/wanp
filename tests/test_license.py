"""卡密授权 —— 一码一机 + 心跳 + 发帖令牌（2026-11-02）。

这组测试钉的是「钱袋子」级别的行为：
    1. 机器码稳定（同一台机器两次算出来必须一样）；
    2. 所有服务器响应**必须验签**：假服务器 / 手改缓存都伪造不出有效签名；
    3. 断网宽限：以"最后一次服务器确认"为起点计本地流逝，
       本地时钟被回拨要能识破（clock_tamper）；
    4. 服务器明确说禁用/过期 ⇒ 本地立刻失效，不等宽限；
    5. 发帖执行许可（action_token）：没令牌、假签名、过期令牌都不放行；
    6. rollout 闸：许可拿不到时一轮一发都不能发。
"""

from __future__ import annotations

import json
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from qqdrive.services import license as lic
from qqdrive.services.license import LicenseManager

MC = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _mem_hwm(request, monkeypatch):
    """注册表读写换成纯内存（测试绝不碰真注册表），并每例清零。
    标了 `real_hwm` 的用例保留真函数（配合假 winreg 模块测单位一致性）。"""
    monkeypatch.setattr(lic, "_HWM_MEM", 0.0)
    if request.node.get_closest_marker("real_hwm"):
        return
    monkeypatch.setattr(lic, "_hwm_read", lambda: lic._HWM_MEM)

    def _w(ts: float) -> None:
        lic._HWM_MEM = max(lic._HWM_MEM, ts)

    monkeypatch.setattr(lic, "_hwm_write", _w)


# ---------- 测试用假服务器签名 ----------

@pytest.fixture()
def test_key(monkeypatch) -> Ed25519PrivateKey:
    """换掉内嵌公钥 ⇒ 测试用自己的私钥签，模拟"服务器"。"""
    sk = Ed25519PrivateKey.generate()
    pk = sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    monkeypatch.setattr(lic, "PUBLIC_KEY_HEX", pk.hex())
    return sk


def _sig4(sk: Ed25519PrivateKey, card: str, mc: str, exp: str, ts: str) -> str:
    return sk.sign(f"{card}|{mc}|{exp}|{ts}".encode()).hex()


def _sig_act(sk: Ed25519PrivateKey, action: str, card: str, mc: str, ts: str) -> str:
    return sk.sign(f"action|{action}|{card}|{mc}|{ts}".encode()).hex()


def _now_ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _mgr(tmp_path, monkeypatch, machine: str = MC) -> LicenseManager:
    monkeypatch.setattr(lic, "machine_code", lambda: machine)
    return LicenseManager(state_path=tmp_path / "license.json", timeout_s=2)


# ---------- 机器码 ----------

def test_machine_code_is_stable_32hex():
    a = lic.machine_code()
    b = lic.machine_code()
    assert a == b and len(a) == 32
    int(a, 16)  # 必须是 hex


# ---------- 验签 ----------

def test_verify_sig_rejects_garbage():
    assert not lic.verify_sig("anything", "not-hex")
    assert not lic.verify_sig("anything", "00" * 64)


def test_activate_requires_valid_signature(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()

    def fake_post(path, payload):
        assert path == "/activate"
        # 假服务器：签名用错的内容（机器码不对）——必须被识破
        return {"expires_at": exp, "ts": ts,
                "sig": _sig4(test_key, payload["card_key"], "OTHER-MACHINE", exp, ts)}

    monkeypatch.setattr(lm, "_post", fake_post)
    ok, msg = lm.activate("a" * 20)
    assert not ok and "签名" in msg
    assert lm.status()["state"] == "unactivated", "激活失败不许留半截状态"


def test_activate_ok_then_persisted(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    ok, msg = lm.activate("b" * 20)
    assert ok, msg
    st = lm.status()
    assert st["state"] == "active" and st["card"].startswith("b")
    # 状态落盘：新实例（同路径）读回来还是激活的
    lm2 = LicenseManager(state_path=lm.path)
    assert lm2.ensure()


def test_http_error_clears_state(tmp_path, monkeypatch, test_key):
    import urllib.error

    lm = _mgr(tmp_path, monkeypatch)

    def boom(path, payload):
        raise urllib.error.HTTPError(path, 403, "卡密已被禁用", {}, None)

    monkeypatch.setattr(lm, "_post", boom)
    ok, msg = lm.activate("c" * 20)
    assert not ok and "403" in msg or "禁用" in msg
    assert not lm.ensure()


# ---------- 宽限 / 时钟回拨 ----------

def test_offline_grace_counts_from_last_server_ok(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    # 激活本身就发生在 8 天前（服务器签的时间戳也是 8 天前）
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 8 * 86400))
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": "2027-01-01 00:00:00", "ts": old,
        "sig": _sig4(test_key, pay["card_key"], MC, "2027-01-01 00:00:00", old)})
    assert lm.activate("d" * 20)[0]
    assert not lm.ensure(), "8 天未联系服务器 ⇒ 宽限用尽"
    assert lm.status()["state"] == "expired"


def test_grace_expiry_self_heals_via_reactivate(tmp_path, monkeypatch, test_key):
    """宽限用尽 ≠ 永久死：同机重激活自救（2026-11-04 生产事故回归钉）。

    事故：冻结版宽限 1 天，每日进程从不跑心跳 ⇒ last_ok 停在激活时刻 ⇒
    24h 后 ensure() 在联系服务器之前判死，连续 6 轮零发帖。"""
    lm = _mgr(tmp_path, monkeypatch)
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 8 * 86400))
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": "2027-01-01 00:00:00", "ts": old,
        "sig": _sig4(test_key, pay["card_key"], MC, "2027-01-01 00:00:00", old)})
    assert lm.activate("e" * 20)[0]
    assert not lm.ensure(), "前置：宽限已用尽"

    calls = []

    def revive(path, payload):
        calls.append(path)
        if path == "/action_token":
            return {"ok": True, "ts": _now_ts(),
                    "sig": _sig_act(test_key, "publish",
                                    payload["card_key"], MC, _now_ts())}
        return {"expires_at": "2027-01-01 00:00:00", "ts": _now_ts(),
                "sig": _sig4(test_key, payload["card_key"], MC,
                             "2027-01-01 00:00:00", _now_ts())}

    monkeypatch.setattr(lm, "_post", revive)
    ok, msg = lm.action_token("publish")
    assert ok, msg
    assert "/activate" in calls, "自救必须走 activate（与手动输卡同一条云端判定路径）"
    assert "/action_token" in calls, "复活后照常拿真令牌"
    assert lm.ensure(), "自救后宽限从新签名时间起算"


def test_self_heal_failure_keeps_card(tmp_path, monkeypatch, test_key):
    """自救失败（断网/禁卡）不得清空本地卡密 —— 下一轮还能再试。"""
    lm = _mgr(tmp_path, monkeypatch)
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 8 * 86400))
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": "2027-01-01 00:00:00", "ts": old,
        "sig": _sig4(test_key, pay["card_key"], MC, "2027-01-01 00:00:00", old)})
    assert lm.activate("f" * 20)[0]
    monkeypatch.setattr(lm, "_post",
                        lambda p, pay: (_ for _ in ()).throw(OSError("断网")))
    ok, msg = lm.action_token("publish")
    assert not ok
    assert lm._state.card_key, "自救失败必须保留卡密现场"


def test_tampered_timestamp_in_file_is_discarded(tmp_path, monkeypatch, test_key):
    """🚨 攻击回归（A3/B2）：手改文件里的时间戳/到期时间 = 伪造签名 ⇒ 整份作废。"""
    lm = _mgr(tmp_path, monkeypatch)
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": "2027-01-01 00:00:00", "ts": _now_ts(),
        "sig": _sig4(test_key, pay["card_key"], MC, "2027-01-01 00:00:00", _now_ts())})
    assert lm.activate("h" * 20)[0]
    obj = json.loads(lm.path.read_text(encoding="utf-8"))

    # ① 把"上次联系服务器"改到 2099（宽限永远用不完的经典手法）
    obj["last_ok_server_ts"] = "2099-12-31 23:59:59"
    lm.path.write_text(json.dumps(obj), encoding="utf-8")
    lm2 = LicenseManager(state_path=lm.path)
    assert lm2.status()["state"] == "unactivated", "改时间戳必须被验签抓住"

    # ② 把到期时间改成 2099（过期卡续命）
    obj2 = json.loads(lm.path.read_text(encoding="utf-8"))
    obj2["last_ok_server_ts"] = _now_ts()
    obj2["expires_at"] = "2099-12-31 23:59:59"
    lm.path.write_text(json.dumps(obj2), encoding="utf-8")
    assert not LicenseManager(state_path=lm.path).ensure()

    # ③ 原封不动（签名完整）⇒ 照常加载
    obj3 = json.loads(lm.path.read_text(encoding="utf-8"))
    obj3["last_ok_server_ts"] = _now_ts()
    obj3["expires_at"] = "2027-01-01 00:00:00"
    obj3["last_sig"] = _sig4(test_key, obj3["card_key"], MC,
                             obj3["expires_at"], obj3["last_ok_server_ts"])
    lm.path.write_text(json.dumps(obj3), encoding="utf-8")
    lm3 = LicenseManager(state_path=lm.path)
    assert lm3.ensure(), "完整签名必须照常工作"
    assert lm3._sig_verified


def test_crafted_state_file_never_activates(tmp_path, monkeypatch, test_key):
    """🚨 攻击回归（A3）：无中生有伪造 license.json —— 无有效签名 ⇒ 作废。"""
    p = tmp_path / "license.json"
    p.write_text(json.dumps({"v": 3, "card_key": "f" * 20, "machine": MC,
                             "expires_at": "2099-12-31 23:59:59",
                             "last_ok_server_ts": _now_ts(),
                             "last_sig": "00" * 64,
                             "last_heartbeat_try": 0}), encoding="utf-8")
    lm = _mgr(tmp_path, monkeypatch)
    lm.path = p
    lm._load()
    assert lm.status()["state"] == "unactivated"
    assert not lm.ensure()


def test_expired_card_offline_is_dead(tmp_path, monkeypatch, test_key):
    """🚨 攻击回归：月卡过期后断网躲进宽限期 —— 本地到期闸必须掐死。"""
    lm = _mgr(tmp_path, monkeypatch)
    past_exp = "2026-01-01 00:00:00"
    nowish = _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "ok": True, "expires_at": past_exp, "ts": nowish,
        "sig": _sig4(test_key, pay["card_key"], MC, past_exp, nowish)})
    # 直接落一个"服务器曾确认"的状态（心跳对过期卡会拒绝，这里只测本地判定）
    lm._state.card_key = "x" * 20
    lm._state.expires_at = past_exp
    lm._state.last_ok_server_ts = nowish
    lm._state.last_sig = _sig4(test_key, "x" * 20, MC, past_exp, nowish)
    lm._sig_verified = True
    lm._save()
    assert not lm.ensure(), "过期卡不许靠宽限续命"
    assert lm.status()["state"] == "expired"


def test_v2_state_file_is_not_trusted(tmp_path, monkeypatch, test_key):
    """v2（无签名）文件一律作废 —— 兼容分支就是伪造文件的后门，
    曾经砍掉过一次（攻击者把假文件标成 v2 即可绕过验签）。"""
    p = tmp_path / "license.json"
    p.write_text(json.dumps({"v": 2, "card_key": "v" * 20, "machine": MC,
                             "expires_at": "2027-01-01 00:00:00",
                             "last_ok_server_ts": _now_ts(),
                             "last_ok_local": time.time(),
                             "last_heartbeat_try": 0}), encoding="utf-8")
    lm = _mgr(tmp_path, monkeypatch)
    lm.path = p
    lm._load()
    assert lm.status()["state"] == "unactivated", "v2 无签名文件必须作废"
    assert not lm.ensure()


def test_state_file_copied_from_other_machine_is_discarded(
        tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": "2027-01-01 00:00:00", "ts": _now_ts(),
        "sig": _sig4(test_key, pay["card_key"], MC, "2027-01-01 00:00:00", _now_ts())})
    assert lm.activate("m" * 20)[0]
    # 另一台机器拷走这份 license.json —— 机器码对不上，整份作废
    lm2 = _mgr(tmp_path, monkeypatch, machine="bbbb" * 8)
    assert lm2.status()["state"] == "unactivated"
    assert not lm2.ensure()


def test_frozen_build_ignores_enforce_off(monkeypatch):
    """打包版 .env 里写 LICENSE_ENFORCE=0 也必须强制启用。"""
    cfg = SimpleNamespace(license=SimpleNamespace(
        enabled=False, server="https://x.example", product="wanp",
        state_path="x.json", grace_days=9999, timeout_s=5.0))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    lm = lic.build_from_config(cfg)
    assert lm is not None, "冻结环境下不许被 .env 关掉"
    assert lm.grace_days == lic.GRACE_DAYS_FROZEN == 1, "宽限锁死 1 天，白嫖窗口最小化"
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert lic.build_from_config(cfg) is None, "源码模式维持原语义"


def test_clock_rollback_is_detected(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": "2027-01-01 00:00:00", "ts": _now_ts(),
        "sig": _sig4(test_key, pay["card_key"], MC, "2027-01-01 00:00:00", _now_ts())})
    assert lm.activate("e" * 20)[0]
    # 把本机时钟"拨回去"＝把 now 弄得比签名时间戳还早 → clock_tamper
    monkeypatch.setattr(lm, "_now", lambda: lm._grace_base() - 99999)
    assert lm.status()["state"] == "clock_tamper"
    assert not lm.ensure()


# ---------- 心跳 ----------

def test_heartbeat_revoked_clears_immediately(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("f" * 20)[0]
    monkeypatch.setattr(lm, "_post", lambda p, pay: {"ok": False, "reason": "卡密已被禁用"})
    ok, msg = lm.heartbeat(force=True)
    assert not ok and "禁用" in msg
    assert lm.status()["state"] == "unactivated", "禁用卡不许再留本地状态"


def test_heartbeat_network_failure_stays_in_grace(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("a1" * 10)[0]
    monkeypatch.setattr(lm, "_post", lambda p, pay: (_ for _ in ()).throw(OSError("断网")))
    ok, msg = lm.heartbeat(force=True)
    assert ok, "断网不该立刻失效，走宽限"


# ---------- 发帖令牌 ----------

def test_action_token_happy_path(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("b1" * 10)[0]

    def tok(path, payload):
        assert path == "/action_token" and payload["action"] == "publish"
        # 完整性指纹字段必须随令牌请求上报（源码运行为空串，frozen 为 sha256）
        assert "client_integrity" in payload
        return {"ok": True, "ts": _now_ts(),
                "sig": _sig_act(test_key, "publish", payload["card_key"], MC, _now_ts())}

    monkeypatch.setattr(lm, "_post", tok)
    assert lm.action_token("publish")[0]


def test_action_token_rejects_bad_sig_and_stale(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("c1" * 10)[0]

    # 假签名（内容对不上）
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "ok": True, "ts": _now_ts(),
        "sig": _sig_act(test_key, "other-action", pay["card_key"], MC, _now_ts())})
    ok, msg = lm.action_token("publish")
    assert not ok and "签名" in msg

    # 20 分钟前签发的（超 TOKEN_TTL）：不硬拒，按断网宽限放行
    stale = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 1200))
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "ok": True, "ts": stale,
        "sig": _sig_act(test_key, "publish", pay["card_key"], MC, stale)})
    ok, msg = lm.action_token("publish")
    assert ok and "宽限" in msg, "过时令牌=钟差/断网类问题，走宽限而非硬拒"


def test_action_token_without_card(tmp_path, monkeypatch):
    lm = _mgr(tmp_path, monkeypatch)
    assert not lm.action_token("publish")[0], "未激活不许拿令牌"


# ---------- 发帖回执（云端记账，2026-11-02） ----------

def test_report_publish_posts_receipt(tmp_path, monkeypatch, test_key):
    lm = _mgr(tmp_path, monkeypatch)
    seen: list[tuple[str, dict]] = []

    def rec(path, payload):
        seen.append((path, payload))
        return {"ok": True}

    monkeypatch.setattr(lm, "_post", rec)
    lm.report_publish(3)
    assert not seen, "未激活时回执必须静默跳过"

    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("d1" * 10)[0]

    seen.clear()
    monkeypatch.setattr(lm, "_post", rec)
    lm.report_publish(2)
    assert seen and seen[0][0] == "/publish/report"
    assert seen[0][1]["ok_count"] == 2
    assert seen[0][1]["machine_code"] == MC, "回执必须绑机器码（服务器据此校验）"


def test_report_publish_never_raises(tmp_path, monkeypatch, test_key):
    """回执是审计数据：网络炸了也必须无声吞掉，绝不影响发帖流程。"""
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("e1" * 10)[0]
    monkeypatch.setattr(lm, "_post",
                        lambda p, pay: (_ for _ in ()).throw(OSError("断网")))
    lm.report_publish(5)  # 不抛 = 通过


# ---------- rollout 闸 ----------

class _FakeLicense:
    def __init__(self, ok: bool):
        self.ok = ok
        self.asked = 0

    def action_token(self, action: str = "publish"):
        self.asked += 1
        return self.ok, "ok" if self.ok else "卡密已被禁用"


class _EmptySource:
    pan = "quark"

    def pool(self, want, log=None, skip_keys=None, skip_dedupe=None):
        return []


class _FakeApp:
    def __init__(self, lm):
        self.license = lm
        self.store = type("S", (), {})()
        self.store.published_keys_for = lambda keys: set()
        self.store.published_dedupe_keys_for = lambda keys: set()
        self.store.path = "unused"
        self.config = type("C", (), {"publish": type(
            "P", (), {"gap_seconds": 0, "promo_every": 1})()})()


def test_rollout_gate_blocks_without_license(tmp_path, monkeypatch):
    import asyncio

    from qqdrive.services import rollout as rollout_mod

    lm = _FakeLicense(ok=False)
    stats = asyncio.run(rollout_mod.rollout(
        _FakeApp(lm), [rollout_mod.Target("名字", "g", "c")], per=1,
        dry_run=False, pan="quark"))
    assert stats.ok == 0 and stats.targets == 1
    assert lm.asked == 1


def test_rollout_gate_skipped_for_dry_run(tmp_path, monkeypatch):
    import asyncio

    from qqdrive.services import rollout as rollout_mod

    monkeypatch.setattr(rollout_mod, "make_source",
                        lambda *a, **k: _EmptySource())
    lm = _FakeLicense(ok=False)
    asyncio.run(rollout_mod.rollout(
        _FakeApp(lm), [rollout_mod.Target("名字", "g", "c")], per=1,
        dry_run=True, pan="quark"))
    assert lm.asked == 0, "演练不发帖，不该要令牌"


def test_state_file_without_machine_field_is_discarded(
        tmp_path, monkeypatch, test_key):
    """攻击者把状态文件里的 machine 字段删掉，文件也必须作废（强校验）。"""
    lm = _mgr(tmp_path, monkeypatch)
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": "2027-01-01 00:00:00", "ts": _now_ts(),
        "sig": _sig4(test_key, pay["card_key"], MC, "2027-01-01 00:00:00", _now_ts())})
    assert lm.activate("n" * 20)[0]
    obj = __import__("json").loads(lm.path.read_text(encoding="utf-8"))
    assert obj.pop("machine")
    lm.path.write_text(__import__("json").dumps(obj), encoding="utf-8")
    lm2 = LicenseManager(state_path=lm.path)
    assert lm2.status()["state"] == "unactivated"
    assert not lm2.ensure()


@pytest.mark.real_hwm
def test_hwm_registry_roundtrip_uses_seconds(monkeypatch):
    """真实 winreg 读写路径的单位回归：曾把毫秒写进去、按秒读回来，
    高水位跑到"未来"⇒ 一切判 clock_tamper（单测 stub 抓不到的坑）。"""
    import sys
    import types

    store: dict[tuple, Any] = {}

    class _FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _open(root, path):
        return _FakeKey()

    def _create(root, path):
        return _FakeKey()

    def _set(key, name, _reserved, _type, value):
        store[("HKCU", name)] = value

    def _query(key, name):
        if ("HKCU", name) not in store:
            raise FileNotFoundError(name)
        return store[("HKCU", name)], None

    fake = types.SimpleNamespace(OpenKey=_open, CreateKey=_create,
                                 SetValueEx=_set, QueryValueEx=_query,
                                 HKEY_CURRENT_USER=0x80000001,
                                 REG_QWORD=11)
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(lic, "_HWM_MEM", 0.0)

    now = time.time()
    lic._hwm_write(now)
    raw = store[("HKCU", "LicenseHWM")]
    assert now - 2 <= raw <= now + 2, f"注册表里必须是秒，实际 {raw}"
    # 内存里可能带着小数（max 语义），但读回来必须与注册表同量级（秒），
    # 绝不允许出现"毫秒级大数"——那会把高水位推到未来、全部判 clock_tamper
    assert abs(lic._hwm_read() - raw) < 2, "读写往返不能变单位"
    assert lic._hwm_read() < now + 60, "高水位不许跑到未来"


# ---------- 发帖器第二道闸（2026-11-03 升级为云端判定） ----------

def test_publisher_second_gate_blocks_invalid_license():
    """即使绕过 rollout 编排直连 publisher.publish，云端不发许可也发不出去。"""
    import asyncio

    from qqdrive.services.composer import Draft
    from qqdrive.services.publisher import PublishGuard, Publisher

    class _Dead:
        def action_token(self, action="publish"):
            return False, "卡密已被禁用"

    class _Alive:
        def __init__(self):
            self.asked = 0

        def action_token(self, action="publish"):
            self.asked += 1
            return True, "ok"

    class _Store:
        path = "x"

        def is_blocked(self, *a):
            return ""

        def was_published(self, *a):
            return False

    class _Guard(PublishGuard):
        def check(self, *a):
            return ""

    class _Client:
        async def aclose(self):
            pass

    draft = Draft(title="测试资源", content="链接")
    pub = Publisher(_Store(), _Client(), _Guard(), log=lambda m: None)

    pub.license = _Dead()
    res = asyncio.run(pub.publish("g", "c", draft))
    assert not res.ok and res.rejected and "许可" in res.error

    alive = _Alive()
    pub.license = alive
    res2 = asyncio.run(pub.publish("g", "c", draft, dry_run=True))
    assert res2.ok, "dry-run 不受授权闸影响"
    assert alive.asked == 0, "dry-run 不该要令牌"


# ---------- 令牌缓存（2026-11-03：publisher 每条帖都过闸，必须缓存） ----------

def test_action_token_cache_avoids_refetch(tmp_path, monkeypatch, test_key):
    """TTL 内复用真令牌：不缓存的话 publisher 每条帖请求一次，每日额度必爆。"""
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("f1" * 10)[0]

    calls = []

    def tok(path, payload):
        calls.append(path)
        return {"ok": True, "ts": _now_ts(),
                "sig": _sig_act(test_key, "publish",
                                payload["card_key"], MC, _now_ts())}

    monkeypatch.setattr(lm, "_post", tok)
    assert lm.action_token("publish")[0]
    assert lm.action_token("publish")[0], "缓存期内应直接放行"
    assert len(calls) == 1, "缓存期内不得再请求服务器"


def test_action_token_deny_clears_cache(tmp_path, monkeypatch, test_key):
    """服务器显式拒绝后缓存必须作废 —— 不然禁卡还能靠缓存多发一拍。

    注：缓存期内（令牌 15 分钟 TTL）服务器禁卡本就要等令牌自然过期，
    这是设计粒度；这里钉的是「缓存过期后的再请求被拒 ⇒ 缓存不得重建」
    和「心跳被拒 ⇒ 缓存立即作废」两条。"""
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("0a" * 10)[0]

    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "ok": True, "ts": _now_ts(),
        "sig": _sig_act(test_key, "publish", pay["card_key"], MC, _now_ts())})
    assert lm.action_token("publish")[0]
    assert lm._token_ok_until > 0, "成功签发后应建立缓存"

    # ① 缓存过期后再请求被拒 ⇒ 缓存不得重建
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "ok": False, "reason": "卡密已被禁用"})
    lm._token_ok_until = lm._now() - 1        # 人为令缓存过期
    ok, msg = lm.action_token("publish")
    assert not ok and lm._token_ok_until == 0, "显式拒绝必须清掉缓存"

    # ② 心跳被服务器明确拒绝 ⇒ 缓存立即作废 + 本地状态清空
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("0b" * 10)[0]
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "ok": True, "ts": _now_ts(),
        "sig": _sig_act(test_key, "publish", pay["card_key"], MC, _now_ts())})
    assert lm.action_token("publish")[0]
    assert lm._token_ok_until > 0
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "ok": False, "reason": "卡密已被禁用"})
    ok, msg = lm.heartbeat(force=True)
    assert not ok and lm._token_ok_until == 0 and not lm._state.card_key, (
        "心跳被拒必须同时清掉令牌缓存与本地状态")


def test_action_token_refreshes_grace_as_heartbeat(tmp_path, monkeypatch, test_key):
    """轻量化（2026-11-04）：令牌响应自带心跳四元组签名 —— 拿令牌 = 心跳，
    last_ok 被推进；每日任务因此不再需要独立心跳请求。"""
    lm = _mgr(tmp_path, monkeypatch)
    exp, ts = "2027-01-01 00:00:00", _now_ts()
    monkeypatch.setattr(lm, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm.activate("a2" * 10)[0]

    now = _now_ts()

    def tok(path, payload):
        return {"ok": True, "ts": now,
                "sig": _sig_act(test_key, "publish",
                                payload["card_key"], MC, now),
                "expires_at": exp,
                "hb_sig": _sig4(test_key, payload["card_key"], MC, exp, now)}

    monkeypatch.setattr(lm, "_post", tok)
    assert lm.action_token("publish")[0]
    assert lm._state.last_ok_server_ts == now, "last_ok 必须被令牌推进"
    # 落盘 + 新实例读回：签名仍是合法心跳四元组（v3 加载会重验）
    lm2 = LicenseManager(state_path=lm.path)
    assert lm2.ensure()
    assert lm2._state.last_ok_server_ts == now

    # 旧式响应（无 hb_sig）也必须兼容：只拿令牌、不动 last_ok
    lm3 = _mgr(tmp_path, monkeypatch, machine=MC)
    monkeypatch.setattr(lm3, "_post", lambda p, pay: {
        "expires_at": exp, "ts": ts,
        "sig": _sig4(test_key, pay["card_key"], MC, exp, ts)})
    assert lm3.activate("b3" * 10)[0]
    before = lm3._state.last_ok_server_ts
    monkeypatch.setattr(lm3, "_post", lambda p, pay: {
        "ok": True, "ts": _now_ts(),
        "sig": _sig_act(test_key, "publish", pay["card_key"], MC, _now_ts())})
    assert lm3.action_token("publish")[0]
    assert lm3._state.last_ok_server_ts == before, "无 hb_sig 时不得乱改 last_ok"
