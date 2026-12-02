# -*- coding: utf-8 -*-
"""赛道路由:总览 / 分派 / 自动建议 / 自定义赛道。

分派是 **L1 级决策**(改变账号人设),必须显式 POST —— 不提供
"一键全自动重排所有号"的接口:静默换赛道 = 人设漂移 = 行为画像自曝,
且会把已养出的垂直画像作废。

★ 自定义赛道(2026-11-17):用户要求"自己设置账号赛道"。分两层 ——
  `POST /api/tracks/define` 建/改赛道本身,`POST /api/tracks/assign`
  把号挪过去。建赛道**不自动分派**:造词是准备动作,分派才动人设。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db.database import session
from app.db.models import Account
from app.services.tracks import (TRACKS, assign, define_track, delete_track,
                                 load_tracks, overview, suggest)

router = APIRouter(prefix="/api/tracks", tags=["tracks"])


class AssignItem(BaseModel):
    account_id: int
    track: str


class AssignIn(BaseModel):
    assignments: list[AssignItem]


class DefineIn(BaseModel):
    name: str
    desc: str = ""
    #: 采集搜索词(带"网盘/资源"限定词)
    keywords: list[str] = Field(default_factory=list)
    #: 干货选题种子
    topics: list[str] = Field(default_factory=list)
    #: ★ 领域识别词 —— 必填至少 1 条,否则素材归不进这个赛道
    patterns: list[str] = Field(default_factory=list)


@router.get("")
def get_overview(db: Session = Depends(session)) -> dict:
    """赛道总览:注册表 + 账号分布 + 库存缺口 + 分派建议。"""
    reg = load_tracks(db)
    return {**overview(db),
            "registry": {k: {"desc": v.desc,
                             "keywords": list(v.keywords),
                             "topics": list(v.topics),
                             "builtin": k in TRACKS}
                         for k, v in reg.items()},
            "suggestion": suggest(db)}


@router.post("/define")
def define(payload: DefineIn, db: Session = Depends(session)) -> dict:
    """新建/更新**自定义**赛道(内置 4 个不可改,随代码演进)。"""
    try:
        return define_track(db, name=payload.name, desc=payload.desc,
                            keywords=payload.keywords, topics=payload.topics,
                            patterns=payload.patterns)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/define/{name}")
def remove(name: str, db: Session = Depends(session)) -> dict:
    """删除自定义赛道。有账号占着会被拒(先换号再删)。"""
    try:
        return delete_track(db, name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/assign")
def assign_tracks(payload: AssignIn, db: Session = Depends(session)) -> dict:
    """批量固定账号赛道。逐条报结果,一条认不得不拖垮整批。"""
    if not payload.assignments:
        raise HTTPException(400, "assignments 为空")
    done: list[dict] = []
    bad: list[dict] = []
    for it in payload.assignments:
        acc = db.get(Account, it.account_id)
        if acc is None:
            bad.append({"account_id": it.account_id, "why": "账号不存在"})
            continue
        try:
            dom = assign(db, acc, it.track)
        except ValueError as exc:
            bad.append({"account_id": it.account_id, "why": str(exc)})
            continue
        done.append({"account_id": acc.id,
                     "label": acc.nickname or acc.label,
                     "track": dom})
    return {"assigned": done, "bad": bad}
