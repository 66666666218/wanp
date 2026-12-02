"""一次性修复：把 2026-10-20 18:00 那轮巡检的误判数据改正。

背景：那轮 `check_alive` 把**任何** QQDriveError 都写成"已删"，
包括 `请求失败，请稍后重试`（临时抖动）和 `账号被冻结`。
复核 12 条发现 4 条是误判（真删 8 条）⇒ 约 1/3。

后果：`retire_dead_targets` 拿这张表算存活率，<30% 就永久退役频道。
一轮坏数据能把投放池清掉一大半 —— 所以必须在下一次 daily 之前修好。

判据（保守优先）：
    查得到          → alive=1（明确活着）
    「已被删除」等  → alive=0（明确死了）
    其它错误        → alive=1（**没证据就别判死** —— 误退役比多发几帖贵得多）

用法：python tools/fix_survival_1820.py [--since "2026-10-20 18:00"] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.app import build_app                      # noqa: E402
from qqdrive.services.rollout import _DEAD_HINTS       # noqa: E402


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-10-20 18:00")
    ap.add_argument("--gap", type=float, default=1.5)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    since = int(datetime.strptime(args.since, "%Y-%m-%d %H:%M").timestamp())
    app = build_app(need_sign_service=False)
    try:
        rows = app.store._conn.execute(
            """SELECT guild_id, channel_id, resource_key, feed_id, resource_name
               FROM publish_survival WHERE alive=0 AND checked_at>=?""",
            (since,)).fetchall()
        print(f"待复核 {len(rows)} 条（{args.since} 之后被判「已删」的）")
        back_alive = real_dead = unknown = 0
        for i, r in enumerate(rows, 1):
            gid, ch = r["guild_id"], r["channel_id"]
            fid = r["feed_id"] or ""
            alive = True
            if fid:
                try:
                    await app.client.call("get-feed-detail",
                                          {"feed_id": fid, "guild_id": gid})
                except Exception as exc:                 # noqa: BLE001
                    msg = str(exc)
                    if any(h in msg for h in _DEAD_HINTS):
                        alive = False
                        real_dead += 1
                    else:
                        unknown += 1                     # 没证据 ⇒ 恢复成存活
                else:
                    back_alive += 1
            else:
                unknown += 1
            if alive:
                if not args.dry_run:
                    app.store.record_survival(
                        gid, ch, r["resource_key"], feed_id=fid,
                        resource_name=r["resource_name"] or "", alive=True)
            if i % 20 == 0:
                print(f"   …{i}/{len(rows)}  恢复 {back_alive + unknown} · 真删 {real_dead}")
            await asyncio.sleep(args.gap)
        print(f"[完成] 查得到恢复存活 {back_alive} · 查不到按存活处理 {unknown} · "
              f"确认已删保持 {real_dead}")
        print("（--dry-run，未写入）" if args.dry_run else "已写回数据库")
        return 0
    finally:
        await app.client.aclose()
        app.store.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
