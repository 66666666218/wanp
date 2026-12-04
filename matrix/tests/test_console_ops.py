# -*- coding: utf-8 -*-
"""控制台闭环补齐(2026-12-01):授权 code 回填 + 受控重启。

测试纪律:不碰生产库、不真起进程、不写生产日志。全部 monkeypatch。
"""
from __future__ import annotations

import types

import pytest

from app.api import accounts, base


# ---------------------------------------------------------------- 授权回填
class _FakeDB:
    def __init__(self, acc):
        self.acc = acc

    def get(self, model, ident):
        return self.acc if ident == self.acc.id else None

    def commit(self):
        pass


def test_oauth_exchange_rejects_non_weibo(monkeypatch):
    monkeypatch.setattr(accounts, "session", lambda: iter([_FakeDB(
        types.SimpleNamespace(id=1, platform="tieba"))]))
    from fastapi import HTTPException
    # 直接调函数,绕过 Depends 注入
    with pytest.raises(HTTPException) as e:
        accounts.oauth_exchange(1, accounts.OAuthCodeIn(code="x"),
                                db=_FakeDB(types.SimpleNamespace(
                                    id=1, platform="tieba")))
    assert e.value.status_code == 400


def test_oauth_exchange_empty_code(monkeypatch):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        accounts.oauth_exchange(1, accounts.OAuthCodeIn(code="  "),
                                db=_FakeDB(types.SimpleNamespace(
                                    id=1, platform="weibo")))
    assert e.value.status_code == 400
    assert "code" in str(e.value.detail)


def test_oauth_exchange_full_flow(monkeypatch):
    """换 token → 落库 → 摘告警 → 核验归属;code 不出现在任何返回里。"""
    import app.channels.weibo_open as wo
    import app.services.alerting as alerting
    from config import settings as cfg

    st = types.SimpleNamespace(weibo_open_app_key="k",
                               weibo_open_app_secret="s",
                               weibo_open_redirect_uri="https://x/cb")
    monkeypatch.setattr(cfg, "get_settings", lambda: st)

    saved = {}
    monkeypatch.setattr(wo, "exchange_code",
                        lambda k, s, r, c: wo.TokenBundle(
                            access_token="SECRET", uid="42",
                            expires_at=__import__("time").time() + 7 * 86400))
    monkeypatch.setattr(wo, "save_token",
                        lambda db, aid, bundle: saved.update(aid=aid, uid=bundle.uid))
    monkeypatch.setattr(alerting, "resolve_alert",
                        lambda db, kind, key: saved.update(alert=(kind, key)))

    class _Ch:
        def whoami(self, account):
            return {"ok": True, "uid": "42", "name": "", "why": ""}

    # get_channel 在函数内 from app.channels.base import,patch 那里
    import app.channels.base as chbase
    monkeypatch.setattr(chbase, "get_channel", lambda p: _Ch())

    db = _FakeDB(types.SimpleNamespace(id=3, platform="weibo"))
    r = accounts.oauth_exchange(3, accounts.OAuthCodeIn(code="ONETIME"), db=db)
    assert r["ok"] is True
    assert r["uid"] == "42"
    assert r["whoami"] is True
    assert saved["aid"] == 3
    assert saved["alert"] == ("open_auth", "weibo:3")
    assert "ONETIME" not in str(r)
    assert "SECRET" not in str(r)


def test_oauth_exchange_warns_on_uid_mismatch(monkeypatch):
    import app.channels.weibo_open as wo
    import app.services.alerting as alerting
    from config import settings as cfg

    monkeypatch.setattr(cfg, "get_settings", lambda: types.SimpleNamespace(
        weibo_open_app_key="k", weibo_open_app_secret="s",
        weibo_open_redirect_uri="https://x/cb"))
    monkeypatch.setattr(wo, "exchange_code",
                        lambda *a: wo.TokenBundle(access_token="t", uid="42"))
    monkeypatch.setattr(wo, "save_token", lambda *a: None)
    monkeypatch.setattr(alerting, "resolve_alert", lambda *a: True)

    class _Ch:
        def whoami(self, account):
            return {"ok": True, "uid": "99", "name": "", "why": ""}

    import app.channels.base as chbase
    monkeypatch.setattr(chbase, "get_channel", lambda p: _Ch())
    r = accounts.oauth_exchange(3, accounts.OAuthCodeIn(code="x"),
                                db=_FakeDB(types.SimpleNamespace(
                                    id=3, platform="weibo")))
    assert r["ok"] is True          # token 已存,不能让人以为授权失败
    assert "不一致" in r["warn"]


# ---------------------------------------------------------------- 受控重启
def test_health_exposes_pid(monkeypatch):
    import app.infra.license as lic
    monkeypatch.setattr(lic, "current_mode", lambda: "full")
    h = base.health()
    assert h["ok"] and h["pid"] > 0
    assert h["mode"] == "full"


def test_restart_spawns_helper_and_throttles(monkeypatch):
    import app.infra.service_restart as sr

    calls = []
    monkeypatch.setattr(sr, "spawn_helper",
                        lambda pid: (calls.append(pid),
                                     {"ok": True, "helper_pid": 7,
                                      "old_pid": pid})[1])
    monkeypatch.setattr(base, "_last_restart_at", 0.0)

    r = base.restart_service()
    assert r["ok"] is True and r["helper_pid"] == 7
    assert len(calls) == 1

    # 立刻再点 → 429
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        base.restart_service()
    assert e.value.status_code == 429
    assert len(calls) == 1          # 节流生效,没有第二次 spawn


def test_restart_helper_only_kills_waits_for_watchdog():
    """helper 只 kill 旧进程,拉服务完全交给已存在的看门狗计划任务。

    ★ 四次实证:从会话内 DETACHED helper 派生任何服务进程都活不住;
      停服后 100 秒看门狗自动拉起成功。所以这里刻意"不做多余的事"。
    """
    src = open("app/infra/service_restart.py", encoding="utf-8").read()
    wd = open("tools/watchdog_9006.py", encoding="utf-8").read()
    assert "Matrix9006Watchdog" in src
    assert '"-m", "app.main", "--all"' in wd and "DETACHED" in wd
    # helper 里只有 spawn_helper 那处 Popen(拉 helper 自己),没有第二处
    assert src.count("subprocess.Popen") == 1
    assert "os.kill(old_pid, 15)" in src
    # 不许自己 spawn 服务 / 不许碰启动标记
    assert '"-m", "app.main"' not in src
    assert "service_starting.flag" not in src


def test_watchdog_launch_command_unchanged():
    """看门狗是唯一的拉起路径,启动命令不能被改动。"""
    wd = open("tools/watchdog_9006.py", encoding="utf-8").read()
    assert '"-m", "app.main", "--all"' in wd
    assert "DETACHED" in wd and "PYTHONPATH" in wd
