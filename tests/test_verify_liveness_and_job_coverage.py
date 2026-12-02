# -*- coding: utf-8 -*-
"""发帖前验活不许假绿 + 作业心跳判据不许漏登记（审计 #3/#4 回归）。

全内存库 + monkeypatch，**不发真实网盘/平台请求，不碰账号**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, PanLink  # noqa: E402
from app.services import pan_bridge  # noqa: E402
from app.services.job_status import _JOB_INTERVALS, check_coverage  # noqa: E402
from config.settings import Settings  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def _pan(db: Session, kind: str) -> PanLink:
    p = PanLink(kind=kind, origin_url="https://pan.example.com/s/orig",
                our_url=f"https://pan.example.com/s/x{kind}", status="done")
    db.add(p)
    db.commit()
    return p


def _st() -> Settings:
    return Settings(pan_verify_enabled=True, pan_verify_ttl_h=24,
                    pan_verify_content=False)


@pytest.mark.parametrize("kind", ["baidu", "xunlei"])
def test_dead_page_fails_verify(db: Session, monkeypatch, kind: str) -> None:
    """死链页 HTTP 200 但标题「链接不存在」→ 必须拦，不能 HEAD <400 放行。"""
    called: list[str] = []
    monkeypatch.setattr(
        "app.infra.pan_liveness.probe",
        lambda url, pwd="", timeout=15: (called.append(url) or
                                         (False, "分享页标题:百度网盘-链接不存在")))
    p = _pan(db, kind)
    ok, why = pan_bridge.verify(db, p, _st(), force=True)
    assert not ok and "链接不存在" in why
    assert called, "必须走三态探针，不是裸 HEAD"


@pytest.mark.parametrize("kind", ["baidu", "xunlei"])
def test_unprobeable_fails_closed(db: Session, monkeypatch, kind: str) -> None:
    """探不通（None）按"不确定不通过"，绝不当通过。"""
    monkeypatch.setattr(
        "app.infra.pan_liveness.probe",
        lambda url, pwd="", timeout=15: (None, "探测失败:超时"))
    p = _pan(db, kind)
    ok, why = pan_bridge.verify(db, p, _st(), force=True)
    assert not ok and "探不通" in why


def test_live_page_passes_verify(db: Session, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.infra.pan_liveness.probe",
        lambda url, pwd="", timeout=15: (True, "页面正常(未发现死链标记)"))
    p = _pan(db, "baidu")
    ok, _why = pan_bridge.verify(db, p, _st(), force=True)
    assert ok, "没证据说它死 → 放行（判据只证死不证活，别误杀）"


def test_acctcheck_registered_in_intervals() -> None:
    assert "acctcheck" in _JOB_INTERVALS, "账号体检停了既不报警也不上看板"


def test_coverage_self_check() -> None:
    from app.services.scheduler import JOBS

    missing = check_coverage([j[0] for j in JOBS])
    assert missing == [], f"注册了却没心跳判据的作业:{missing}"
