# -*- coding: utf-8 -*-
"""一次性:用**当前代码**直跑发帖任务(服务还是旧代码时用)。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    from app.db.database import get_session_factory
    from app.db.models import PublishTask
    from app.services.scheduler import run_task
    from config.settings import get_settings

    tid = int(sys.argv[1]) if len(sys.argv) > 1 else 14
    db = get_session_factory()()
    try:
        t = db.get(PublishTask, tid)
        if t is None:
            print(f"✗ 任务 #{tid} 不存在")
            return 1
        t.status = "running"
        db.commit()
        status, res = run_task(db, t, get_settings())
        print(f"任务 #{tid} → {status}")
        if res is not None:
            print(f"  ok={res.ok} url={getattr(res, 'url', '')}")
            print(f"  error={getattr(res, 'error', '')}")
        return 0 if status == "done" else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
