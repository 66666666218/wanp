# -*- coding: utf-8 -*-
"""借链(2026-11-24)—— `our_url` 全灭时的过渡通道。

## 现场

读者视角实测:自有链 **430 条 0 条能打开**。
- 夸克 195 条 `41031 分享者用户封禁链接查看受限`(账号 #7 被封分享权限)
- 百度 235 条「百度网盘-链接不存在」

而库里它们全是 `status="done"` —— 老的 `_material_url` 直接 `return pan.our_url`,
死链能一路走到发布接口。这批用例守的是:

- `alive=0` 的自有链**不许**发(哪怕 status=done);
- `alive=1` 也要看判决时间 —— TTL 内才发(链 7/8 在 3 天内死);
- `alive=None`(没探过)放行 —— 不知道 ≠ 坏;
- 借链只认**读者视角**的 `src_alive=1`,且判决必须在 TTL 内;
- 原链标题带同行引流 → 不可借(读者点开第一眼看到的就是这个标题);
- 一条原链只借一次(同一条别人的链被多条帖指向 = 批量刷资源)。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, Material, PanLink  # noqa: E402
from app.services import link_fallback as lf  # noqa: E402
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
    d = dict(origin_url="https://pan.quark.cn/s/orig", our_url="",
             kind="quark", status="done", alive=0, src_alive=1,
             src_title="26考研英语词汇闪过", src_checked_at=datetime.now())
    d.update(kw)
    p = PanLink(**d)
    db.add(p)
    db.commit()
    return p


def _mat(db: Session, pan: PanLink | None = None, domain="考研资料") -> Material:
    m = Material(title="t", body="b", domain=domain, state="pending",
                 pan_link_id=pan.id if pan else None)
    db.add(m)
    db.commit()
    return m


# ---------------------------------------------------------------------------
# 自有链:alive=0 不许发
# ---------------------------------------------------------------------------
def test_dead_own_link_not_used(db: Session) -> None:
    p = _pan(db, our_url="https://pan.quark.cn/s/ours", alive=0,
             src_alive=None)          # 原链也没探过 → 借不到
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url == "" and src == "none"


def test_unknown_alive_still_used(db: Session) -> None:
    """`alive is None`(没探过)要放行 —— 第 ㉗ 条:不知道 ≠ 坏。"""
    p = _pan(db, our_url="https://pan.quark.cn/s/ours", alive=None,
             src_alive=None)
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url == "https://pan.quark.cn/s/ours" and src == "own"


def test_alive_own_link_preferred_over_borrow(db: Session) -> None:
    p = _pan(db, our_url="https://pan.quark.cn/s/ours", alive=1,
             alive_checked_at=datetime.now())
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url.endswith("/ours") and src == "own"


# ---------------------------------------------------------------------------
# 自有链存活判决 TTL（审计 #7）
# ---------------------------------------------------------------------------
def test_stale_own_verdict_not_used(db: Session) -> None:
    """alive=1 但判决过期 → 不发，降级借链。

    实测链 7/8 在 3 天内死；`pan_supply.refresh` 每轮只抽样 12 条，
    几天前的"活"不能当现在的"活"用。
    """
    p = _pan(db, our_url="https://pan.quark.cn/s/ours", alive=1,
             alive_checked_at=datetime.now() - timedelta(hours=13),
             src_alive=None)
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url == "" and src == "none"


def test_own_verdict_without_time_not_used(db: Session) -> None:
    """判活却没记时间 = 数据不完整 → 不发。"""
    p = _pan(db, our_url="https://pan.quark.cn/s/ours", alive=1,
             alive_checked_at=None, src_alive=None)
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url == "" and src == "none"


def test_fresh_own_verdict_survives_ttl_boundary(db: Session) -> None:
    """TTL 边界内要放行 —— 别把"防过期"写成"全拒"。"""
    p = _pan(db, our_url="https://pan.quark.cn/s/ours", alive=1,
             alive_checked_at=datetime.now() - timedelta(hours=11))
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url.endswith("/ours") and src == "own"


# ---------------------------------------------------------------------------
# 借链开关
# ---------------------------------------------------------------------------
def test_borrow_disabled_returns_none(db: Session) -> None:
    p = _pan(db)
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st(pan_borrow_enabled=False))
    assert url == "" and src == "none"


def test_local_borrow_uses_origin(db: Session) -> None:
    """自有链死了但原链活着 → 用原链,并记下借出。"""
    p = _pan(db)
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url == "https://pan.quark.cn/s/orig" and src == "local"
    # `claim` 只 add 不 commit —— 它跑在发布事务里,由调用方提交
    db.commit()
    db.refresh(p)
    assert p.borrow_material_id == m.id


# ---------------------------------------------------------------------------
# 三条硬约束
# ---------------------------------------------------------------------------
def test_stale_verdict_not_borrowable(db: Session) -> None:
    """存活判决过期 → 不可借(借来的链死得比自有链快)。"""
    p = _pan(db, src_checked_at=datetime.now() - timedelta(hours=13))
    ok, why = lf.is_borrowable(p, _st())
    assert not ok and "过期" in why


def test_promo_title_not_borrowable(db: Session) -> None:
    p = _pan(db, src_title="26考研英语【公众号：玉子学习资料】")
    ok, why = lf.is_borrowable(p, _st())
    assert not ok and "引流" in why


def test_dead_src_not_borrowable(db: Session) -> None:
    p = _pan(db, src_alive=0, src_alive_reason="41006 分享不存在")
    ok, why = lf.is_borrowable(p, _st())
    assert not ok and "已死" in why


def test_one_link_one_material(db: Session) -> None:
    """一条原链只借一次:第二条物料挑不到它。"""
    p = _pan(db, borrow_material_id=99)
    m = _mat(db)
    got, why = lf.pick_borrow(db, m, _st())
    assert got is None and "没有可借" in why


# ---------------------------------------------------------------------------
# 跨资源借:赛道要对得上
# ---------------------------------------------------------------------------
def test_pick_borrow_domain_match(db: Session) -> None:
    _pan(db, src_title="26考研英语词汇闪过")
    m = _mat(db, domain="影视")
    got, _why = lf.pick_borrow(db, m, _st())
    assert got is None, "影视素材不该借到考研链"


def test_pick_borrow_same_domain(db: Session) -> None:
    _pan(db, src_title="26考研英语词汇闪过")
    m = _mat(db, domain="考研资料")
    got, _why = lf.pick_borrow(db, m, _st())
    assert got is not None and "考研" in got.src_title


# ---------------------------------------------------------------------------
# 自有链的提取码（2026-11-30）
# ---------------------------------------------------------------------------
def test_own_baidu_link_carries_pwd(db: Session) -> None:
    """百度自有链必须把提取码嵌进 URL。

    裸链读者点开先要输码，而正文里不许再写"提取码:8888"（全平台无链口径）。
    """
    p = _pan(db, kind="baidu", our_url="https://pan.baidu.com/s/1abc",
             pwd="8888", alive=1, alive_checked_at=datetime.now())
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url == "https://pan.baidu.com/s/1abc?pwd=8888" and src == "own"


def test_own_link_without_pwd_unchanged(db: Session) -> None:
    """夸克大多不需要码 —— 没有 pwd 就不许凭空拼一个 `?pwd=`。"""
    p = _pan(db, our_url="https://pan.quark.cn/s/ours", pwd="",
             alive=1, alive_checked_at=datetime.now())
    m = _mat(db, p)
    url, src = lf.link_of(db, m, _st())
    assert url == "https://pan.quark.cn/s/ours" and src == "own"


def test_pwd_not_duplicated(db: Session) -> None:
    """URL 里已经有 pwd 就不再追加。"""
    p = _pan(db, kind="baidu", our_url="https://pan.baidu.com/s/1abc?pwd=6666",
             pwd="8888", alive=1, alive_checked_at=datetime.now())
    m = _mat(db, p)
    url, _src = lf.link_of(db, m, _st())
    assert url.count("pwd=") == 1


# ---------------------------------------------------------------------------
# 悬空 CTA 闸（2026-12-01）—— 正文承诺资源却没链
# ---------------------------------------------------------------------------
def _mat_body(db: Session, body: str, pan: PanLink | None = None) -> Material:
    m = Material(title="t", body=body, domain="考研资料", state="pending",
                 pan_link_id=pan.id if pan else None)
    db.add(m)
    db.commit()
    return m


def test_promise_without_link_is_blocked(db: Session) -> None:
    """#68/#93/#94 现场:写了"需要的自取"却一条链都没绑。"""
    m = _mat_body(db, "这些我按地区整理好了，需要的拿走。")
    bad, why = lf.promised_link_missing(db, m, _st())
    assert bad is True and "无可用链接" in why


