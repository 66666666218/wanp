"""新号验收：一个命令回答「这个号到底能不能发帖」。

    python tools/verify_account.py <token路径> [--label 四号] [--compare] [--join]

为什么需要它：**token 有效 ≠ 能发帖**。加号有五个独立的坑，任何一个没验都会
让新号"看起来加好了、实际一条也发不出去"：

    ① token 文件取不到      → 幽灵号，轮换到它抛 AuthError（每隔一次失败一次）
    ② **读**接口不通         → token 过期/失效（`get-my-join-guild-info`）
    ③ **写**接口被限         → 「账号被封禁/冻结，无法加入频道」= 这个号现在
                               不能动。⚠️ 读接口照样通，所以只验① ② 会漏判！
                               实测：被封的三号读得出 65 个频道，一条都发不出去。
    ④ 没入群                → 整轮「当前暂无权限」，还会被误当成"版块不可发"
    ⑤ 和现存号是同一个号     → 同一个 QQ 贴两个 label = 没加号，且「多账号批量
                               操作」的风险翻倍

① ② ④ 是只读的；③ 会**真去加一个频道**（一次调用，本来就是每天要做的事，
加成功还顺带补了一个群）；`--join` 才批量补群（每 25 秒一个，被限立刻停）。

验收通过之后，**顺序不能换**：先补群、再进池。

    python tools/join_pool.py <token4>                  # ① 先补群
    python tools/add_qq_account.py 四号 token4          # ② 再进号池
    python tools/verify_account.py <token4> --compare   # ③ 复查

⚠️ 为什么不能反过来：号池里多一个 label，`services/autopause.py` 会**立刻**
   解除停机（"加号 = 唯一的恢复信号"）。如果这时它还没补群，下一轮就会拿它
   去撞满池子，全部回「当前暂无权限」—— 三个死轮之后又自动停机，白折腾。
   补群一般在 10~30 分钟（25 秒一个），补完再加池最稳。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.channels.mcp_client import MCPClient               # noqa: E402
from qqdrive.channels.token import FileTokenProvider            # noqa: E402
from qqdrive.core.config import load_config                     # noqa: E402
from qqdrive.services.publisher import is_banned_error, is_frozen_error  # noqa: E402
from qqdrive.store.repository import Store                      # noqa: E402

OK = "✅"
BAD = "❌"
WARN = "⚠️ "


def pool_of(cfg) -> set[str]:
    """护栏真正允许的频道并集 —— 与 `app.build_app` / `join_pool.py` 同一口径。"""
    store = Store(cfg.store.db_path)
    try:
        out = set(cfg.publish.allowed_set) | set(store.allowed_guild_ids())
        if cfg.publish.trust_joined:
            out |= set(store.pool_channel_ids())
        return out
    finally:
        store.close()


async def joined_of(cfg, token: str) -> tuple[set[str], str]:
    """问一次"这个号加入了哪些频道"。返回 `(集合, 错误串)`。

    ⚠️ `msgRspSortGuilds` 缺失/为空是**可信答案**（真的一个都没加），
    抛异常才是"没问到" —— 两种情况绝不能混（`publisher._account_out_of_guild`
    就是这么区分"未入群"和"版块不可发"的）。
    """
    client = MCPClient(cfg.channel, FileTokenProvider(token))
    try:
        d = await client.call("get-my-join-guild-info", {})
    except Exception as exc:  # noqa: BLE001 - 验收工具，什么错都要原样报出来
        return set(), f"{type(exc).__name__}: {exc}"
    if not isinstance(d, dict):
        return set(), f"返回不是字典：{str(d)[:160]}"
    if "msgRspSortGuilds" in d:
        return ({str(r.get("uint64GuildId"))
                 for r in (d.get("msgRspSortGuilds") or []) if r.get("uint64GuildId")}, "")
    # ⚠️ **全新号的第三种形状**（2026-10-25 实测）：一个频道都没加过的号，返回的是
    #    `{'bytesCookie': 'Q0FFU0JnaUt0UGJXQmc9PQ=='}` —— 只有游标、没有列表。
    #    这不是错误（新号本来就该是 0），当成"没问到"会把唯一能用的号判死。
    #    `bytesCookie` 的值还随调用递增（`...giWt...` → `...giYt...`），确实是分页游标。
    if set(d) <= {"bytesCookie", "bytesCookie2", "nextPageCookie"}:
        return set(), ""
    return set(), f"返回里既没有 msgRspSortGuilds 也没有游标：{str(d)[:160]}"


async def try_join(cfg, token: str, gid: str) -> tuple[bool, str]:
    """试加一个频道 —— 这是**唯一**能证明"这个号现在还能动"的检查。

    读接口被封了也照样通，所以必须来一次写操作。成功还能顺带补一个群。
    """
    client = MCPClient(cfg.channel, FileTokenProvider(token))
    try:
        await client.call("join-guild", {"guild_id": gid})
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _labels(cfg) -> list[tuple[str, str]]:
    """号池里的 `(label, token 路径)`。"""
    p = Path(cfg.channel.qq_accounts_file)
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return []
    return [(str(a.get("label") or "?"), str(a.get("token_file") or ""))
            for a in (d.get("accounts") or [])]


async def main() -> int:
    ap = argparse.ArgumentParser(description="新号验收（能不能真发帖）")
    ap.add_argument("token", help="token 文件路径")
    ap.add_argument("--label", default="", help="这个号的别名（只用于显示）")
    ap.add_argument("--compare", action="store_true",
                    help="逐个问现存号的加入列表，看是不是同一个号")
    ap.add_argument("--no-write", action="store_true",
                    help="跳过写检查（不试加频道）—— 那就只能验出 token 通不通，"
                         "**验不出号有没有被限**，一般别用")
    ap.add_argument("--join", action="store_true",
                    help="顺带补群（写操作：每 25 秒一个，被限立刻停）")
    args = ap.parse_args()

    cfg = load_config()
    who = args.label or Path(args.token).name
    tp = Path(args.token)
    print(f"=== 新号验收：{who} ===")
    print(f"token : {args.token}")

    # ---- ① token 文件本身 ----
    if not tp.exists():
        print(f"{BAD} ① token 文件不存在")
        return 2
    size = tp.stat().st_size
    if size < 20:
        print(f"{BAD} ① token 文件只有 {size} 字节 —— 空文件，导出失败了吧")
        return 2
    print(f"{OK} ① token 文件存在（{size} 字节）")

    # ---- ② 读接口 ----
    joined, err = await joined_of(cfg, args.token)
    if err:
        if is_frozen_error(err):
            print(f"{BAD} ② 账号被**冻结**：{err[:120]}")
            print("   ⇒ 冻结可在 QQ App 改密/发短信自助解，解完再验。")
        elif is_banned_error(err):
            print(f"{BAD} ② 账号被**封禁**：{err[:120]}")
        else:
            print(f"{BAD} ② 读接口取不到加入列表：{err[:160]}")
        return 1
    print(f"{OK} ② 读接口通，已加入 {len(joined)} 个频道")

    pool = pool_of(cfg)
    miss = pool - joined

    # ---- ③ 写接口（决定性） ----
    restricted = False
    if args.no_write:
        print(f"{WARN}③ 跳过了写检查 —— **这一条不验，等于没验**（被封的号读接口也通）")
    elif not miss:
        print(f"{OK} ③ 不用试写：投放池已全覆盖（没有可加的频道）")
    else:
        # 试最多 3 个目标：第一个可能撞上"频道成员人数已达上限"（永久条件，
        # 与号无关），只看一个会把好号误判成"写不通"。
        from qqdrive.services.prospector import is_permanent_join_error

        cleared = False
        for gid in sorted(miss)[:3]:
            good, werr = await try_join(cfg, args.token, gid)
            if good:
                cleared = True
                print(f"{OK} ③ 写接口通：成功加入 {gid}（顺带补了一个群）")
                joined.add(gid)
                miss.discard(gid)
                break
            if is_frozen_error(werr) or is_banned_error(werr):
                restricted = True
                print(f"{BAD} ③ 号被{'冻结' if is_frozen_error(werr) else '封禁'}，"
                      f"不能加频道：{werr[:110]}")
                break
            if is_permanent_join_error(werr):
                print(f"{WARN}③ {gid} 是永久条件（{werr[:40]}）—— 换一个再试")
                miss.discard(gid)          # 这个目标本身加不进，不算号的问题
                continue
            print(f"{WARN}③ 试加 {gid} 失败（不是封禁/冻结）：{werr[:110]} —— 换一个再试")
        if not cleared and not restricted:
            print(f"{WARN}③ 三个目标都没加成功，但**没有任何封禁/冻结** ⇒ "
                  f"号大概率是好的，只是这批频道加不进")

    # ---- ④ 覆盖 ----
    print(f"   ④ 投放池覆盖 {len(pool & joined)}/{len(pool)}"
          + (f"，缺 {len(miss)} 个" if miss else "，全覆盖 ✅"))

    # ---- ⑤ 是不是同一个号 ----
    same_as = ""
    if args.compare:
        for label, tf in _labels(cfg):
            if not tf or Path(tf).resolve() == tp.resolve():
                continue                       # 自己跳过
            other, e = await joined_of(cfg, tf)
            if e:
                print(f"   · 对照「{label}」：取不到（{e[:60]}）")
                continue
            if other and other == joined:
                same_as = label
                print(f"{WARN}⑤ 与「{label}」的加入列表**完全相同**"
                      f"（各 {len(joined)} 个）⇒ 很可能就是同一个号")
                break
            print(f"   · 对照「{label}」：{len(other)} 个，重合 {len(other & joined)}")
        if not same_as:
            print(f"{OK} ⑤ 没发现和现存号完全相同")

    # ---- 补群（可选） ----
    if args.join and miss and not restricted:
        print(f"\n=== 补群：{len(miss)} 个 ===")
        for gid in sorted(miss):
            good, werr = await try_join(cfg, args.token, gid)
            if good:
                print(f"   {OK} {gid}")
            elif is_frozen_error(werr) or is_banned_error(werr):
                print(f"   {BAD} {gid} {werr[:80]}")
                print("   ⇒ 号被处置了，补群到此为止（别再撞）")
                restricted = True
                break
            else:
                print(f"   {WARN}{gid} {werr[:80]}（跳过，继续）")
            await asyncio.sleep(25)            # 与 join_pool.py 同一节奏

    # ---- 结论 ----
    print()
    if restricted:
        print(f"{BAD} 结论：**现在不能用** —— 号被处置了（冻结/封禁），加进池子只会")
        print("   让每一轮都把额度烧在它身上。等解封或换号。")
        return 1
    if same_as:
        print(f"{BAD} 结论：不要用 —— 它和「{same_as}」是同一个号。")
        return 1
    if miss:
        print(f"{OK} 结论：可用，但先补群（缺 {len(miss)} 个）。")
        print("   补群：python tools/join_pool.py " + args.token)
        return 0
    print(f"{OK} 结论：可用且已全覆盖 —— 加进号池就能直接发。")
    print("   加号：python tools/add_qq_account.py " + who + " " + tp.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
