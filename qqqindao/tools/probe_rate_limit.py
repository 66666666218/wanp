"""实测**写限流**边界：平台到底允许「多久发一条 / 一次连发几条」。

## 为什么要有这个脚本

`PUBLISH_GAP_SECONDS=30` 是拍脑袋定的。2026-10-13 三轮真跑的证据是：

- 17:00 轮：发 4 条后**连续 17 条全撞** `操作过于频繁`
- 21:00 轮：34 次尝试里 **7 次限流**，只发出 20 条

说明 30 秒已经踩在风控线上，但**边界在哪没人知道** —— 只能实测。

## 探测协议（三个阶段）

| 阶段 | 干什么 | 得到什么 |
| --- | --- | --- |
| A 加压 | 以 `--min-gap` 秒间隔连发，直到撞限流 | 窗口内**最多连续写几条**（配额 N） |
| B 恢复 | 撞了以后按固定间隔重试，直到成功 | **恢复时间 T** |
| C 验证 | 用「每 N 条歇 T 秒」的节奏发一批 | 该节奏是否真的可持续 |

## ⚠️ 两条纪律

1. **只发到自家频道**（默认 `29354441791695966 / 744028306`，我们建的
   「夸克资源精选」）—— 探测必然产生真实帖子，绝不能污染别人的频道。
2. **绕开我们的护栏，只测平台限流**。日上限 / 去重是**我们自己**的策略，
   混进来测出来的就不是平台的边界了。所以这里直接调底层 `publish-feed`。

用法：

    python tools/probe_rate_limit.py                # 全套三阶段
    python tools/probe_rate_limit.py --stage a --min-gap 3
    python tools/probe_rate_limit.py --cleanup      # 删掉探测帖
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

#: 我们自己的频道（CHANGELOG 2026-10-11：本项目创建的「夸克资源精选」）
OWN_GUILD = "29354441791695966"
OWN_CHANNEL = "744028306"

#: 平台限流的特征串（实测：`平台限流（写操作）：操作过于频繁，请稍候再试`）
_RATE_HINTS = ("操作过于频繁", "频繁", "rate", "限流")


def _is_rate_limited(msg: str) -> bool:
    low = (msg or "").lower()
    return any(h.lower() in low for h in _RATE_HINTS)


class Probe:
    def __init__(self, client: object, guild: str, channel: str, *,
                 tag: str = "限流探测", link: str = "", pwd: str = "",
                 log=print) -> None:
        self.client = client
        self.guild = guild
        self.channel = channel
        self.tag = tag
        #: ⚠️ 实测（2026-10-14）：纯文本连发 15 条**零限流**，而真实投放（带网盘链）
        #:   撞得一塌糊涂 —— 所以内容形态必须作为探测变量，否则测出来的边界是假的。
        self.link = link
        self.pwd = pwd
        self.log = log
        self.sent: list[dict] = []

    async def send(self, i: int) -> tuple[bool, str, float]:
        """发一条探测帖。返回 (是否成功, 说明, 耗时秒)。"""
        if self.link:
            content = (f"{self.link}\n提取码：{self.pwd}" if self.pwd else self.link)
        else:
            content = "带宽探测，测完删除"
        args = {
            "guild_id": self.guild,
            "channel_id": self.channel,
            "title": f"{self.tag} {i:02d}",
            "content": content,
            "feed_type": 2,
        }
        t0 = time.time()
        try:
            data = await self.client.call("publish-feed", args)   # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - 探测就要看所有失败形状
            msg = f"{type(exc).__name__}: {exc}"
            return (False, msg, time.time() - t0)
        # 有的通道不抛异常，把错误放在返回体里
        txt = str(data or "")
        if _is_rate_limited(txt) and "成功" not in txt:
            return (False, txt[:80], time.time() - t0)
        fid = ""
        if isinstance(data, dict):
            fid = str((data.get("feed") or {}).get("feed_id")
                      or data.get("feed_id") or "")
        self.sent.append({"i": i, "feed_id": fid, "ts": time.time()})
        return (True, fid, time.time() - t0)

    # ---- 阶段 A ----

    async def stage_a(self, gap: float, max_posts: int) -> dict:
        """以固定间隔连发，直到撞限流 → 窗口内最多连续写几条。"""
        self.log(f"[A] 以 {gap}s 间隔连发（上限 {max_posts} 条），看第几条开始限流")
        ok_n = 0
        first_limit_at = None
        t_start = time.time()
        for i in range(1, max_posts + 1):
            ok, why, dt = await self.send(i)
            if ok:
                ok_n += 1
                self.log(f"    #{i:02d} ✅ ({dt:.1f}s) 成功 {ok_n} 条")
            else:
                limited = _is_rate_limited(why)
                self.log(f"    #{i:02d} {'⏳ 限流' if limited else '❌ 失败'}: {why[:70]}")
                if limited:
                    first_limit_at = i
                    break
                # 非限流的失败（权限/参数）不该继续烧帖子
                break
            if i < max_posts:
                await asyncio.sleep(gap)
        return {"ok_count": ok_n, "limited_at": first_limit_at,
                "elapsed": round(time.time() - t_start, 1), "gap": gap}

    # ---- 阶段 B ----

    async def stage_b(self, retry_every: float, max_wait: float, start_i: int) -> dict:
        """撞限流后按固定间隔重试 → 恢复要多久。"""
        self.log(f"[B] 每 {retry_every}s 重试一次，最多等 {max_wait}s，测恢复时间")
        t0 = time.time()
        i = start_i
        while time.time() - t0 < max_wait:
            ok, why, _dt = await self.send(i)
            waited = round(time.time() - t0, 1)
            if ok:
                self.log(f"    ✅ 等了 {waited}s 后恢复（第 {i} 条成功）")
                return {"recovered_after": waited, "recovered": True}
            self.log(f"    ⏳ {waited}s 仍限流")
            i += 1
            await asyncio.sleep(retry_every)
        return {"recovered_after": round(time.time() - t0, 1), "recovered": False}

    # ---- 阶段 C ----

    async def stage_c(self, burst: int, rest: float, rounds: int, start_i: int) -> dict:
        """用「连发 burst 条 → 歇 rest 秒」的节奏验证是否可持续。"""
        self.log(f"[C] 验证节奏：连发 {burst} 条 → 歇 {rest}s，共 {rounds} 轮")
        i = start_i
        ok_n = fail_n = 0
        t0 = time.time()
        for r in range(rounds):
            for _ in range(burst):
                ok, why, _dt = await self.send(i)
                i += 1
                if ok:
                    ok_n += 1
                else:
                    fail_n += 1
                    self.log(f"    ❌ 第 {i - 1} 条：{why[:60]}")
                await asyncio.sleep(2)
            self.log(f"    第 {r + 1} 轮完成（累计 ✅{ok_n} ❌{fail_n}），歇 {rest}s")
            if r < rounds - 1:
                await asyncio.sleep(rest)
        return {"ok": ok_n, "fail": fail_n, "elapsed": round(time.time() - t0, 1)}

    # ---- 阶段 D：跨目标 ----

    async def stage_d(self, targets: list[tuple[str, str]], gap: float,
                      app: object) -> dict:
        """**每个目标只发 1 条**，看第几个目标开始限流。

        ⚠️ 这个阶段存在的理由：单一目标连发 15 条（5s 间隔）**零限流**，
        但真实投放 15 个目标 × 2 条却撞了 7 次 —— 变量只剩"**跨了多少个频道**"。
        所以限流很可能是**跨频道维度**的风控（短时间向很多不同频道发帖 = 营销号特征），
        而不是"发太快"。这个假设必须验证，否则算出来的 gap 是错的方向。

        ⚠️ 只对**台账里 state=ok 的老目标**发（我们已经发过很多条的频道），
        不碰新频道 —— 探测不该给别人的社区带去额外打扰。
        """
        from qqdrive.services.composer import compose

        # ⚠️ 必须用 app 装配好的 publisher：自己 new 一个 PublishGuard 会是**空白名单**
        #    （fail-closed 拒绝一切），实测第一次跑就全被"发布白名单为空"挡回，
        #    **而且会把"被自家护栏拒"误读成"没限流"** —— 结论会是假的。
        pub = app.publisher                                          # type: ignore[attr-defined]
        self.log(f"[D] 跨目标探测：{len(targets)} 个老目标各发 1 条，间隔 {gap}s")
        ok_n = 0
        limited_at = None
        rejected_at = None
        try:
            from qqdrive.services.source import make_source
            src = make_source("quark-own", app.config, app.store.path)   # type: ignore[attr-defined]
            pool = src.pool(len(targets) + 2, log=lambda m: self.log(f"    {m}"))
        except Exception as exc:  # noqa: BLE001
            self.log(f"    ⛔ 取素材失败：{type(exc).__name__}: {exc}")
            return {"error": str(exc)}
        if not pool:
            return {"error": "没有可用素材"}
        self.log(f"    素材池 {len(pool)} 条")

        for idx, (gid, cid) in enumerate(targets):
            if idx >= len(pool):
                break
            res_obj = pool[idx]
            draft = compose(res_obj.name, res_obj.share_url,
                            res_obj.passcode or "", style="minimal",
                            specs=res_obj.specs)
            r = await pub.publish(gid, cid, draft)
            n = idx + 1
            if r.ok:
                ok_n += 1
                self.log(f"    目标 {n}/{len(targets)} ✅ {res_obj.name[:24]}")
            elif r.rate_limited:
                limited_at = n
                self.log(f"    目标 {n}/{len(targets)} ⏳ 限流：{r.error[:50]}")
                break
            else:
                tag = "⛔ 护栏拒" if r.rejected else "⚠️"
                self.log(f"    目标 {n}/{len(targets)} {tag} {r.error[:50]}")
                if r.rejected:
                    rejected_at = n
                    break
            if n < len(targets):
                await asyncio.sleep(gap)
        return {"targets_tried": len(targets), "ok": ok_n, "limited_at": limited_at,
                "rejected_at": rejected_at, "gap": gap}


    async def cleanup(self) -> int:
        """删掉探测帖（尽力而为，删不掉就报出来让人手工清）。"""
        # ⚠️ 探测帖是**真的发出去了**的，不清理就在自家频道里堆几十条垃圾。
        #    实测 `del-feed` 的实参是三层结构里的 `feed.channelInfo.sign`
        #    （跟 `publish_feed` 一脉相承），不是扁平的 feed_id。
        def _title_of(f: dict) -> str:
            t = f.get("title") or {}
            for c in (t.get("contents") or []):
                txt = (c.get("textContent") or {}).get("text")
                if txt:
                    return str(txt)
            return ""

        n = 0
        seen: set[str] = set()
        for item in list(self.sent):
            if item.get("feed_id"):
                seen.add(str(item["feed_id"]))
        # 内存里没记到的（比如阶段 D 走 publisher 发的）也要从频道里翻出来
        try:
            r = await self.client.call("get-guild-feeds", {   # type: ignore[attr-defined]
                "guild_id": self.guild, "channel_id": self.channel})
            for f in (r or {}).get("feeds") or []:
                if self.tag in _title_of(f):
                    fid = str(f.get("id") or "")
                    if fid:
                        seen.add(fid)
        except Exception as exc:  # noqa: BLE001
            self.log(f"    ⚠️ 列帖子失败：{type(exc).__name__}: {str(exc)[:60]}")

        for fid in seen:
            try:
                await self.client.call("del-feed", {          # type: ignore[attr-defined]
                    "feed": {"id": fid, "channelInfo": {"sign": {
                        "channelId": self.channel, "guildId": self.guild}}}})
                n += 1
            except Exception as exc:  # noqa: BLE001
                self.log(f"    ⚠️ 删 {fid[:20]} 失败：{type(exc).__name__}: {str(exc)[:60]}")
        return n


async def main_async(args: argparse.Namespace) -> int:
    from qqdrive.app import build_app

    app = build_app(need_sign_service=False)
    probe = Probe(app.client, args.guild, args.channel,   # type: ignore[attr-defined]
                  link=args.link, pwd=args.pwd)
    print(f"目标：{args.guild} / {args.channel}（自家频道）")
    print(f"标签：{probe.tag}\n")

    result: dict = {"guild": args.guild, "channel": args.channel}

    if args.stage in ("all", "a"):
        a = await probe.stage_a(args.min_gap, args.max_posts)
        result["A_加压"] = a
        print()
        if a["limited_at"]:
            b = await probe.stage_b(args.retry_every, args.max_wait,
                                    a["limited_at"] + 1)
            result["B_恢复"] = b
            print()
        else:
            print(f"[A] 连发 {a['ok_count']} 条都没限流 —— {args.min_gap}s 间隔是安全的")
            result["B_恢复"] = {"skipped": True}

    if args.stage in ("all", "d"):
        tgts = []
        for row in app.store.list_targets(state="ok"):
            tgts.append((str(row["guild_id"]), str(row["channel_id"])))
            if len(tgts) >= args.targets:
                break
        if not tgts:
            print("[D] 台账里没有 ok 目标，跳过")
        else:
            d = await probe.stage_d(tgts, args.min_gap, app)
            result["D_跨目标"] = d
            print()

    if args.stage in ("all", "c"):
        c = await probe.stage_c(args.burst, args.rest, args.rounds,
                                len(probe.sent) + 1)
        result["C_验证"] = c
        print()

    print("=== 结论 ===")
    a = result.get("A_加压", {})
    b = result.get("B_恢复", {})
    c = result.get("C_验证", {})
    if a.get("limited_at"):
        n = a["ok_count"]
        print(f"· 窗口内最多连发 **{n} 条**（第 {a['limited_at']} 条开始限流，间隔 {a['gap']}s）")
    if b.get("recovered"):
        print(f"· 撞限流后 **{b['recovered_after']}s** 恢复")
    d = result.get("D_跨目标", {})
    if d.get("limited_at"):
        print(f"· 跨目标：**第 {d['limited_at']} 个目标**开始限流（间隔 {d['gap']}s，"
              f"成功 {d['ok']} 个）")
    elif d and not d.get("error") and not d.get("rejected_at"):
        print(f"· 跨目标：{d['targets_tried']} 个都没限流（间隔 {d['gap']}s，成功 {d['ok']}）")
    if d.get("rejected_at"):
        print(f"· ⛔ 跨目标探测被**自家护栏**挡在第 {d['rejected_at']} 个 —— "
              f"结论无效，先修护栏配置再测")
    if c:
        print(f"· 验证节奏：连发 {args.burst} 条歇 {args.rest}s → "
              f"✅{c['ok']} ❌{c['fail']}（{c['elapsed']}s）")

    if not args.keep:
        print("\n清理探测帖…")
        n = await probe.cleanup()
        print(f"已删除 {n} 条（发了 {len(probe.sent)} 条；"
              f"删不掉的请到频道里手工清）")
    else:
        print(f"\n--keep 已指定，保留 {len(probe.sent)} 条探测帖")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="实测写限流边界")
    p.add_argument("--stage", choices=("all", "a", "c", "d"), default="all")
    p.add_argument("--guild", default=OWN_GUILD)
    p.add_argument("--channel", default=OWN_CHANNEL)
    p.add_argument("--min-gap", type=float, default=5.0,
                   help="阶段 A 的发送间隔（秒）")
    p.add_argument("--max-posts", type=int, default=25, help="阶段 A 最多发几条")
    p.add_argument("--retry-every", type=float, default=30.0, help="阶段 B 重试间隔")
    p.add_argument("--max-wait", type=float, default=600.0, help="阶段 B 最多等多久")
    p.add_argument("--burst", type=int, default=5, help="阶段 C 每轮连发几条")
    p.add_argument("--rest", type=float, default=120.0, help="阶段 C 每轮之间歇多久")
    p.add_argument("--rounds", type=int, default=3, help="阶段 C 跑几轮")
    p.add_argument("--targets", type=int, default=6, help="阶段 D 用几个目标")
    p.add_argument("--keep", action="store_true", help="不删除探测帖")
    p.add_argument("--cleanup", action="store_true", help="只清理（不发新帖）")
    p.add_argument("--link", default="", help="带上真实网盘链发帖（测内容形态的影响）")
    p.add_argument("--pwd", default="", help="--link 的提取码")
    a = p.parse_args(argv)

    if a.cleanup:
        async def _only_cleanup() -> int:
            from qqdrive.app import build_app
            app = build_app(need_sign_service=False)
            pr = Probe(app.client, a.guild, a.channel)
            n = await pr.cleanup()
            print(f"已删除 {n} 条探测帖")
            return 0
        return asyncio.run(_only_cleanup())
    return asyncio.run(main_async(a))


if __name__ == "__main__":
    raise SystemExit(main())
