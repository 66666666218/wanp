# -*- coding: utf-8 -*-
"""账号体检 CLI —— 打开各号主页,看平台是否已停用/封禁(手动跑一遍)。

调度器每天 09:40 会自动跑(`_run_acctcheck`);这个 CLI 用于"现在就想知道"
和排查误判。

用法:
    python tools/acct_check.py            # 全部启用账号
    python tools/acct_check.py --id 2     # 只体检某号
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                        # noqa: E402

from app.db.database import get_session_factory      # noqa: E402
from app.db.models import Account, AccountEvent     # noqa: E402
from app.services.account_hub import AccountHub      # noqa: E402
from app.services.account_probe import probe_account  # noqa: E402


def main() -> int:
    only = None
    if "--id" in sys.argv:
        only = int(sys.argv[sys.argv.index("--id") + 1])
    headless = "--show" not in sys.argv
    with get_session_factory()() as db:
        hub = AccountHub(db)
        accs = hub.all()
        if only:
            accs = [a for a in accs if a.id == only]
        for acc in accs:
            state, ev = probe_account(acc, headless=headless)
            print(f"#{acc.id} {acc.platform}「{acc.nickname or acc.label}」"
                  f"当前={acc.state} 体检={state or '正常'} {ev}")
            if state == "banned":
                hub.mark_banned(acc, ev)
                print(f"   → 已写入 banned(不再参与任何调度)")
            elif state == "expired":
                acc.state = "expired"
                db.add(acc)
                db.commit()
                print("   → 已写入 expired")
            elif state == "restricted":
                acc.state = "need_verify"
                acc.cooldown_until = None
                db.add(acc)
                db.add(AccountEvent(account_id=acc.id, kind="restricted",
                                    note=ev[:200]))
                db.commit()
                print("   → 已写入 need_verify(平台限制使用，需人工解封)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
