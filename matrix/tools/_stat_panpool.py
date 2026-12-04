# -*- coding: utf-8 -*-
"""临时:停用已死的迅雷旧凭据 #1,并统计各盘型待转存量。"""
import sys
sys.path.insert(0, r"D:\code\zidongfatieyanghao")

from sqlalchemy import select, func
from app.db.database import get_session_factory
from app.db.models import PanAccount, PanLink
from app.services import pan_accounts

with get_session_factory()() as db:
    row = db.get(PanAccount, 1)
    if row is not None and row.kind == "xunlei":
        row.enabled = False
        row.blocked_reason = "refresh_token 已失效(invalid_grant),2026-11-02 重新登录后停用"
        db.add(row)
        db.commit()
        print(f"#1 xunlei 已停用(enabled={row.enabled})")
    # 待转存统计
    pend = pan_accounts.waiting_by_kind(db)
    print(f"待转存(pending/failed): {pend}")
    # 池子最终状态
    print("\n当前可用池:")
    for k in pan_accounts.KINDS:
        live = pan_accounts.pool(db, k)
        print(f"  {k}: " + ", ".join(c.short for c in live))
