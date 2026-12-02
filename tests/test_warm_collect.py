# -*- coding: utf-8 -*-
"""微博养号收藏守卫（2026-11-27 真号抓包接线）。

最容易出的不是"没写",而是"写了半截 / 接错接口":

- `favorite()` 的端点、字段、成功判据必须对齐抓包实证 —— 收藏与点赞/转发
  是不同族别,互抄参数就会静默失败(写接口也回 200,不判业务字段会假绿);
- 采集库 origin_url 全是 mblogid,写接口只认数字 mid —— 适配器必须先用
  statuses/show 换 mid,拿不到就跳过,绝不拿异常输入撞写接口;
- 收藏是私域写操作,灰度只在微博,贴吧/知乎 catalog 不得跟着放开;
- 转发虽然已逆向,但它是**发帖级公开行为**,不得进养号池绕开内容门禁。

这里把以上全部钉死。
"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.adapters.base import PublishResult
from app.adapters.tieba import TiebaAdapter
from app.adapters.weibo import WeiboAdapter
from app.adapters.zhihu import ZhihuAdapter
from app.db.models import Account, AccountProfile, Base, SourcePost, WarmLog
from app.services import warmer


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, platform: str = "weibo", *, warm_level: int = 80):
    acc = Account(platform=platform, nickname="测试号", enabled=True,
                  warm_level=warm_level)
    db.add(acc)
    db.commit()
    db.add(AccountProfile(account_id=acc.id, domain="考研", target_pool="[]"))
    db.commit()
    return acc


def _posts(db: Session, n: int = 8, platform: str = "weibo"):
    rows = []
    for i in range(n):
        rows.append(SourcePost(
            platform=platform,
            origin_url=f"https://m.weibo.cn/status/RtjrYyX{i}",
            title=f"第{i}条 考研资料", snippet="备考资料分享"))
    db.add_all(rows)
    db.commit()
    return rows


# ---------------------------------------------------------------- 灰度范围

def test_only_weibo_catalog_lists_collect() -> None:
    assert "collect" in WeiboAdapter().warm_catalog()
    assert "collect" not in TiebaAdapter().warm_catalog()
    assert "collect" not in ZhihuAdapter().warm_catalog()


def test_repost_never_in_any_warm_catalog() -> None:
    """转发=发帖级公开行为,不进养号池(避免绕过内容门禁/24h 名额口径)。"""
    for adapter in (WeiboAdapter(), TiebaAdapter(), ZhihuAdapter()):
        assert "repost" not in adapter.warm_catalog()


def test_collect_score_gate_prob_wired() -> None:
    assert warmer.SCORES["collect"][0] > 0
    assert warmer.SCORES["collect"][1] > 0
    assert warmer.GATE["collect"] == 40
    assert 0 < warmer.PROB["collect"] < 1.0


# ---------------------------------------------------------------- 素材池

def test_collect_mids_use_mblogid_not_empty() -> None:
    """微博 tids 池为空(mblogid 被 _tid_of 滤掉),收藏必须自带素材池。"""
    db = _db()
    acc = _acc(db)
    _posts(db, 8)
    assert warmer.pick_thread_ids(db, "weibo") == []   # 通用池确实空
    mids = warmer.pick_collect_mids(db, "weibo")
    assert mids and all(m.startswith("RtjrYyX") for m in mids)


def test_collect_done_posts_excluded() -> None:
    """同一条帖子不重复收藏(跨轮去重);**只有成功的才去重**。"""
    db = _db()
    acc = _acc(db)
    _posts(db, 4)
    db.add(WarmLog(account_id=acc.id, action="collect",
                   target="RtjrYyX0", ok=True))
    db.add(WarmLog(account_id=acc.id, action="collect",
                   target="RtjrYyX1", ok=False))
    db.commit()

    # 复刻 pick_actions 里的去重口径(成功才算)
    from sqlalchemy import select
    done = {str(x) for x in db.scalars(select(WarmLog.target).where(
        WarmLog.account_id == acc.id, WarmLog.action == "collect",
        WarmLog.ok.is_(True))).all() if x}
    mids = [m for m in warmer.pick_collect_mids(db, "weibo") if m not in done]
    assert "RtjrYyX0" not in mids
    # ★ 失败的那条仍可选回来(2026-11-28 灰度实测:一次抖动不该永久废素材)
    assert "RtjrYyX1" in mids


# ---------------------------------------------------------------- 成功判据

def test_favorite_judges_by_favorited_not_status_code(monkeypatch) -> None:
    """收藏写接口出错也回 200,必须看 status.favorited 业务字段。"""
    db = _db()
    acc = _acc(db)
    a = WeiboAdapter()
    monkeypatch.setattr(a, "_cookie", lambda acc: "SUB=x; XSRF-TOKEN=tok")
    monkeypatch.setattr(a, "_xsrf", lambda ck: "tok")
    monkeypatch.setattr(a, "ctx", lambda *a, **kw: object())

    # 业务失败:200 但没有 favorited
    monkeypatch.setattr(a, "_post_json",
                        lambda *args, **kw: {"status": {"id": "123", "favorited": False}})
    r = a.favorite(acc, "5369823418908910")
    assert r.ok is False

    # 业务成功:favorited=true
    monkeypatch.setattr(a, "_post_json",
                        lambda *args, **kw: {"status": {"id": "123", "favorited": True}})
    r = a.favorite(acc, "5369823418908910")
    assert r.ok is True


def test_favorite_rejects_mblogid_and_missing_cookie(monkeypatch) -> None:
    db = _db()
    acc = _acc(db)
    a = WeiboAdapter()
    monkeypatch.setattr(a, "_cookie", lambda acc: "SUB=x; XSRF-TOKEN=tok")
    monkeypatch.setattr(a, "_xsrf", lambda ck: "tok")
    monkeypatch.setattr(a, "ctx", lambda *a, **kw: object())
    # 写接口只认数字 mid
    assert a.favorite(acc, "RtjrYyX6n").ok is False
    # 缺 cookie
    monkeypatch.setattr(a, "_cookie", lambda acc: "")
    assert a.favorite(acc, "5369823418908910").ok is False


def test_resolve_mid_uses_statuses_show(monkeypatch) -> None:
    """mblogid → 数字 mid 走公开读接口 statuses/show,失败返回空串不猜。"""
    import app.infra.http as hmod

    class Resp:
        status_code = 200

        def json(self):
            return {"ok": 1, "data": {"id": 5369823418908910}}

    monkeypatch.setattr(hmod, "request_via", lambda *a, **kw: Resp())
    assert WeiboAdapter._resolve_mid(object(), {}, "RtiqpBnC6", "ck") == "5369823418908910"

    # ok!=1 → 空串
    class BadResp:
        status_code = 200

        def json(self):
            return {"ok": 0}

    monkeypatch.setattr(hmod, "request_via", lambda *a, **kw: BadResp())
    assert WeiboAdapter._resolve_mid(object(), {}, "bad", "ck") == ""


def test_resolve_mid_adds_referer_header(monkeypatch) -> None:
    """★ statuses/show 必须有 Referer,否则 403「不合法的请求」(2026-11-28 根因)。

    上一轮把缺这个头误判成"代理出口被限流",灰度连续失败。修法是方法内部
    补 Referer(合并而非替换 extra),不依赖调用方传。这里钉死该头一定在。
    """
    import app.infra.http as hmod

    seen: dict = {}

    class Resp:
        status_code = 200

        def json(self):
            return {"ok": 1, "data": {"id": 5369862828330343}}

    def _capture(*a, **kw):
        seen.update(kw.get("headers") or {})
        return Resp()

    monkeypatch.setattr(hmod, "request_via", _capture)
    # 调用方只给 MWeibo-Pwa(生产 warm() 的真实情形),Referer 必须方法自带
    got = WeiboAdapter._resolve_mid(object(), {"MWeibo-Pwa": "1"},
                                    "RtjrYyX6n", "ck")
    assert got == "5369862828330343"
    assert seen.get("Referer") == "https://m.weibo.cn/", "缺 Referer 会被 403"
    assert seen.get("MWeibo-Pwa") == "1", "不能覆盖调用方已有的头"


def test_warm_collect_resolves_mid_then_favorites(monkeypatch) -> None:
    """warm() 收到 mblogid 时:先换 mid 再收藏;换不到就跳过不发写请求。"""
    db = _db()
    acc = _acc(db)
    a = WeiboAdapter()
    from app.adapters.base import WarmAction

    monkeypatch.setattr(a, "_cookie", lambda acc: "SUB=x; XSRF-TOKEN=tok")
    monkeypatch.setattr(a, "ctx", lambda *a, **kw: object())
    calls = []
    monkeypatch.setattr(a, "_resolve_mid", lambda ctx, extra, mb, ck: "5369823418908910")
    monkeypatch.setattr(a, "favorite", lambda acc, mid: (
        calls.append(mid) or PublishResult(True, tid=mid)))
    act = WarmAction(kind="collect", target="RtjrYyX6n")
    assert a.warm(acc, act) is True
    assert calls == ["5369823418908910"]

    # 解析不出 mid → 不调 favorite
    calls.clear()
    monkeypatch.setattr(a, "_resolve_mid", lambda *a, **kw: "")
    assert a.warm(acc, act) is False
    assert calls == []
