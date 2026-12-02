# -*- coding: utf-8 -*-
"""发布通道切换（protocol / open）的回归测试。

这一组锁的是**路由纪律**，不是实现细节：

1. `transport=open` 时**绝不回落**协议适配器。回落 = 同一个应用既走开放接口
   又打私有接口 —— 微博官方公告的做法是终止开发者资格 + 冻结应用，
   等于所有号一起没。
2. 通道缺失（如贴吧没有开放接口）→ 错误串以 `transport:` 开头，
   并且**不写账号状态机**。罚错号和放过坏号一样贵。
3. `transport=open` 时**跳过零宽重洗**。同一个动作在两条路上收益相反：
   协议路是躲重复检测，开放接口是送审核不过。
4. `needs_human`（token 过期）不记账号失败，但要落告警 ——
   否则 token 静默过期，表现成「最近怎么不发帖了」，能查一整天。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.adapters.base import PublishResult  # noqa: E402
from app.db.models import Account, Base, Material  # noqa: E402
from app.services import publisher, survival, transport  # noqa: E402
from config.settings import get_settings  # noqa: E402


# ---------------------------------------------------------------- 基建

class _Circuit:
    def record_fail(self, *a, **kw):
        pass

    def record_success(self, *a, **kw):
        pass

    def is_open(self, *a, **kw):
        return False


class _Gate:
    """替掉真 Gate：这里测的是路由，不是门禁。"""
    def __init__(self, *a, **kw):
        self.circuit = _Circuit()

    def check(self, *a, **kw):
        return True, ""


class _FakeChannel:
    platform = "weibo"
    transport = "open"

    def __init__(self, result: PublishResult | None = None):
        self.calls: list[dict] = []
        self._result = result or PublishResult(True, url="https://m.weibo.cn/detail/1",
                                               tid="1")

    def publish(self, account, title, body, url=""):
        self.calls.append({"title": title, "body": body, "url": url})
        return self._result


class _FakeAdapter:
    platform = "weibo"

    def __init__(self):
        self.calls: list[dict] = []

    def publish(self, account, title, body, target=""):
        self.calls.append({"body": body, "target": target})
        return PublishResult(True, url="https://m.weibo.cn/1", tid="1")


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
def no_side_effects(monkeypatch):
    """把与路由无关的旁路全部打桩，只留要测的那一段。"""
    monkeypatch.setattr(publisher, "Gate", _Gate)
    monkeypatch.setattr(publisher, "ensure_link_ready", lambda *a, **kw: (True, ""))
    monkeypatch.setattr("app.infra.ratelimit.throttle", lambda *a, **kw: (True, ""))
    monkeypatch.setattr("app.infra.license.action_token", lambda *a, **kw: (True, ""))
    reported: list[bool] = []
    monkeypatch.setattr("app.services.account_hub.AccountHub.report",
                        lambda self, acc, ok, why="": reported.append(ok))
    return reported


# ---------------------------------------------------------------- 纯函数

def test_default_transport_is_protocol() -> None:
    assert transport.transport_of(_settings()) == "protocol"


def test_unknown_transport_falls_back_to_protocol() -> None:
    """写错的配置按 protocol 处理并告警 —— 不许静默当成 open。"""
    assert transport.transport_of(_settings(publish_transport="opeen")) == "protocol"


def test_no_channel_error_has_transport_prefix() -> None:
    """前缀是给 publisher 认的：这一类失败不写账号状态机。"""
    assert transport.no_channel_error("tieba").startswith("transport:")


def test_platform_without_open_channel_returns_none() -> None:
    assert transport.open_channel("tieba") is None
    assert transport.open_channel("zhihu") is None


def test_weibo_open_channel_available() -> None:
    ch = transport.open_channel("weibo")
    assert ch is not None and ch.transport == "open"


# ---------------------------------------------------------------- 路由

def test_open_transport_routes_to_channel(db, no_side_effects, monkeypatch) -> None:
    ch = _FakeChannel()
    adapter = _FakeAdapter()
    monkeypatch.setattr(transport, "open_channel", lambda p: ch)
    monkeypatch.setattr(publisher, "get_adapter", lambda p: adapter)

    res = publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                            st=_settings(publish_transport="open"))
    assert res.ok is True
    assert len(ch.calls) == 1
    assert not adapter.calls, "transport=open 时绝不许调协议适配器"


def test_open_transport_never_falls_back_when_channel_missing(
        db, no_side_effects, monkeypatch) -> None:
    """通道缺失 → 明确失败，不许回落协议路。"""
    adapter = _FakeAdapter()
    monkeypatch.setattr(transport, "open_channel", lambda p: None)
    monkeypatch.setattr(publisher, "get_adapter", lambda p: adapter)

    res = publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                            st=_settings(publish_transport="open"))
    assert res.ok is False
    assert res.error.startswith("transport:")
    assert not adapter.calls, "回落 = 混合模式，应用会陪号一起被冻结"


def test_transport_error_does_not_punish_account(db, no_side_effects,
                                                 monkeypatch) -> None:
    """配置问题不是号的病：不许写状态机。"""
    monkeypatch.setattr(transport, "open_channel", lambda p: None)
    publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                      st=_settings(publish_transport="open"))
    assert no_side_effects == [], "账号被 report(False) 说明错罚了"


def test_open_transport_skips_zero_width_restyle(db, no_side_effects,
                                                 monkeypatch) -> None:
    """开放接口下不做零宽重洗 —— 那是送审核不过。"""
    touched: list[str] = []
    monkeypatch.setattr("app.services.obfuscator.needs_restyle", lambda b: True)
    monkeypatch.setattr("app.services.obfuscator.restyle",
                        lambda b, d: touched.append(b) or "改过的正文")
    monkeypatch.setattr("app.services.obfuscator.zw_ratio", lambda b: 0.2)
    monkeypatch.setattr(transport, "open_channel", lambda p: _FakeChannel())

    publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                      st=_settings(publish_transport="open"))
    assert touched == [], "开放接口下调用 restyle 会把内容送进审核不过"


def test_protocol_transport_still_restyles(db, no_side_effects, monkeypatch) -> None:
    """协议路保持原行为（这条防止「顺手统一处理」把老路改坏）。

    ★ 2026-11-20:调用方**不再传密度**。以前传 `st.obfuscate_density`(0.04),
      洗出来 3.8% 仍高于阈值 ⇒ 每篇都判超标、每篇都白洗一遍。目标密度
      改由 `obfuscator.RESTYLE_DENSITY` 自己管,所以这里只认"被调过"。
    """
    touched: list[str] = []
    monkeypatch.setattr("app.services.obfuscator.needs_restyle", lambda b: True)
    monkeypatch.setattr("app.services.obfuscator.restyle",
                        lambda b, d=None: touched.append(b) or "改过的正文")
    monkeypatch.setattr("app.services.obfuscator.zw_ratio", lambda b: 0.2)
    monkeypatch.setattr(publisher, "get_adapter", lambda p: _FakeAdapter())

    publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                      st=_settings(publish_transport="protocol"))
    assert len(touched) == 1


def test_protocol_transport_passes_target_not_url(db, no_side_effects,
                                                  monkeypatch) -> None:
    adapter = _FakeAdapter()
    monkeypatch.setattr(publisher, "get_adapter", lambda p: adapter)
    publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                      st=_settings(publish_transport="protocol"))
    assert adapter.calls and adapter.calls[0]["target"] == ""


# ---------------------------------------------------------------- needs_human

def test_needs_human_does_not_punish_account(db, no_side_effects,
                                             monkeypatch) -> None:
    """token 过期不是发帖失败：不写状态机。"""
    ch = _FakeChannel(PublishResult(False, error="token_expired",
                                    needs_human=True))
    monkeypatch.setattr(transport, "open_channel", lambda p: ch)

    res = publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                            st=_settings(publish_transport="open"))
    assert res.needs_human is True
    assert no_side_effects == [], "token 过期被记成账号失败 = 好号被打进冷却"


def test_needs_human_raises_alert(db, no_side_effects, monkeypatch) -> None:
    """但必须落告警 —— 否则 token 静默过期，人看不到。"""
    ch = _FakeChannel(PublishResult(False, error="token_expired",
                                    needs_human=True))
    monkeypatch.setattr(transport, "open_channel", lambda p: ch)
    publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                      st=_settings(publish_transport="open"))

    from app.services.alerting import active_alerts

    rows = [a for a in active_alerts(db) if a.kind == "open_auth"]
    assert rows, "token 过期没落告警，表现成「最近怎么不发帖了」"


def test_success_resolves_auth_alert(db, no_side_effects, monkeypatch) -> None:
    """发成功 = 通道通了，把「需重新授权」收掉，别永久挂着。"""
    from app.services.alerting import active_alerts, raise_alert

    raise_alert(db, "open_auth", "weibo:1", "旧的授权告警")
    monkeypatch.setattr(transport, "open_channel", lambda p: _FakeChannel())
    publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                      st=_settings(publish_transport="open"))

    assert not [a for a in active_alerts(db) if a.kind == "open_auth"]


# ---------------------------------------------------------------- 巡检适配

class _AliveChannel:
    def __init__(self, ret):
        self._ret = ret
        self.calls = []

    def check_alive(self, account, post_id):
        self.calls.append(post_id)
        return self._ret


def test_open_probe_adapts_signature() -> None:
    ch = _AliveChannel((True, ""))
    ok, reason, metrics = survival._OpenProbe(ch, "123").probe(
        "https://x", cookie="ck", account=None)
    assert (ok, reason) == (True, "")
    assert metrics is None, "开放接口不返回指标，不许造假数据"
    assert ch.calls == ["123"], "要按 mid 探，不是拿 URL 去探"


def test_open_probe_without_mid_is_unknown_not_dead() -> None:
    """没有 mid 就探不了 —— 返回未知，绝不判死（判死会触发补发）。"""
    ch = _AliveChannel((False, "deleted"))
    ok, reason, _ = survival._OpenProbe(ch, "").probe("https://x")
    assert ok is True and reason == "probe_failed"
    assert ch.calls == []


def test_open_probe_passes_death_through() -> None:
    ch = _AliveChannel((False, "deleted"))
    ok, reason, _ = survival._OpenProbe(ch, "9").probe("https://x")
    assert ok is False and reason == "deleted"


def test_open_transport_bump_uses_channel_not_adapter(db, monkeypatch) -> None:
    """开放接口下顶帖走通道的 comment，**绝不**回落协议适配器。

    ★ 2026-11-19 改：这条以前断言的是"显式跳过"——当时 `weibo_open`
      还没有 comment。跳过本身没错（宁可少一个动作，也不许悄悄去打
      `m.weibo.cn` 私有接口），但它把"这一轮不顶"写成了永久行为。
      现在通道支持评论了，判据换成**按能力位分叉**：
      `can_comment=True` → 走通道；否则跳过。
    """
    from app.db.models import PublishedPost

    post = PublishedPost(id=1, account_id=1, platform="weibo", tid="1",
                         url="https://m.weibo.cn/1", alive=True, bump_count=0,
                         published_at=datetime.now())
    db.add(post)
    db.commit()

    called: list[str] = []
    monkeypatch.setattr(publisher, "get_adapter",
                        lambda p: called.append(p) or _FakeAdapter())

    class _CommentChannel:
        platform = "weibo"
        transport = "open"
        can_comment = True

        def __init__(self):
            self.calls: list[str] = []

        def comment(self, account, post_id, text):
            self.calls.append(post_id)
            return PublishResult(True, tid="c1")

    ch = _CommentChannel()
    from app.services import transport as _tp
    monkeypatch.setattr(_tp, "open_channel", lambda p: ch)

    out = publisher.auto_bump(db, post, st=_settings(publish_transport="open",
                                                     bump_first_delay_h=0))
    assert out is not None and out.ok is True
    assert ch.calls == ["1"], "顶帖必须走通道，并且把帖子 tid 传下去"
    assert called == [], "开放接口下顶帖回落协议路 = 撞私有接口红线"


def test_open_transport_bump_skips_when_channel_cannot_comment(db, monkeypatch) -> None:
    """通道没有评论能力 → 跳过，**且不许**回头看协议路。"""
    from app.db.models import PublishedPost

    post = PublishedPost(id=2, account_id=1, platform="tieba", tid="9",
                         url="https://x/9", alive=True, bump_count=0,
                         published_at=datetime.now())
    db.add(post)
    db.commit()

    called: list[str] = []
    monkeypatch.setattr(publisher, "get_adapter",
                        lambda p: called.append(p) or _FakeAdapter())
    from app.services import transport as _tp
    monkeypatch.setattr(_tp, "open_channel", lambda p: None)

    out = publisher.auto_bump(db, post, st=_settings(publish_transport="open",
                                                     bump_first_delay_h=0))
    assert out is None
    assert called == [], "通道缺失时也不许回落"


# ---------------------------------------------------------------- 草稿降级

class _DraftOnlyChannel:
    """模拟未认证公众号：有草稿权限、没有发表权限。"""
    platform = "wechat_mp"
    transport = "open"
    can_publish = False
    can_draft = True

    def __init__(self):
        self.drafts: list[dict] = []

    def save_draft(self, account, title, body, url=""):
        self.drafts.append({"title": title, "body": body, "url": url})
        return PublishResult(True, tid="media-1")

    def publish(self, *a, **kw):
        raise AssertionError("没有发表权限却调了 publish")


def test_draft_only_account_saves_draft_instead_of_publishing(
        db, no_side_effects, monkeypatch) -> None:
    """已实名但没发表权限（未认证公众号）→ 建草稿 + 等人点发表。

    这就是「不认证也能发」在合规前提下唯一能落地的形态：
    API 把内容、封面、排版全做完，人在后台按一下发表。
    """
    ch = _DraftOnlyChannel()
    monkeypatch.setattr(transport, "open_channel", lambda p: ch)

    res = publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                            st=_settings(publish_transport="open"))
    assert len(ch.drafts) == 1, "有草稿权限就必须建草稿，不能直接放弃"
    assert res.ok is False, "草稿不等于发帖成功：前台不可见，不能记进已发"
    assert res.error == "draft_only"
    assert res.needs_human is True, "需要人去后台点发表"
    assert no_side_effects == [], "这只是资质形态，不是账号失败"


def test_draft_only_result_does_not_count_as_published(db, no_side_effects,
                                                        monkeypatch) -> None:
    """最贵的假账：把草稿记成已发，策略层会以为这个号转化很好。"""
    from app.db.models import PublishedPost
    from sqlalchemy import select

    monkeypatch.setattr(transport, "open_channel", lambda p: _DraftOnlyChannel())
    publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                      st=_settings(publish_transport="open"))
    assert db.scalars(select(PublishedPost)).all() == []


def test_no_publish_right_and_no_draft_is_explicit_error(db, no_side_effects,
                                                         monkeypatch) -> None:
    """既不能发也不能建草稿 → 明确报错，别静默什么都不做。"""
    class _Broken:
        platform = "wechat_mp"
        transport = "open"
        can_publish = False
        can_draft = False

    monkeypatch.setattr(transport, "open_channel", lambda p: _Broken())
    res = publisher.publish(db, db.get(Account, 1), db.get(Material, 1),
                            st=_settings(publish_transport="open"))
    assert res.ok is False
    assert res.error.startswith("transport:no_publish_right")
    assert res.needs_human is True


def test_hint_text_is_actionable() -> None:
    """告警要写到「去干什么」为止，不能只丢一个错误码。"""
    assert "授权" in publisher._hint_of("token_expired")
    assert "后台" in publisher._hint_of("draft_only")
    assert publisher._hint_of("something_else") == ""
