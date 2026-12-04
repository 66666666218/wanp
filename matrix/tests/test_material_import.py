# -*- coding: utf-8 -*-
"""自有素材导入（`POST /api/pipeline/materials/import`，2026-11-23）。

来源是**用户自己的内容**（自己的库、自己的稿），不是采来的帖子 —— 所以不能
走 `/rewrite`（那条路会 LLM 仿写 + 打零宽，把本来合规的表述改出导流词）。

这一组钉的是"什么该进池、什么该被挡在门外"，每条对应一个真实风险：

1. 太短的正文发出去就是灌水（`body_quality` 的 `bad` 级）；
2. 高危词（加微信 / 包过 / 全网最）是平台红线，命中即拒，别赌审核；
3. 引流手法（"私信发资源"）同理；
4. **同一段文字从两个号发出去**是最容易被一锅端的特征 —— 与近 24h 素材
   撞车必须拒，批内两条互撞也要拒；
5. `dry_run` 只体检不落库（导入前先看会被拒几条）。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.api.pipeline import ImportIn, ImportItem, import_materials  # noqa: E402
from app.db.models import Base, Material  # noqa: E402

BODY = ("去年这个时候我也在纠结择校，后来发现真正决定成败的不是学校牌子，"
        "而是你能不能把专业课的参考书吃透三遍。我把三年的真题按章节拆开，"
        "哪些是年年考、哪些是隔年考，一目了然。")


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def _run(db: Session, items: list[dict], dry_run: bool = False) -> dict:
    return import_materials(ImportIn(items=[ImportItem(**i) for i in items],
                                     dry_run=dry_run), db)


def test_happy_path_creates_pending_material(db: Session) -> None:
    r = _run(db, [{"title": "择校三个误区", "body": BODY,
                   "domain": "考研资料", "platform": "zhihu", "persona": "随性"}])
    assert r["created"] == 1 and not r["rejected"]
    m = db.scalars(select(Material)).one()
    assert m.state == "pending"
    assert m.platform_hint == "zhihu"
    assert m.domain == "考研资料"
    assert m.persona == "随性"


def test_body_is_not_obfuscated_at_import(db: Session) -> None:
    """★ 零宽是**发布时**打的。入库就打 = 发布时再打一层，密度翻倍。"""
    _run(db, [{"title": "t", "body": BODY}])
    m = db.scalars(select(Material)).one()
    assert m.body == BODY


def test_too_short_rejected(db: Session) -> None:
    r = _run(db, [{"title": "短", "body": "太短了"}])
    assert r["created"] == 0
    assert "字符" in r["rejected"][0]["reason"]


def test_empty_body_rejected(db: Session) -> None:
    r = _run(db, [{"title": "空", "body": "   "}])
    assert r["rejected"][0]["reason"] == "正文为空"


def test_risky_word_rejected(db: Session) -> None:
    r = _run(db, [{"title": "资料", "body": BODY + "加微信我发你。"}])
    assert r["created"] == 0
    assert "高危词" in r["rejected"][0]["reason"]


def test_funnel_trick_rejected(db: Session) -> None:
    r = _run(db, [{"title": "资料", "body": BODY + "需要的话私信发资源。"}])
    assert r["created"] == 0
    assert "引流" in r["rejected"][0]["reason"]


def test_duplicate_of_recent_material_rejected(db: Session) -> None:
    db.add(Material(title="旧", body=BODY, domain="考研资料", state="used",
                    created_at=datetime.now()))
    db.commit()
    r = _run(db, [{"title": "新", "body": BODY}])
    assert r["created"] == 0
    assert "过于相似" in r["rejected"][0]["reason"]


def test_duplicate_inside_same_batch_rejected(db: Session) -> None:
    r = _run(db, [{"title": "a", "body": BODY}, {"title": "b", "body": BODY}])
    assert r["created"] == 1
    assert r["rejected"][0]["index"] == 1


def test_dry_run_writes_nothing(db: Session) -> None:
    r = _run(db, [{"title": "t", "body": BODY}], dry_run=True)
    assert r["dry_run"] is True and r["created"] == 0
    assert db.scalars(select(Material)).all() == []


def test_unknown_platform_rejected(db: Session) -> None:
    r = _run(db, [{"title": "t", "body": BODY, "platform": "douyin"}])
    assert r["created"] == 0
    assert "未知平台" in r["rejected"][0]["reason"]


def test_blank_platform_means_generic(db: Session) -> None:
    r = _run(db, [{"title": "t", "body": BODY, "platform": ""}])
    assert r["created"] == 1
    assert db.scalars(select(Material)).one().platform_hint == ""


def test_domain_inferred_when_missing(db: Session) -> None:
    _run(db, [{"title": "t", "body": BODY}])
    assert db.scalars(select(Material)).one().domain != ""
