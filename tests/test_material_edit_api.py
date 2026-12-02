# -*- coding: utf-8 -*-
"""逐条编辑物料（2026-11-27 用户"三项都做"第三项）。

钉的坑：
1. 列表接口只回 `body_len`,编辑必须单开按 id 取全文的接口。
2. 动态路由 `/materials/{id}` 放在 `/materials/risk-audit` **前面**会
   抢先匹配,int 转换失败直接 422 —— 静态路由必须先注册。
3. 编辑保存复用导入的四道闸,但**刻意不查重**:微调自己的稿不该被
   "和原来的自己太像"拒掉。
4. 正文一改,旧的规则分/LLM 分必须作废,留着旧分比没分更骗人。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.api.pipeline import MaterialEditIn, edit_material  # noqa: E402
from app.api.views import material_detail  # noqa: E402
from app.db.models import Base, Material  # noqa: E402

GOOD = ("去年备考踩过一个坑：一直拿空白草稿纸模考，上考场才发现答题卡"
        "涂卡区、大题框线位置完全没概念，政治大题写串行，白白丢分。"
        "后来我把近十年真题按套整理，每周日掐表做，写完对照格子看哪里挤了。")


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def _material(db, body=GOOD, score=91):
    m = Material(title="考研答题卡合集", body=body, domain="考研资料",
                 platform_hint="weibo", llm_score=score,
                 llm_reasons='["旧理由"]')
    db.add(m)
    db.commit()
    return m


def test_detail_returns_full_body(db):
    m = _material(db)
    d = material_detail(m.id, db)
    assert d["body"] == GOOD
    assert d["title"] == "考研答题卡合集"
    assert material_detail(9999, db) == {}


def test_edit_saves_and_invalidates_scores(db):
    m = _material(db)
    new_body = GOOD + "按科目分了下，英语一和英语二分开。"
    out = edit_material(m.id, MaterialEditIn(title="新标题", body=new_body), db)
    assert out["saved"] is True
    assert "score" in out["quality"]
    db.refresh(m)
    assert m.title == "新标题"
    assert m.body == new_body
    assert m.llm_score is None, "正文改了旧 AI 分必须作废"
    assert m.llm_reasons == ""


def test_edit_rejects_empty_and_dangerous(db):
    m = _material(db)
    with pytest.raises(HTTPException) as e:
        edit_material(m.id, MaterialEditIn(title="x", body=""), db)
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        edit_material(m.id, MaterialEditIn(title="x", body=GOOD + "加我微信领资料"), db)
    assert e.value.status_code == 400


def test_edit_keeps_optional_fields_when_not_provided(db):
    m = _material(db)
    edit_material(m.id, MaterialEditIn(title="标题", body=GOOD), db)
    db.refresh(m)
    assert m.domain == "考研资料"
    assert m.platform_hint == "weibo"


def test_static_route_not_shadowed_by_dynamic():
    """`/materials/risk-audit` 必须还是静态路由,不能被 {id} 吃掉。"""
    from app.api.views import router

    paths = [getattr(r, "path", "") for r in router.routes]
    idx_dynamic = paths.index("/api/materials/{material_id}")
    idx_audit = paths.index("/api/materials/risk-audit")
    assert idx_audit < idx_dynamic
