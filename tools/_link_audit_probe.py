# -*- coding: utf-8 -*-
"""存量盘链抽查(只读):看看有多少条链接的 title 带着别人的公众号。

只跑 `inspect_share`,不打任何写接口,不碰库。
"""
from __future__ import annotations

import sys

from sqlalchemy import select

from app.db.database import get_session_factory
from app.db.models import Material, PanLink
from app.services.pan_bridge import inspect_share


def main() -> int:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    with get_session_factory()() as db:
        rows = db.execute(
            select(PanLink).where(PanLink.our_url != "")
            .order_by(PanLink.id.desc()).limit(limit)).scalars().all()
        used = {m.pan_link_id for m in db.execute(
            select(Material).where(Material.pan_link_id.is_not(None))).scalars()}
        stat = {"ok": 0, "dirty": 0, "dead": 0, "unknown": 0}
        for p in rows:
            info = inspect_share(p.our_url, db=db)
            st = info["state"]
            stat[st] = stat.get(st, 0) + 1
            tag = "被素材引用" if p.id in used else "-"
            print(f"#{p.id:<5} {st:<8} {tag:<8} {str(info.get('title') or info.get('reason'))[:52]}")
        print("---")
        print("汇总:", stat, f"(抽查 {len(rows)} 条)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
