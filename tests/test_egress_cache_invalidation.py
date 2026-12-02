# -*- coding: utf-8 -*-
"""换代理即失效探针缓存（审计 #8 回归）。

## 现场
`guest:{id}` / `origin:{id}` 缓存 TTL 600s。`bind_proxy` 换线时刷新了
登录 IP 基准，却没清这两个键；只有 `seal_login()` 清。于是换到脏出口后
10 分钟内，发帖门禁仍拿旧出口的 ok 放行 —— 每段都是真实写请求。

本测试用内存库 + monkeypatch 掉 `record_login_ip`，**不发真实网络请求**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, Base  # noqa: E402
from app.infra import egress  # noqa: E402


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    s.add(Account(id=1, platform="weibo", label="出口测试号", enabled=True))
    s.commit()
    yield s
    s.close()


def _seed_cache(acc_id: int) -> None:
    # 塞一条"旧出口干净"的结论（结构与 _PROBE_CACHE 一致）
    egress._PROBE_CACHE[f"origin:{acc_id}"] = (1e12, (True, "旧出口 ok"))
    egress._PROBE_CACHE[f"guest:{acc_id}"] = (1e12, (True, "旧出口 ok"))


def test_bind_new_proxy_clears_cache(db: Session, monkeypatch) -> None:
    monkeypatch.setattr(egress, "record_login_ip", lambda db, aid: "")
    _seed_cache(1)
    assert "origin:1" in egress._PROBE_CACHE

    egress.bind_proxy(db, 1, "http://user:pass@1.2.3.4:8080")

    assert "origin:1" not in egress._PROBE_CACHE
    assert "guest:1" not in egress._PROBE_CACHE


def test_same_proxy_idempotent_keeps_cache(db: Session, monkeypatch) -> None:
    """幂等绑同线不该清缓存 —— 出口没变，旧结论仍然有效。"""
    monkeypatch.setattr(egress, "record_login_ip", lambda db, aid: "")
    url = "http://user:pass@5.6.7.8:8080"
    egress.bind_proxy(db, 1, url)          # 先绑上
    _seed_cache(1)
    egress.bind_proxy(db, 1, url)          # 同线重复绑
    assert "origin:1" in egress._PROBE_CACHE, "同线幂等不该失效缓存"


def test_unbind_clears_cache(db: Session, monkeypatch) -> None:
    monkeypatch.setattr(egress, "record_login_ip", lambda db, aid: "")
    egress.bind_proxy(db, 1, "http://user:pass@9.9.9.9:8080")
    _seed_cache(1)
    egress.unbind_proxy(db, 1)
    assert "origin:1" not in egress._PROBE_CACHE
    assert "guest:1" not in egress._PROBE_CACHE
