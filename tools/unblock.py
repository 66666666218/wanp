"""撤销发布黑名单里的**误判**条目（默认 dry-run）。

    python tools/unblock.py                       # 只列出（默认窗口）
    python tools/unblock.py --apply               # 真的删
    python tools/unblock.py --apply --since "2026-10-16 21:00" --until "2026-10-16 21:30"
    python tools/unblock.py --all --apply         # 撤全部（慎用）

为什么需要它：黑名单是「撞一次记一辈子」的，而**误拉黑是会发生的**。
QQ 对"版块永久不可发"和"你这个号没入群"回的是**同一句话** `当前暂无权限`，
于是多号轮换把未入群的号推上来时，一整轮的好版块会被成片拉黑 ——
2026-10-16 实测：主号撞一次限流进冷却 → 只剩两个未入群的号 → 剩下 9 个目标
全「暂无权限」→ **10 个好版块被误拉黑**（其中 6 个当天还发成功过）。

判定逻辑已修（见 `services/publisher.py` 的 `_account_out_of_guild`），
但**已经被写进黑名单的那些**得单独撤掉 —— 否则它们永远选不上，且没人知道为什么变少了。

⚠️ 撤销是**安全**的：修好的判定会在下一轮重新评估 ——
真不可发的版块会被**正确地**重新拉黑（那时号确实在群里，说明是版块级拒绝）；
号没入群的则记成 `not_joined`，**不**拉黑。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import load_config        # noqa: E402
from qqdrive.store.repository import Store         # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="撤销发布黑名单误判（默认 dry-run）")
    ap.add_argument("--since", default="2026-10-16 21:00", help="起始时间（本地）")
    ap.add_argument("--until", default="2026-10-16 21:30", help="结束时间（本地）")
    ap.add_argument("--reason-like", default="暂无权限",
                    help="只撤原因里含这个词的（空串=不限）")
    ap.add_argument("--apply", action="store_true", help="真的删除（默认只列）")
    ap.add_argument("--all", action="store_true", help="忽略时间窗，撤全部")
    args = ap.parse_args()

    t0 = 0 if args.all else int(time.mktime(time.strptime(args.since, "%Y-%m-%d %H:%M")))
    t1 = 10**12 if args.all else int(time.mktime(time.strptime(args.until, "%Y-%m-%d %H:%M")))

    cfg = load_config()
    s = Store(cfg.store.db_path)
    try:
        rows = s.list_blocked()
        want = [r for r in rows
                if t0 <= int(r.get("blocked_at") or 0) <= t1
                and args.reason_like in str(r.get("reason") or "")]
        win = "全部" if args.all else f"{args.since} → {args.until}"
        print(f"黑名单共 {len(rows)} 条；命中窗口({win})且原因含"
              f"「{args.reason_like}」的有 {len(want)} 条：\n")
        for r in want:
            when = time.strftime("%m-%d %H:%M:%S",
                                 time.localtime(int(r.get("blocked_at") or 0)))
            print(f"  {'🗑 ' if args.apply else '·  '}{when}  "
                  f"{r.get('guild_id')}/{r.get('channel_id')}"
                  f"  {str(r.get('reason'))[:40]}")

        if not args.apply:
            print("\n（dry-run）要真删就加 --apply")
            return 0
        n = sum(1 for r in want
                if s.unblock_target(str(r.get("guild_id")), str(r.get("channel_id"))))
        print(f"\n✅ 已撤销 {n} 条；黑名单现有 {len(s.list_blocked())} 条")
        return 0
    finally:
        s.close()


if __name__ == "__main__":
    raise SystemExit(main())
