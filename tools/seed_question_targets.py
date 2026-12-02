# -*- coding: utf-8 -*-
"""知乎问题位播种 CLI(核心逻辑在 app/services/question_targets.py)。

用法:
    python tools/seed_question_targets.py            # 单轮(限 12 条)
    python tools/seed_question_targets.py --all      # 跑到清空(礼貌限速)
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory          # noqa: E402
from app.services.question_targets import (pending_count,  # noqa: E402
                                           resolve_pending)


def main() -> int:
    run_all = "--all" in sys.argv
    with get_session_factory()() as db:
        total = 0
        while True:
            made = resolve_pending(db)
            total += made
            left = pending_count(db)
            print(f"本轮新建 {made} 个问题位, 剩余待解析 {left}")
            if not run_all or made == 0 or left == 0:
                break
        print(f"完成: 累计播种 {total} 个知乎问题位")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
