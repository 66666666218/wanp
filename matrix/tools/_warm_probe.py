# -*- coding: utf-8 -*-
"""一次性实测量具:用**新代码**跑一串知乎 browse,看代理线路的实际成活率。

用法:`python -m tools._warm_probe <account_id> [条数] [answer|p|all]`

存在理由:养号作业 4 小时一轮,验证改动要等到下一轮 —— 这个量具能当场
把"改完到底有没有用"量出来,**不改库里的分数**(warm() 只发请求+写日志,
分数由 warmer 作业统一结算)。

⚠️ 这是量具不是业务代码:别接进调度,别 import 进 app。
"""
from __future__ import annotations

import sys
import time


def main() -> int:
    from app.adapters.base import WarmAction, get_adapter
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.services.warmer import pick_thread_urls

    acc_id = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    want_n = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    shape = sys.argv[3] if len(sys.argv) > 3 else "all"

    db = get_session_factory()()
    try:
        acc = db.get(Account, acc_id)
        if acc is None:
            print(f"账号 #{acc_id} 不存在")
            return 2
        urls = pick_thread_urls(db, acc.platform, n=40)
        if shape == "answer":
            urls = [u for u in urls if "/answer/" in u]
        elif shape == "p":
            urls = [u for u in urls if "/p/" in u]
        urls = urls[:want_n]
        print(f"账号 #{acc.id} {acc.label}(warm={acc.warm_level}) "
              f"素材 {len(urls)} 条,形状={shape}")
        adapter = get_adapter(acc.platform)
        ok_n = 0
        total = 0.0
        for url in urls:
            t0 = time.time()
            ok = adapter.warm(acc, WarmAction(kind="browse", url=url))
            cost = time.time() - t0
            total += cost
            ok_n += 1 if ok else 0
            print(f"  {url[-42:]:44s} {'OK' if ok else 'X '} {cost:6.1f}s",
                  flush=True)
        print(f"结果 {ok_n}/{len(urls)},总 {total:.0f}s,"
              f"均 {total / max(1, len(urls)):.1f}s")
        return 0 if ok_n == len(urls) else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
