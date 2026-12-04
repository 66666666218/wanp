# -*- coding: utf-8 -*-
"""一次性:洗账号状态 → 直跑任务(循环,直到拿到最终结果)。"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def wash(db, st) -> bool:
    """一次成功的协议动作把 unknown 洗回 healthy。"""
    from app.adapters.base import WarmAction, get_adapter
    from app.db.models import Account
    from app.services.account_hub import AccountHub

    acc = db.get(Account, 4)
    ad = get_adapter("tieba")
    for i in range(2):
        try:
            if ad.warm(acc, WarmAction(kind="browse", target="11160176301")):
                AccountHub(db, st).report(acc, True)
                db.refresh(acc)
                return True
        except Exception as exc:  # noqa: BLE001
            print(f"  wash#{i + 1} 异常: {str(exc)[:70]}")
        time.sleep(3)
    return False


def main() -> int:
    from app.db.database import get_session_factory
    from app.db.models import PublishTask
    from app.services.scheduler import run_task
    from config.settings import get_settings

    tid = int(sys.argv[1]) if len(sys.argv) > 1 else 14
    st = get_settings()
    for rnd in range(4):
        db = get_session_factory()()
        try:
            t = db.get(PublishTask, tid)
            if t.status == "cancelled":
                t.status = "pending"
                t.retry_count = 0
                t.fail_reason = ""
                db.commit()
            if str(t.fail_reason or "").startswith("gate:"):
                t.status = "pending"
                t.scheduled_at = t.scheduled_at or __import__(
                    "datetime").datetime.now()
                t.fail_reason = ""
                db.commit()
            acc_state = getattr(db.get(
                __import__("app.db.models", fromlist=["Account"]).Account, 4),
                "state", "?")
            print(f"[第{rnd + 1}轮] 账号状态={acc_state} 任务={t.status}")
            if acc_state != "healthy":
                ok = wash(db, st)
                print(f"  洗状态: {'OK' if ok else '失败'}")
                if not ok:
                    continue
            status, res = run_task(db, t, st)
            err = (getattr(res, "error", "") or "") if res else ""
            print(f"  结果: {status} {err[:90]}")
            if status == "done":
                print(f"  URL: {getattr(res, 'url', '')}")
                return 0
            if status == "pending" and err.startswith("gate:账号状态"):
                continue          # 洗完再试
            if status == "failed":
                # 风控墙/硬失败:等出口轮换,隔 90s 再来一轮
                print("  等 90s 再试(等出口轮换)…")
                time.sleep(90)
        finally:
            db.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
