"""实测**风控恢复时间** —— 撞限流之后静默多久才能再发出去。

## 为什么要有这个脚本

2026-10-14 的白天三轮（12/14/16 点）**每一轮都撞满限流、0 条产出**，
而此前"凌晨 49 条零限流"被用来推出"只有凌晨宽松"的结论。

但那个探测发的是**自家频道**（`OWN_GUILD/OWN_CHANNEL`），而 `config.py`
里 2026-10-11 的实测注释早就写着：

    · 发到**自己的频道**（频道主身份）：10/30/60 秒间隔均未触发限流
    · 发到**别人的频道**（普通成员身份）：3 秒间隔连发 2 条即「操作过于频繁」

⇒ 两个实验的**变量混淆了**：「凌晨宽松」很可能其实是「自家频道宽松」。

实测（2026-10-14 17:56，白天）：**自家频道 30s 间隔连发 5 条零限流**，
而同一时段发外部频道撞满 6 次。⇒ 变量是**频道归属**，不是时段，
"把轮次挪到夜间"这个方案因此**不成立**。

## 真正的假设

对照历史每天的成功分布（间隔够长时，白天一样能发）：

| 日期 | 合计 | 分布 |
| --- | --- | --- |
| 10-11 | 48 | 14时:39 → 18时:4 → 22时:5 |
| 10-12 | 39 | 00时:9 → 13时:14 → 21时:16 |
| 10-13 | 44 | 09时:20 → 17时:4 → 21时:20 |
| 10-14 | 20 | 09时:14 → 12/14/16/17 **全 0** |

10-13 那天 17:00 撞了 17 次后**当天就停了**，静默 4 小时，21:00 又成 20 条。
10-14 改成 12 轮/天后，**每 2 小时撞一次、从不静默** ⇒ 一直没恢复。

⇒ **每次撞击都会延长恢复时间**；不停撞 = 永不恢复。

## 这个脚本干什么

**每隔 N 分钟往外部频道发 1 条，撞了就等下一个间隔（绝不连撞）**，
记录第几次、静默多久后成功 ⇒ 得到「恢复时间」。

⚠️ **纪律**：一次只发 1 条。连撞会把风控推得更远，那样测出来的
恢复时间是**被自己拉长的**，没有参考价值。

用法::

    python tools/probe_recovery.py                  # 立即试 1 条，之后每 30 分钟 1 条
    python tools/probe_recovery.py --every 60 --max-tries 6
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.app import build_app                                   # noqa: E402
from qqdrive.services.composer import compose                        # noqa: E402
from qqdrive.services.source import make_source                      # noqa: E402


def _fresh_targets(db_path: str, limit: int = 12) -> list[tuple[str, str]]:
    """挑**今天还没发过**的外部目标（ok 状态），避免日上限干扰判断。

    ⚠️ 必须排除今天发过的：那些频道可能已经吃了 `PUBLISH_DAILY_LIMIT`，
    发不出去是**我们自己的护栏**拒的，不是平台限流 —— 混进来结论就废了
    （这个坑在 `probe_rate_limit.py` 里已经踩过一次）。
    """
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    today = datetime.now().strftime("%Y-%m-%d")
    used = {r[0] for r in db.execute(
        "SELECT DISTINCT channel_id FROM publish_record "
        "WHERE date(published_at,'unixepoch','localtime')=?", (today,))}
    out: list[tuple[str, str]] = []
    for r in db.execute(
            "SELECT guild_id, channel_id FROM publish_target WHERE state='ok'"):
        cid = str(r["channel_id"])
        if cid not in used:
            out.append((str(r["guild_id"]), cid))
    db.close()
    return out[:limit]


async def main_async(a: argparse.Namespace) -> int:
    app = build_app(need_sign_service=False)
    db_path = str(app.store.path)

    targets = _fresh_targets(db_path, a.max_tries + 2)
    if not targets:
        print("⛔ 没有「今天没发过」的 ok 目标 —— 无法区分平台限流与自家日上限")
        return 1
    print(f"候选外部目标 {len(targets)} 个（今天都还没发过）")

    src = make_source("quark-own", app.config, db_path)
    pool = src.pool(a.max_tries + 2, log=lambda m: print(f"  {m}"))
    if not pool:
        print("⛔ 素材池为空")
        return 1
    print(f"素材池 {len(pool)} 条\n")

    pub = app.publisher
    t0 = time.time()
    recovered_at: float | None = None

    for i in range(a.max_tries):
        gid, cid = targets[i % len(targets)]
        res = pool[i % len(pool)]
        draft = compose(res.name, res.share_url, res.passcode or "",
                        style="minimal", specs=res.specs)
        waited = round(time.time() - t0, 1)
        r = await pub.publish(gid, cid, draft)
        stamp = datetime.now().strftime("%H:%M:%S")
        if r.ok:
            print(f"[{stamp}] 第 {i + 1} 次 ✅ 成功（静默 {waited}s 后恢复）"
                  f"  → {res.name[:24]}")
            recovered_at = waited
            break
        kind = "⏳ 平台限流" if r.rate_limited else (
            "🚫 自家护栏" if r.rejected else "❌ 其他失败")
        print(f"[{stamp}] 第 {i + 1} 次 {kind}（已静默 {waited}s）：{r.error[:56]}")
        if r.rejected:
            print("   ⚠️ 被自家护栏拒 —— 不是平台限流，换目标也没用，停止")
            break
        if i < a.max_tries - 1:
            print(f"   静默 {a.every} 分钟后再试（不连撞）…")
            await asyncio.sleep(a.every * 60)

    print("\n=== 结论 ===")
    if recovered_at is not None:
        print(f"静默约 {recovered_at / 60:.0f} 分钟后恢复 —— "
              f"轮次间隔必须 ≥ 这个量级")
    else:
        print(f"静默 {a.max_tries * a.every} 分钟仍未恢复 —— "
              f"要么恢复更慢，要么每次尝试都在把恢复时间推远")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="实测风控恢复时间")
    p.add_argument("--every", type=float, default=30.0, help="每隔多少分钟试 1 条")
    p.add_argument("--max-tries", type=int, default=8, help="最多试几次")
    a = p.parse_args(argv)
    return asyncio.run(main_async(a))


if __name__ == "__main__":
    raise SystemExit(main())
