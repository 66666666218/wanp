# -*- coding: utf-8 -*-
"""只读:待发素材 -> 盘链 的对应关系与链状态(2026-11-30)。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                          # noqa: E402

from app.db.database import get_session_factory        # noqa: E402
from app.db.models import Material, PanLink            # noqa: E402


def main() -> int:
    with get_session_factory()() as db:
        mats = db.execute(
            select(Material).where(Material.state.in_(("pending", "ready", "new")))
            .order_by(Material.id)
        ).scalars().all()
        print(f"待发素材 {len(mats)} 条\n")
        for m in mats:
            link = db.get(PanLink, m.pan_link_id) if m.pan_link_id else None
            if link is None:
                print(f"#{m.id:<4} {m.platform_hint or '-':<6} {(m.domain or '-')[:12]:<14} "
                      f"【无盘链】 标题={(m.title or '')[:26]}")
                continue
            print(f"#{m.id:<4} {m.platform_hint or '-':<6} {(m.domain or '-')[:12]:<14} "
                  f"link#{link.id:<5} status={link.status:<9} alive={link.alive} "
                  f"url={'有' if link.our_url else '空'} kind={link.kind} "
                  f"reason={(link.alive_reason or link.dead_reason or '-')[:34]}")
            print(f"      标题={(m.title or '')[:40]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
