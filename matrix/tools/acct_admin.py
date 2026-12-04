# -*- coding: utf-8 -*-
"""账号状态人工处置 CLI —— 只做「人已经判决」的那两种动作。

为什么单独一个工具(2026-11-12):
    平台锁(lock/OTHER,`expired_at=0`)申诉不通过时,号就是**终局**。
    这种事实没法由任何探针自动得出 —— 探针只能看到"还用不了",看不到
    "永远用不了"。手工改库又容易漏掉告警/在途任务/留痕,于是收成一个
    显式入口:必须写 `--note`,必须留 `account_events`。

两种动作(都**不伪造** warm 分、不写 healthy):
    --ban     平台锁且无法申诉 → `mark_banned`(清冷却 + 撤在途单 + 留痕),
              再置 `enabled=0` 退场。给 healthy 或留 need_verify 都是错的:
              healthy 会让调度器继续排它,need_verify 不在 HARMFUL_STATES
              里、`recover_expired` 永不捞 ⇒ 永久占位却永远不发。
    --unknown 归因错误纠正(实证是出口/工具问题,不是账号判罚)→ 降
              `unknown` + 清冷却,让下一轮真实动作去洗白。**不写 healthy**。

用法:
    python tools/acct_admin.py --ban 1,6 --note "平台锁 lock/OTHER,申诉不通过"
    python tools/acct_admin.py --unknown 4 --note "滑块墙误判,已改 env: 归因"
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db.database import get_session_factory      # noqa: E402
from app.db.models import Account, AccountEvent     # noqa: E402
from app.services.account_hub import AccountHub      # noqa: E402


def _arg(flag: str) -> str | None:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def main() -> int:
    ban = _arg("--ban")
    unk = _arg("--unknown")
    note = _arg("--note") or ""
    if not (ban or unk):
        print(__doc__)
        return 2
    if not note:
        # 不留痕的处置等于没处置:三个月后没人知道这个号为什么停
        print("必须给 --note(写清依据,会进 account_events)")
        return 2

    ids = [int(x) for x in (ban or unk).replace(" ", "").split(",") if x]
    with get_session_factory()() as db:
        hub = AccountHub(db)
        for aid in ids:
            acc = db.get(Account, aid)
            if not acc:
                print(f"#{aid} 不存在")
                continue
            who = f"#{acc.id} {acc.platform}「{acc.nickname or acc.label}」"
            before = acc.state
            if ban:
                hub.mark_banned(acc, note)
                acc.enabled = 0
                db.add(acc)
                db.commit()
                print(f"{who} {before} → banned(enabled=0) 退场")
            else:
                acc.state = "unknown"
                acc.cooldown_until = None
                db.add(acc)
                db.add(AccountEvent(account_id=acc.id, kind="state_fix",
                                    note=f"人工纠正:{note}"[:200]))
                db.commit()
                print(f"{who} {before} → unknown(冷却已清,待真实动作洗白)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