def test_promise_with_link_is_ok(db: Session) -> None:
    """同样的承诺话术,借到链就不算悬空。"""
    p = _pan(db)                       # origin_url 活着 → 可借
    m = _mat_body(db, "整理好了，需要的自取。", p)
    bad, _why = lf.promised_link_missing(db, m, _st())
    assert bad is False


def test_plain_info_post_not_blocked(db: Session) -> None:
    """纯信息帖(#90/#91/#92)没有任何获取承诺,不受影响。"""
    m = _mat_body(db, "二战不是重复一遍，是把一战的资料重新过筛。")
    bad, _why = lf.promised_link_missing(db, m, _st())
    assert bad is False


def test_promise_regex_variants(db: Session) -> None:
    """常见承诺话术都要抓,但内容词('整理历年真题')不能误伤。"""
    hits = ("整理好了，需要的自取", "需要的领取", "资料在楼下评论",
            "需要的自己下载", "打包好啦自取吧")
    for text in hits:
        assert lf._PROMISE_RE.search(text), f"漏抓:{text}"
    for text in ("我整理了历年真题的考点", "这份真题我按章节理了一遍"):
        assert not lf._PROMISE_RE.search(text), f"误伤:{text}"


def test_publish_gate_blocks_promise_without_link(db: Session, monkeypatch) -> None:
    """发布闸 ensure_link_ready 对悬空 CTA 必须拦下(不罚号)。"""
    from app.services import publisher

    m = _mat_body(db, "整理好了，需要的自取。")
    ok, why = publisher.ensure_link_ready(db, m, _st())
    assert ok is False and "无可用链接" in why
