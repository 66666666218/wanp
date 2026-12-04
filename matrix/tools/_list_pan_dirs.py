# -*- coding: utf-8 -*-
"""只读:盘内目录清单(判断"我们盘里还剩下哪些能发的资源")。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                            # noqa: E402

from app.db.database import get_session_factory          # noqa: E402
from app.db.models import PanFile                        # noqa: E402


def main() -> int:
    with get_session_factory()() as db:
        rows = db.scalars(
            select(PanFile).where(PanFile.is_dir.is_(True)).order_by(PanFile.path)
        ).all()
        print(f"目录条目 {len(rows)}\n")
        for r in rows:
            print(f"[{r.kind}] {r.path}  fs_id={r.fs_id[:18]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
