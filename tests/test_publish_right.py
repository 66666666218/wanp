# -*- coding: utf-8 -*-
"""发布权限档（publish_right）的回归测试。

这一组锁的是「**不实名的号也必须被正确对待**」这件事的判据：

1. 档位有四层 `auto/full/draft/none`，`auto` 不是档位而是"按通道推" ——
   两个来源必须在同一个函数里合流，不许各写一份判断。
2. `none` 的号**不许进计划、不许进发布**：未实名在平台上根本发不出去，
   放它进去只会发一次失败一次，还顺手把状态机打脏（罚错号）。
3. `draft` 只在有草稿能力的通道上成立；协议路没有草稿这个东西，
   这时硬发等于无视人给的权限档。
4. 出错串一律 `transport:` 前缀 —— 它不是号的病，不写状态机；
   但**必须留告警**，否则表现成"最近怎么不发帖了"。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.adapters.base import PublishResult  # noqa: E402
from app.db.models import Account, Base, Material  # noqa: E402
from app.services import publisher, transport  # noqa: E402
from config.settings import get_settings  # noqa: E402


# ---------------------------------------------------------------- 基建

class _Circuit:
    def record_fail(self, *a, **kw):
        pass

    def record_success(self, *a, **kw):
        pass

    def is_open(self, *a, **kw):
        return False


class _Channel:
    """按需伪造通道能力：这一组测的是"能力位 → 档位"的映射。"""

    platform = "weibo"
    transport = "open"

    def __init__(self, can_publish=True, can_draft=False, can_comment=False):
        self.can_publish = can_publish
        self.can_draft = can_draft
        self.can_comment = can_comment
        self.calls: list[dict] = []

    def publish(self, account, title, body, url=""):
        self.calls.append({"kind": "publish"})
        return PublishResult(True, url="https://x/1", tid="1")

    def save_draft(self, account, title, body, url=""):
        self.calls.append({"kind": "draft"})
        return PublishResult(True, url="https://x/draft/1", tid="d1")


class _Adapter:
    platform = "weibo"

    def __init__(self):
        self.calls: list[dict] = []

    def publish(self, account, title, body, target=""):
        self.calls.append({"body": body})
        return PublishResult(True, url="https://x/p/1", tid="1")


class _Acc:
    """轻量账号替身：只需要 publish_right 这一个字段。"""

    def __init__(self, right="auto"):
        self.publish_right = right


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    s.add(Account(id=1, platform="weibo", label="weibo-a", nickname="甲",
                  state="healthy", enabled=True, warm_level=90))
    s.add(Material(id=1, title="标题", body="正文内容", state="pending",
                   used_count=0, persona="p", domain="考研资料"))
    s.commit()
    return s


def _settings(**kw):
    st = get_settings()
    base = {"publish_transport": "protocol", "rpm_limit": 999,
            "obfuscate_density": 0.04}
    base.update(kw)
    return st.model_copy(update=base)


@pytest.fixture()
def quiet(monkeypatch):
    """把与权限档无关的旁路全部打桩，只留要测的那一段。"""
    monkeypatch.setattr(publisher, "ensure_link_ready", lambda *a, **kw: (True, ""))
    monkeypatch.setattr("app.infra.ratelimit.throttle", lambda *a, **kw: (True, ""))
    monkeypatch.setattr("app.infra.license.action_token", lambda *a, **kw: (True, ""))
    reported: list[bool] = []
    monkeypatch.setattr("app.services.account_hub.AccountHub.report",
                        lambda self, acc, ok, why="": reported.append(ok))
    alerts: list[str] = []
    monkeypatch.setattr(publisher, "_alert_manual",
                        lambda db, acc, why, st: alerts.append(why))
    return {"reported": reported, "alerts": alerts}


# ---------------------------------------------------------------- 纯函数：档位推断

@pytest.mark.parametrize("right", ["full", "draft", "none"])
def test_explicit_right_wins_over_channel(right: str) -> None:
    """人设的档位**优先于**通道能力：他知道这个号没认证。"""
    assert transport.publish_right_of(_Acc(right), _Channel(True, True)) == right


def test_auto_with_publish_capability_is_full() -> None:
    assert transport.publish_right_of(_Acc("auto"), _Channel(True, False)) == "full"


def test_auto_with_draft_only_is_draft() -> None:
    """未认证公众号的形态：能建草稿、发表恒 48001。"""
    assert transport.publish_right_of(_Acc("auto"), _Channel(False, True)) == "draft"


def test_auto_with_neither_is_none() -> None:
    """通道既不能发也不能建草稿 —— 不许假装能降级。"""
    assert transport.publish_right_of(_Acc("auto"), _Channel(False, False)) == "none"


def test_auto_without_channel_is_full() -> None:
    """协议路没有"权限/草稿"概念：能登录就能发。"""
    assert transport.publish_right_of(_Acc("auto"), None) == "full"


def test_unknown_right_falls_back_to_auto() -> None:
    """写错的值按 auto 处理并告警 —— 不许静默当成某个已知档位。"""
    assert transport.publish_right_of(_Acc("fulll"), _Channel(True)) == "full"


def test_missing_field_is_auto() -> None:
    """老账号没有这个字段（或旧数据为空）时必须退化成 auto。"""
    assert transport.publish_right_of(object(), _Channel(True)) == "full"


def test_right_error_has_transport_prefix() -> None:
    """前缀是给 publisher 认的：不写账号状态机。"""
    err = transport.no_right_error("weibo", "none")
    assert err.startswith("transport:")
    assert "no_publish_right" in err


def test_hint_found_for_namespaced_error() -> None:
    """`transport:no_publish_right:weibo:none` 的第一段是命名空间，
    语义在第二段 —— 只认第一段会让最需要提示的错全部没有提示。"""
    hint = publisher._hint_of(transport.no_right_error("weibo", "none"))
    assert "实名" in hint


# ---------------------------------------------------------------- 门禁

def test_gate_blocks_none_right(db, monkeypatch) -> None:
    """`none` 的号**根本不该进发帖流程**：提前拦，别拿真号去撞墙。"""
    monkeypatch.setattr(publisher, "get_circuit", lambda *a, **kw: _Circuit())
    acc = db.get(Account, 1)
    acc.publish_right = "none"
    db.add(acc)
    db.commit()
    ok, why = publisher.Gate(db, _settings()).check(acc, db.get(Material, 1))
    assert ok is False
    assert "无发布权限" in why


def test_gate_lets_full_right_through_to_next_checks(db, monkeypatch) -> None:
    """放行到下一步（这里会因为别的条件失败，但**不该**是权限档拦的）。"""
    monkeypatch.setattr(publisher, "get_circuit", lambda *a, **kw: _Circuit())
    acc = db.get(Account, 1)
    acc.publish_right = "full"
    db.add(acc)
    db.commit()
    ok, why = publisher.Gate(db, _settings()).check(acc, db.get(Material, 1))
    assert "无发布权限" not in why


# ---------------------------------------------------------------- 发布分叉

def _patch_gate(monkeypatch):
    class _G:
        circuit = _Circuit()

        def __init__(self, *a, **kw):
            pass

        def check(self, *a, **kw):
            return True, ""
    monkeypatch.setattr(publisher, "Gate", _G)


def test_none_right_never_calls_transport(db, quiet, monkeypatch) -> None:
    """权限档 none：两个通道都不许碰，改了也不许发。"""
    _patch_gate(monkeypatch)
    adapter, ch = _Adapter(), _Channel()
    monkeypatch.setattr(publisher, "get_adapter", lambda p: adapter)
    monkeypatch.setattr(transport, "open_channel", lambda p: ch)

    acc = db.get(Account, 1)
    acc.publish_right = "none"
    db.add(acc)
    db.commit()
    res = publisher.publish(db, acc, db.get(Material, 1), st=_settings())
    assert res.ok is False
    assert res.error.startswith("transport:")
    assert res.needs_human is True
    assert not adapter.calls and not ch.calls, "知道发不出去就不许真的去发"


def test_none_right_raises_alert_but_does_not_punish(db, quiet, monkeypatch) -> None:
    _patch_gate(monkeypatch)
    monkeypatch.setattr(publisher, "get_adapter", lambda p: _Adapter())
    acc = db.get(Account, 1)
    acc.publish_right = "none"
    db.add(acc)
    db.commit()
    publisher.publish(db, acc, db.get(Material, 1), st=_settings())
    assert quiet["reported"] == [], "资质问题不是号的病，不许 report(False)"
    assert len(quiet["alerts"]) == 1, "但必须留告警，否则表现成『怎么不发帖了』"


def test_draft_right_on_protocol_refuses_to_publish(db, quiet, monkeypatch) -> None:
    """协议路没有草稿形态：标了「仅草稿」的号不许被硬发出去。"""
    _patch_gate(monkeypatch)
    adapter = _Adapter()
    monkeypatch.setattr(publisher, "get_adapter", lambda p: adapter)

    acc = db.get(Account, 1)
    acc.publish_right = "draft"
    db.add(acc)
    db.commit()
    res = publisher.publish(db, acc, db.get(Material, 1), st=_settings())
    assert res.ok is False
    assert res.error.startswith("transport:")
    assert not adapter.calls, "无视权限档硬发，比不发更糟"


def test_draft_right_on_open_channel_builds_draft(db, quiet, monkeypatch) -> None:
    """开放通道 + draft 档 → 建草稿，并且**不算发帖成功**。"""
    _patch_gate(monkeypatch)
    ch = _Channel(can_publish=False, can_draft=True)
    monkeypatch.setattr(transport, "open_channel", lambda p: ch)

    acc = db.get(Account, 1)
    acc.publish_right = "auto"
    db.add(acc)
    db.commit()
    res = publisher.publish(db, acc, db.get(Material, 1),
                            st=_settings(publish_transport="open"))
    assert res.error == "draft_only"
    assert res.needs_human is True
    assert res.ok is False, "草稿在前台不可见，统计口径必须分开"
    assert [c["kind"] for c in ch.calls] == ["draft"]


def test_auto_right_on_open_channel_publishes(db, quiet, monkeypatch) -> None:
    _patch_gate(monkeypatch)
    ch = _Channel(can_publish=True)
    monkeypatch.setattr(transport, "open_channel", lambda p: ch)
    acc = db.get(Account, 1)
    res = publisher.publish(db, acc, db.get(Material, 1),
                            st=_settings(publish_transport="open"))
    assert res.ok is True
    assert [c["kind"] for c in ch.calls] == ["publish"]


# ---------------------------------------------------------------- 计划层

def test_planner_skips_none_right_accounts(db) -> None:
    """`none` 的号不进计划 —— 拦得越早，浪费的名额越少。"""
    from app.services import strategist

    acc = db.get(Account, 1)
    acc.publish_right = "none"
    assert strategist.has_publish_right(acc) is False
    acc.publish_right = "auto"
    assert strategist.has_publish_right(acc) is True
