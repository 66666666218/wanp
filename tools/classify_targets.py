#!/usr/bin/env python3
"""给 targets 表打领域标签(2026-11-04 领域错配治理)。

用法:
    python -X utf8 tools/classify_targets.py            # 预览(不写库)
    python -X utf8 tools/classify_targets.py --apply    # 实际写库

- 只处理 tieba 平台的目标位(吧名 → app.infra.domains.classify_forum)
- 幂等:可重复跑,只更新与现值不同的行
- 采集器(harvester)采到新吧后重跑一次即可补标
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.infra.domains import classify_forum  # noqa: E402


def main() -> int:
    apply = "--apply" in sys.argv
    from app.db.database import get_session_factory
    from app.db.models import Target
    from sqlalchemy import select

    db = get_session_factory()()
    rows = db.scalars(select(Target).where(Target.platform == "tieba")).all()
    changed: list[tuple[int, str, str, str]] = []
    dist: dict[str, int] = {}
    for t in rows:
        dom = classify_forum(t.key)
        dist[dom] = dist.get(dom, 0) + 1
        if (t.domain or "") != dom:
            changed.append((t.id, t.key, t.domain or "(空)", dom))
            t.domain = dom
    print(f"tieba 目标位共 {len(rows)} 个,领域分布: {dist}")
    print(f"需更新 {len(changed)} 行:")
    for tid, key, old, new in changed:
        print(f"  #{tid} {key}: {old} → {new}")
    if apply:
        db.commit()
        print("已写库 ✓")
    else:
        db.rollback()
        print("(预览模式,未写库;加 --apply 生效)")
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
