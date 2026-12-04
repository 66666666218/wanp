# -*- coding: utf-8 -*-
"""资源供给:链接会自己死,得有人每天真的去打开它(2026-11-23)。

## 现场

`pan_health` 一直在报绿,而实际状态是:

1. **账号假绿**:`pan_accounts` 里 #7 `blocked=0`,但 `blocked_reason` 写着
   「41030 当前用户封禁转存功能受限」。`capacity` 只看 blocked 位 → "有号在用"
   照报 ok,转存却一条都成不了,`failed` 堆到 949 条。
2. **已发链从不复检**:抽样实测死率 83%~100%,死因 `41031 分享者用户封禁`。
   而导航页(`gen_nav_site`)把它们全列着 —— 知乎帖 CTA 全指那里。

## 这批用例守的几条

- 夸克的判决在 body `code` 里(HTTP 恒 200),不能只看状态码;
- 百度死链的措辞是「链接不存在」,**HTTP 也是 200**,而且正文里没有
  「你访问的页面不存在」这种想当然的话;
- 迅雷分享页是 SPA 外壳 —— 有效链和伪造 id 返回同一份 HTML,
  **页面没有区分力,必须返回"未知"**,不许猜成 True;
- 未知 ≠ 死:网络异常记 None,下轮再查;
- `blocked=0` + 原因含"封禁" 也算不可用(这是本次要修的假绿)。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, PanAccount, PanLink  # noqa: E402
from app.infra import pan_liveness as pl  # noqa: E402
from app.services import pan_supply as ps  # noqa: E402


# ---------------------------------------------------------------------------
# 盘型识别
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("url,kind", [
    ("https://pan.quark.cn/s/abc123", "quark"),
    ("https://pan.baidu.com/s/1AbCdEf", "baidu"),
    ("https://pan.xunlei.com/s/VP4O?pwd=42bx", "xunlei"),
    ("https://www.aliyundrive.com/s/xyz", "alipan"),
    ("https://pan.uc.cn/s/abc", "uc"),
    ("https://example.com/x", ""),
    ("", ""),
])
def test_kind_of(url: str, kind: str) -> None:
    assert pl.kind_of(url) == kind


# ---------------------------------------------------------------------------
# 夸克:判决在 body 的 code 里
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, payload, status=200, text=""):
        self._payload = payload
        self.status_code = status
        self.text = text

    def json(self):
        return self._payload


def _patch_quark(monkeypatch, payload):
    from curl_cffi import requests as creq

    monkeypatch.setattr(creq, "post", lambda *a, **kw: _Resp(payload))


def test_quark_alive_when_code_zero(monkeypatch) -> None:
    _patch_quark(monkeypatch, {"code": 0, "data": {"title": "26考研数学真题"}})
    ok, why = pl.probe("https://pan.quark.cn/s/abc123")
    assert ok is True
    assert "26考研数学真题" in why


def test_quark_41031_is_dead(monkeypatch) -> None:
    """分享者被封 —— 实测占死因绝大多数,且 HTTP 是 200。"""
    _patch_quark(monkeypatch, {"code": 41031, "message": "分享者用户封禁链接查看受限"})
    ok, why = pl.probe("https://pan.quark.cn/s/abc123")
    assert ok is False
    assert "41031" in why


def test_quark_41030_is_our_account_banned(monkeypatch) -> None:
    _patch_quark(monkeypatch, {"code": 41030, "message": "当前用户封禁转存功能受限"})
    ok, why = pl.probe("https://pan.quark.cn/s/abc123")
    assert ok is False
    assert "41030" in why


def test_quark_network_error_is_unknown(monkeypatch) -> None:
    """探针自己失败不许当"死链" —— 一次抖动不能把整库判废。"""
    from curl_cffi import requests as creq

    def _boom(*a, **kw):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(creq, "post", _boom)
    ok, why = pl.probe("https://pan.quark.cn/s/abc123")
    assert ok is None
    assert "探测失败" in why


def test_quark_unknown_code_still_dead_but_reports_code(monkeypatch) -> None:
    _patch_quark(monkeypatch, {"code": 49999, "message": "???"})
    ok, why = pl.probe("https://pan.quark.cn/s/abc123")
    assert ok is False
    assert "49999" in why


# ---------------------------------------------------------------------------
# 百度:HTTP 200 + 标题「链接不存在」
# ---------------------------------------------------------------------------
def _patch_get(monkeypatch, text, status=200):
    from curl_cffi import requests as creq

    monkeypatch.setattr(creq, "get",
                        lambda *a, **kw: _Resp({}, status=status, text=text))


def test_baidu_dead_by_title(monkeypatch) -> None:
    """实测真身:`<title>百度网盘-链接不存在</title>`、HTTP 200。"""
    _patch_get(monkeypatch, "<html><title>百度网盘-链接不存在</title></html>")
    ok, why = pl.probe("https://pan.baidu.com/s/1abc")
    assert ok is False
    assert "不存在" in why


def test_baidu_dead_by_body_marker(monkeypatch) -> None:
    _patch_get(monkeypatch, "<html><title>百度网盘</title>分享的文件已经被取消</html>")
    ok, why = pl.probe("https://pan.baidu.com/s/1abc")
    assert ok is False


def test_baidu_normal_page_is_alive(monkeypatch) -> None:
    _patch_get(monkeypatch, "<html><title>百度网盘-请输入提取码</title>请输入提取码</html>")
    ok, why = pl.probe("https://pan.baidu.com/s/1abc")
    assert ok is True


def test_baidu_5xx_no_marker_is_unknown(monkeypatch) -> None:
    _patch_get(monkeypatch, "<html><title>502</title></html>", status=502)
    ok, _ = pl.probe("https://pan.baidu.com/s/1abc")
    assert ok is None


# ---------------------------------------------------------------------------
# 迅雷:页面没有区分力 → 永远"未知"
# ---------------------------------------------------------------------------
def test_xunlei_never_guesses(monkeypatch) -> None:
    """有效链与伪造 id 返回同一份 SPA 外壳(实测 298,977 字节、标题「迅雷」)。

    以前这类分支 fall through 到 True,"没实现"被读成"验过了"。
    """
    _patch_get(monkeypatch, "<html><title>迅雷</title>...</html>")
    ok, why = pl.probe("https://pan.xunlei.com/s/VP4OMey244wMG8gIVn25u3-HA1")
    assert ok is None
    assert "未接入" in why


# ---------------------------------------------------------------------------
# 账号可用性:blocked=0 但原因写着封禁 → 不可用(本次要修的假绿)
# ---------------------------------------------------------------------------
@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


def _acc(db: Session, **kw) -> PanAccount:
    row = PanAccount(kind=kw.pop("kind", "quark"), enabled=kw.pop("enabled", 1),
                     blocked=kw.pop("blocked", 0),
                     blocked_reason=kw.pop("reason", ""),
                     created_at=datetime.now())
    db.add(row)
    db.commit()
    return row


def test_account_banned_but_not_flagged_is_blocked(db: Session) -> None:
    row = _acc(db, reason="QuarkError: 夸克接口失败(41030): 当前用户封禁转存功能受限")
    assert ps.account_state(row) == "blocked"
    assert ps.usable_accounts(db) == []


def test_account_full_is_blocked(db: Session) -> None:
    row = _acc(db, kind="baidu", reason="空间将满(剩 0MB)")
    assert ps.account_state(row) == "blocked"


def test_account_disabled_is_off(db: Session) -> None:
    row = _acc(db, enabled=0)
    assert ps.account_state(row) == "off"


def test_account_clean_is_ok(db: Session) -> None:
    row = _acc(db, kind="xunlei")
    assert ps.account_state(row) == "ok"


# ---------------------------------------------------------------------------
# 供给汇总
# ---------------------------------------------------------------------------
_SEQ = {"n": 0}


def _link(db: Session, *, status="done", alive=None, created=None, url="") -> PanLink:
    _SEQ["n"] += 1
    row = PanLink(origin_url=f"https://pan.quark.cn/s/origin{_SEQ['n']}",
                  our_url=url or "https://pan.quark.cn/s/ours",
                  kind="quark", status=status, alive=alive,
                  created_at=created or datetime.now(),
                  alive_checked_at=datetime.now() if alive is not None else None)
    db.add(row)
    db.commit()
    return row


def test_summary_down_when_no_usable_account(db: Session) -> None:
    _acc(db, reason="封禁转存")
    _link(db, alive=1)
    s = ps.summary(db)
    assert s["verdict"] == "down"
    assert s["ok"] is False
    assert "没有可转存" in s["note"]


def test_summary_counts_dead_rate(db: Session) -> None:
    _acc(db)
    _link(db, alive=1)
    _link(db, alive=0)
    _link(db, alive=0)
    s = ps.summary(db)
    assert s["links"]["alive"] == 1
    assert s["links"]["dead"] == 2
    assert s["links"]["dead_rate"] == pytest.approx(66.7, abs=0.1)
    assert s["verdict"] == "ok"


def test_summary_all_dead_is_explicit(db: Session) -> None:
    """全死必须说成"空头支票",不能只给个 0。"""
    _acc(db)
    a = _link(db, alive=0)
    b = _link(db, alive=0, url="https://pan.quark.cn/s/ours2")
    assert a.id != b.id
    s = ps.summary(db)
    assert s["links"]["alive"] == 0
    assert "空头支票" in s["note"]


def test_summary_unknown_is_not_zero_percent(db: Session) -> None:
    """没探过 → dead_rate 是 None,而不是 0%(0% 会被读成"全活")。"""
    _acc(db)
    _link(db, alive=None)
    s = ps.summary(db)
    assert s["links"]["dead_rate"] is None
    assert "还没探过" in s["note"]


def test_summary_stale_flag(db: Session) -> None:
    _acc(db)
    _link(db, alive=1)
    s = ps.summary(db)
    assert s["links"]["stale"] is False     # 刚写过 alive_checked_at
    lk = db.query(PanLink).first()
    lk.alive_checked_at = datetime.now() - timedelta(hours=40)
    db.commit()
    assert ps.summary(db)["links"]["stale"] is True


def test_refresh_picks_new_and_stale(db: Session, monkeypatch) -> None:
    """抽样必须同时覆盖"新链"和"最久没查的" —— 只抽一边会得出错的结论。"""
    _acc(db)
    fresh = _link(db, alive=None, created=datetime.now(),
                  url="https://pan.quark.cn/s/fresh")
    old = _link(db, alive=None, created=datetime.now() - timedelta(days=30),
                url="https://pan.quark.cn/s/old")
    old.alive_checked_at = datetime.now() - timedelta(days=20)
    db.commit()

    seen: list[str] = []

    def _fake(items, **kw):
        out = []
        for it in items:
            seen.append(it["url"])
            out.append({"url": it["url"], "alive": False, "reason": "分享者被封禁(41031)"})
        return out

    monkeypatch.setattr(pl, "probe_many", _fake)
    res = ps.refresh(db, limit=2, interval=0)
    assert res["checked"] == 2
    assert res["dead"] == 2
    assert any("fresh" in u for u in seen)
    assert any("old" in u for u in seen)
    db.refresh(fresh)
    assert fresh.alive == 0
    assert "41031" in fresh.alive_reason


def test_refresh_clears_previous_verdict_on_unknown(db: Session, monkeypatch) -> None:
    """本轮探不到 → 标记退回未知,不能留着上一轮的"活"。"""
    _acc(db)
    row = _link(db, alive=1)
    monkeypatch.setattr(pl, "probe_many",
                        lambda items, **kw: [{"url": items[0]["url"], "alive": None,
                                              "reason": "探测失败:timeout"}])
    ps.refresh(db, limit=1, interval=0)
    db.refresh(row)
    assert row.alive is None
    assert "timeout" in row.alive_reason


def test_refresh_skips_non_published_links(db: Session, monkeypatch) -> None:
    """只探真会发出去的链(done/reused);失败和待转存的探了没意义。"""
    _acc(db)
    _link(db, status="failed", alive=None)
    _link(db, status="pending", alive=None)
    called = {"n": 0}

    def _fake(items, **kw):
        called["n"] += 1
        return [{"url": i["url"], "alive": True, "reason": "可用"} for i in items]

    monkeypatch.setattr(pl, "probe_many", _fake)
    res = ps.refresh(db, limit=5, interval=0)
    assert res["checked"] == 0
    assert called["n"] == 0
