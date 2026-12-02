# -*- coding: utf-8 -*-
"""借链原链 TTL 判决刷新(2026-11-27 贴吧 #4 死锁复盘)。

## 这条 bug 的损失
`is_borrowable` 判 `src_checked_at` 超 TTL(`PAN_BORROW_TTL_H`，可配，曾被当成固定 12h)就说"要重探",但全项目
**没有任何执行者**:唯一写入点是手工 CLI,且它 `filter(src_alive IS NULL)`
把 `src_alive=1` 的链排除。结果 911 条判活原链时间戳全冻结在同一天,
贴吧 #4 卡在 `preflight_fail` 三天 —— 而原链实测还活着,只是没人刷新判决。

## 这批用例守的几条
- 只探 `src_alive=1` 且**过期**的;新鲜的、没探过的都不动;
- 被物料认领(`borrow_material_id`)的优先 —— 这些最可能卡住发帖;
- 三态写回:探不到退回 `None`,不拿旧判决冒充本轮结论(假绿比报错贵);
- 彩排转绿就摘告警,不等发帖成功 —— 否则红灯挂起时告警永远摘不掉。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, Alert, Base, Material, PanLink  # noqa: E402
from app.services import pan_supply as ps  # noqa: E402
from config.settings import get_settings  # noqa: E402


NOW = datetime(2026, 11, 27, 13, 0, 0)


def _db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


#: ★ 2026-12-02：这里原来把"过期"写死成 **30 小时前**，而 `PAN_BORROW_TTL_H`
#:   是**可调配置**（当天从 12 改成 30）——30h 正好等于窗口，不再算过期，
#:   候选集变成空集，同文件 4 个用例一起红。看起来像"挑候选的功能坏了"，
#:   实际只是用例的假设被一次调参打穿。所以判据必须跟着配置推导：
#:   过期 = TTL + 6h（留余量，别卡在边界上），新鲜 = 2h。
#:   只要 TTL ≥ 3h，"过期/新鲜"就必然分明。
def _ttl_h() -> int:
    return max(1, int(get_settings().pan_borrow_ttl_h))


def _expired_at():
    return NOW - timedelta(hours=_ttl_h() + 6)


def _link(db: Session, *, lid: int, fresh: bool, borrowed: bool,
          alive: int = 1) -> PanLink:
    p = PanLink(
        id=lid, kind="quark",
        origin_url=f"https://pan.quark.cn/s/src{lid}",
        our_url=f"https://pan.quark.cn/s/our{lid}",
        status="done",
        src_alive=alive,
        src_checked_at=NOW - timedelta(hours=2) if fresh else _expired_at(),
        borrow_material_id=700 + lid if borrowed else None,
    )
    db.add(p)
    return p


def test_only_expired_borrow_candidates_are_probed(monkeypatch):
    db = _db()
    _link(db, lid=1, fresh=False, borrowed=True)    # 过期+认领 → 要探
    _link(db, lid=2, fresh=False, borrowed=False)   # 过期+没认领 → 要探
    _link(db, lid=3, fresh=True, borrowed=True)     # 新鲜 → 不探
    _link(db, lid=4, fresh=False, borrowed=True, alive=0)  # 已判死 → 不探
    db.commit()

    seen: list[str] = []

    def fake_many(items, **kw):
        seen.extend(i["url"] for i in items)
        return [{"alive": True, "reason": "可用"} for _ in items]

    monkeypatch.setattr(ps.pan_liveness, "probe_many", fake_many)
    out = ps.refresh_src_ttl(db, limit=10, now=NOW)

    assert out["checked"] == 2, "只探过期的借链候选"
    assert set(seen) == {"https://pan.quark.cn/s/src1",
                         "https://pan.quark.cn/s/src2"}
    assert out["alive"] == 2


def test_claimed_links_go_first(monkeypatch):
    db = _db()
    _link(db, lid=1, fresh=False, borrowed=False)
    _link(db, lid=2, fresh=False, borrowed=True)
    db.commit()

    seen: list[str] = []

    def fake_many(items, **kw):
        seen.extend(i["url"] for i in items)
        return [{"alive": True, "reason": "可用"} for _ in items]

    monkeypatch.setattr(ps.pan_liveness, "probe_many", fake_many)
    ps.refresh_src_ttl(db, limit=1, now=NOW)

    assert seen == ["https://pan.quark.cn/s/src2"], "被认领的链优先"
    assert db.get(PanLink, 1).src_checked_at == _expired_at(), \
        "没轮到的链时间戳不许被改动"


def test_unknown_does_not_reuse_stale_verdict(monkeypatch):
    db = _db()
    _link(db, lid=1, fresh=False, borrowed=True)
    db.commit()

    def fake_many(items, **kw):
        return [{"alive": None, "reason": "探测失败:timeout"}]

    monkeypatch.setattr(ps.pan_liveness, "probe_many", fake_many)
    out = ps.refresh_src_ttl(db, limit=10, now=NOW)

    assert out["unknown"] == 1
    row = db.get(PanLink, 1)
    assert row.src_alive is None, "探不到退回未知,不拿三天前的'活'冒充"
    assert row.src_checked_at == NOW, "时间戳仍要刷新,表示本轮查过了"


def test_dead_verdict_written(monkeypatch):
    db = _db()
    _link(db, lid=1, fresh=False, borrowed=True)
    db.commit()

    monkeypatch.setattr(ps.pan_liveness, "probe_many",
                        lambda items, **kw: [{"alive": False, "reason": "分享者被封禁(41031)"}])
    out = ps.refresh_src_ttl(db, limit=10, now=NOW)

    assert out["dead"] == 1
    assert db.get(PanLink, 1).src_alive == 0


def test_no_expired_links_is_noop(monkeypatch):
    db = _db()
    _link(db, lid=1, fresh=True, borrowed=True)
    db.commit()
    monkeypatch.setattr(ps.pan_liveness, "probe_many",
                        lambda items, **kw: pytest.fail("不该发探测请求"))
    out = ps.refresh_src_ttl(db, limit=10, now=NOW)
    assert out["checked"] == 0


def test_preflight_green_resolves_alert(monkeypatch):
    """彩排转绿就摘告警 —— 死锁的核心修复。"""
    from app.services import scheduler as sch

    db = _db()
    db.add(Account(id=4, platform="tieba", label="tieba", nickname="飞鱼知州",
                   state="healthy", enabled=True))
    db.add(Material(id=1, title="标题", body="正文", state="pending"))
    db.add(Alert(kind="preflight_fail", key="4", message="旧的红灯",
                 level="warning", count=2, created_at=NOW, last_at=NOW))
    db.commit()

    t = type("T", (), {"id": 82, "account_id": 4, "material_id": 1,
                       "target_id": None, "retry_count": 0})()

    monkeypatch.setattr("app.services.preflight.inspect",
                        lambda *a, **kw: {"bad": 0, "rows": [], "final_text": ""})
    assert sch._preflight_gate(db, t) is True

    active = db.query(Alert).filter(
        Alert.kind == "preflight_fail", Alert.resolved_at.is_(None)).count()
    assert active == 0, "彩排绿了就该摘告警,不能等发帖成功"
