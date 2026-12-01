"""自动流水线开关接口（server/routers/switches.py）。

★ 这是一个会改变「到点真的自动发表」状态的写接口，最贵的写错方式不是字段错，
  而是**没有确认就打开总闸/群发**。这里钉住：
    - 写 .env 持久化 + settings 热生效（不重启就生效）；
    - 危险开关必须 confirm=true；
    - 群发钥匙不能脱离总闸单独打开；
    - 线程 start/stop 与开关一致，且幂等。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings
from server.routers import switches as mod
from server.schemas import SwitchesIn


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """把 .env 指到临时目录，绝不改真实配置。"""
    p = tmp_path / ".env"
    monkeypatch.setattr(mod, "_env_path", lambda: p)
    return p


@pytest.fixture()
def fake_sched(monkeypatch):
    """假调度器：记录 start/stop，不真的起线程。"""
    class Fake:
        def __init__(self, name: str) -> None:
            self.name = name
            self.alive = False
            self.calls: list[str] = []

        def start(self) -> bool:
            self.calls.append("start")
            was = self.alive
            self.alive = True
            return not was

        def stop(self) -> None:
            self.calls.append("stop")
            self.alive = False

        def status(self) -> dict:
            return {"thread_alive": self.alive}

    items = {k: Fake(k) for k in
             ("generation", "publish", "merge", "nurture_publish")}
    monkeypatch.setattr(mod, "_schedulers", lambda: items)
    return items


def _reset(monkeypatch):
    monkeypatch.setattr(settings, "wx_allow_freepublish", False)
    monkeypatch.setattr(settings, "publish_allow_mass", False)
    monkeypatch.setattr(settings, "publish_auto_merge", False)
    monkeypatch.setattr(settings, "nurture_publish_enabled", True)
    monkeypatch.setattr(settings, "generation_auto", True)


# ---------------------------------------------------------------- 读
def test_get_reports_switch_and_thread_state(monkeypatch, fake_sched):
    _reset(monkeypatch)
    out = mod.get_switches()
    assert out["switches"]["wx_freepublish"] is False
    assert out["switches"]["generation"] is True
    assert all(v is False for v in out["threads"].values())
    assert out["dangerous"] == ["wx_freepublish", "publish_mass"]


# ---------------------------------------------------------------- 危险确认
def test_turning_on_dangerous_without_confirm_is_rejected(monkeypatch, env, fake_sched):
    _reset(monkeypatch)
    for key in ("wx_freepublish", "publish_mass"):
        with pytest.raises(mod.HTTPException) as ei:
            mod.set_switches(SwitchesIn(**{key: True}))
        assert ei.value.status_code == 403
    assert not env.exists(), "被拒绝的请求不能写 .env"


def test_turning_off_dangerous_needs_no_confirm(monkeypatch, env, fake_sched):
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    res = mod.set_switches(SwitchesIn(wx_freepublish=False))
    assert res["ok"] is True
    assert settings.wx_allow_freepublish is False
    assert env.read_text(encoding="utf-8").count("WX_ALLOW_FREEPUBLISH=0") == 1


def test_mass_requires_master_switch(monkeypatch, env, fake_sched):
    _reset(monkeypatch)
    with pytest.raises(mod.HTTPException) as ei:
        mod.set_switches(SwitchesIn(publish_mass=True, confirm=True))
    assert ei.value.status_code == 409
    assert "总开关" in ei.value.detail


def test_mass_and_master_together_is_allowed(monkeypatch, env, fake_sched):
    _reset(monkeypatch)
    res = mod.set_switches(SwitchesIn(wx_freepublish=True, publish_mass=True, confirm=True))
    assert res["ok"] is True
    assert settings.wx_allow_freepublish is True
    assert settings.publish_allow_mass is True
    text = env.read_text(encoding="utf-8")
    assert "WX_ALLOW_FREEPUBLISH=1" in text and "PUBLISH_ALLOW_MASS=1" in text


# ---------------------------------------------------------------- 持久化 + 热生效
def test_merge_on_persists_and_hot_applies(monkeypatch, env, fake_sched):
    _reset(monkeypatch)
    res = mod.set_switches(SwitchesIn(merge=True))
    assert settings.publish_auto_merge is True, "热生效：不重启就该是可用的"
    assert "PUBLISH_AUTO_MERGE=1" in env.read_text(encoding="utf-8")
    assert res["restart_required"] is False
    assert fake_sched["merge"].calls == ["start"]


def test_repeated_write_is_idempotent(monkeypatch, env, fake_sched):
    _reset(monkeypatch)
    mod.set_switches(SwitchesIn(merge=True))
    res = mod.set_switches(SwitchesIn(merge=True))
    # 第二次 .env 内容不变 → changed 为空
    assert res["changed"] == []
    assert env.read_text(encoding="utf-8").count("PUBLISH_AUTO_MERGE=1") == 1


def test_unknown_key_is_ignored_by_schema():
    """SwitchesIn 只认已知字段；乱传的键被 pydantic 丢掉而不是报错。"""
    m = SwitchesIn(**{"wx_freepublish": True, "bogus": 1})
    assert m.model_dump()["wx_freepublish"] is True


def test_empty_body_rejected(monkeypatch, env, fake_sched):
    with pytest.raises(mod.HTTPException) as ei:
        mod.set_switches(SwitchesIn())
    assert ei.value.status_code == 422


# ---------------------------------------------------------------- 线程
def test_off_stops_thread(monkeypatch, env, fake_sched):
    monkeypatch.setattr(settings, "publish_auto_merge", True)
    fake_sched["merge"].alive = True
    res = mod.set_switches(SwitchesIn(merge=False))
    assert fake_sched["merge"].calls == ["stop"]
    assert res["threads"]["merge"] is False


# ---------------------------------------------------------------- 语义边界
def test_generation_on_does_not_need_confirm(monkeypatch, env, fake_sched):
    """出稿只烧 token 不发内容 —— 不该被危险确认挡住。"""
    monkeypatch.setattr(settings, "generation_auto", False)
    res = mod.set_switches(SwitchesIn(generation=True))
    assert res["ok"] is True
    assert settings.generation_auto is True
    assert fake_sched["generation"].calls == ["start"]
