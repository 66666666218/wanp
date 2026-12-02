"""把某个 QQ 发帖号补齐到**完整投放池**（发帖的第三个前提）。

    python tools/join_pool.py <token路径> [间隔秒] [每批上限]

为什么需要这个：**token 有效 ≠ 能发帖**。系统只验证了
`config/qq_accounts.json` 里那个号拿不拿得到 token，但「这个号在不在目标频道里」
是 QQ 那边的另一回事 —— 没入群的话，轮换到它时整轮都是
`ChannelError: 当前暂无权限`（2026-10-16 实测：21:00 轮 `ok=0`，就是因为
只有主号加过频道，而 `Prospector` 走的是**共享 client**，token 是当前游标）。

⚠️ **要补的是"投放池"，不是 config 白名单**。护栏 allowed 是三源并集
（`config 白名单 ∪ 台账 state=ok ∪ 已加入`，实测 66 个），而 `pick_targets`
是从 `store.list_channels()` 里挑的 —— 只补 config 那 30 个的话，
剩下 36 个频道照样发不出去。

⚠️ 一次别无限猛加：项目自己给主号定的日常节奏是 `DAILY_JOIN_LIMIT=10`/天。
   本工具默认 25 秒一个、逐个来，**非永久失败立刻停**（不做"重试到成功为止"，
   那正是把风控撞出来的方式）。永久失败（如「频道成员人数已达上限」）跳过继续。

补齐后复核：`python -m qqdrive qq-accounts --joins`
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.channels.mcp_client import MCPClient               # noqa: E402
from qqdrive.channels.token import FileTokenProvider            # noqa: E402
from qqdrive.core.config import load_config                     # noqa: E402
from qqdrive.services.prospector import is_permanent_join_error  # noqa: E402
from qqdrive.store.repository import Store                      # noqa: E402


def full_pool(cfg) -> set[str]:
    """护栏真正允许的频道并集 —— 与 `app.build_app` 的构造保持一致。

    ⚠️ 三处都要算上，少一处就会漏频道（详见 `app.py` 里那段注释）。
    ⚠️ 第三处用 `pool_channel_ids()`（排掉 `join_source='sync'`），
    与护栏保持同一口径 —— 否则这里会去补一批护栏根本不放行的频道。
    """
    store = Store(cfg.store.db_path)
    try:
        pool = set(cfg.publish.allowed_set) | set(store.allowed_guild_ids())
        if cfg.publish.trust_joined:
            pool |= set(store.pool_channel_ids())
        return pool
    finally:
        store.close()


async def run(token: str, gap: float, limit: int) -> int:
    cfg = load_config()
    pool = full_pool(cfg)
    store = Store(cfg.store.db_path)
    client = MCPClient(cfg.channel, FileTokenProvider(token))
    try:
        d = await client.call("get-my-join-guild-info", {})
        joined = {str(r.get("uint64GuildId"))
                  for r in (d.get("msgRspSortGuilds") or []) if r.get("uint64GuildId")}
        todo = sorted(pool - joined)
        print(f"token={token}")
        print(f"完整投放池 {len(pool)} 个；该号已加入 {len(pool & joined)} 个；"
              f"待加入 {len(todo)} 个")
        if not todo:
            print("✅ 已全覆盖，无需操作")
            return 0
        n = min(limit, len(todo))
        print(f"本次最多加 {n} 个，间隔 {gap:.0f}s（预计约 {n * gap / 60:.0f} 分钟）\n")

        ok = skipped = 0
        for i, gid in enumerate(todo[:limit], 1):
            try:
                await client.call("join-guild", {"guild_id": gid})
                ok += 1
                # ⚠️ 必须落 `join_source='self'`：这是一次**真的加入动作**。
                #    不记的话下一轮 `sync_joined` 会把它判成 sync（仅"在某个号的
                #    列表里看到"），然后它就从投放池里被踢出去了 —— 白加一遍。
                store.mark_joined(gid)
                print(f"  [{i}/{n}] {gid} -> ✅")
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                # 「频道成员人数已达上限」这类是**永久**条件（频道满了，全网谁都加不进），
                # 不是账号问题 —— 跳过继续，别让它卡住后面几十个。
                if is_permanent_join_error(msg):
                    skipped += 1
                    print(f"  [{i}/{n}] {gid} -> ⏭ 永久（{msg[:40]}）")
                    if i < n:
                        await asyncio.sleep(gap)
                    continue
                print(f"  [{i}] {gid} -> ❌ {type(exc).__name__}: {msg[:120]}")
                print(f"\n⛔ 第 {i} 个失败（非永久原因），立即停止（已成功 {ok} 个）")
                break
            if i < n:
                await asyncio.sleep(gap)

        after = await client.call("get-my-join-guild-info", {})
        now = {str(r.get("uint64GuildId")) for r in (after.get("msgRspSortGuilds") or [])}
        hit = len(pool & now)
        print(f"\n结果：本次成功 {ok} 个、永久跳过 {skipped} 个；"
              f"该号共 {len(now)} 个频道，覆盖投放池 {hit}/{len(pool)}")
        if hit < len(pool):
            print(f"⚠️ 还差 {len(pool) - hit} 个 —— 若全是满员频道（永久），"
                  f"那这些目标对非主号不可达；`publish()` 的换号重试会兜住。")
        return 0 if hit else 1
    finally:
        await client.aclose()
        store.close()


def main() -> None:
    token = sys.argv[1] if len(sys.argv) > 1 else "C:/Users/周万鹏/.qqdrive/token2"
    gap = float(sys.argv[2]) if len(sys.argv) > 2 else 25.0
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else 200
    raise SystemExit(asyncio.run(run(token, gap, limit)))


if __name__ == "__main__":
    main()
