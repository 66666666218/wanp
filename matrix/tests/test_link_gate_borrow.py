# -*- coding: utf-8 -*-
"""彩排/发布两处"盘链闸"必须与 `link_fallback.link_of` **同源**(2026-11-30)。

## 修的是什么
2026-11-24 借链通道接通时就知道有个坑:`Gate.check` 在原链可借时放行,
但 `preflight.check_pan_link`(L3) 和 `publisher.ensure_link_ready` 只验
`our_url`,死了就判 BAD / 拦下 —— 借链形同虚设。

现场后果:430 条自有链 `alive=0`,待发素材一条都过不去 L3,彩排全红;
人照着红灯去"换链",而盘里根本转不进新资源(配额 25598%)。

判据统一后:
- 自有链活 → 走原名/脏链检查(原逻辑不变);
- 自有链死、原链可借 → **WARN 放行**(帖子真能发、读者真能打开);
- 两条都不可用 → BAD(这时候红灯是对的)。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, Material, PanLink  # noqa: E402
from app.services import preflight  # noqa: E402
from app.services.publisher import ensure_link_ready  # noqa: E402
from config.settings import Settings  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def _st(**kw) -> Settings:
    base = dict(pan_borrow_enabled=True, pan_borrow_ttl_h=12)
    base.update(kw)
    return Settings(**base)


def _pan(db: Session, **kw) -> PanLink:
    d = dict(origin_url="https://pan.quark.cn/s/orig", our_url="https://pan.quark.cn/s/ours",
             kind="quark", status="done", alive=0, src_alive=1,
             src_title="26考研英语词汇闪过", src_checked_at=datetime.now())
    d.update(kw)
    p = PanLink(**d)
    db.add(p)
    db.commit()
    return p


def _mat(db: Session, pan: PanLink | None) -> Material:
    m = Material(title="t", body="b", domain="考研资料", state="pending",
                 pan_link_id=pan.id if pan else None)
    db.add(m)
    db.commit()
    return m


def _level(rows: list[dict]) -> str:
    return rows[0].get("level") or ""


# ---------------------------------------------------------------------------
# 彩排 L3
# ---------------------------------------------------------------------------
def test_preflight_warns_when_borrow_available(db: Session) -> None:
    """自有链死 + 原链可借 → 只是 WARN(发布真能用原链)。"""
    p = _pan(db)
    m = _mat(db, p)
    rows = preflight.check_pan_link(db, m, _st())
    assert _level(rows) == preflight.WARN, rows
    assert "原链" in (rows[0].get("detail") or "")


def test_preflight_bad_when_nothing_usable(db: Session) -> None:
    """自有链死 + 原链也借不到 → BAD(这时红灯是对的)。"""
    p = _pan(db, src_alive=0, src_alive_reason="41006 分享不存在")
    m = _mat(db, p)
    rows = preflight.check_pan_link(db, m, _st())
    assert _level(rows) == preflight.BAD, rows


def test_preflight_ok_for_own_live(db: Session, monkeypatch) -> None:
    """自有链活 → 交给原逻辑(夸克走 inspect)。

    ★ 必须 mock:真 `inspect_share` 会打网络,假 URL 一律回
      `41006 分享不存在` ⇒ 测试变成"网盘通不通"的探测,不是这条路线的判据。
    """
    from app.services import pan_bridge

    monkeypatch.setattr(pan_bridge, "inspect_share",
                        lambda *a, **kw: {"state": pan_bridge.LINK_OK, "title": "26考研英语词汇闪过"})
    p = _pan(db, alive=1, alive_checked_at=datetime.now())
    m = _mat(db, p)
    rows = preflight.check_pan_link(db, m, _st())
    assert _level(rows) == preflight.OK, rows


# ---------------------------------------------------------------------------
# 发布闸
# ---------------------------------------------------------------------------
def test_publish_gate_allows_borrow(db: Session) -> None:
    """发布闸在原链可借时必须放行 —— 否则借链通道等于不存在。"""
    p = _pan(db)
    m = _mat(db, p)
    ok, why = ensure_link_ready(db, m, _st())
    assert ok and why == ""


def test_publish_gate_blocks_when_nothing_usable(db: Session) -> None:
    p = _pan(db, src_alive=0)
    m = _mat(db, p)
    ok, why = ensure_link_ready(db, m, _st())
    assert not ok and "失效" in why


def test_publish_gate_passes_without_link(db: Session) -> None:
    m = _mat(db, None)
    ok, why = ensure_link_ready(db, m, _st())
    assert ok and why == ""
