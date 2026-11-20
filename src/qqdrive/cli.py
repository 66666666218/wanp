"""命令行入口。

    python -m qqdrive <命令> [参数]

命令一览：
    probe                     通道连通性自检
    tools                     列出 Agent 可用工具
    search <关键词>            搜索腾讯频道并登记
    channels                  列出本地已登记的频道
    boards <guild_id>         列出频道版块
    collect <guild_id>        采集帖子（含正文与资源链接）
    resolve [--guild-id X]    解析资源线索（口令 → 分享链接）
    links [--status S]        查看资源线索
    analyze <guild_id>        频道画像（JSON）
    report <guild_id>         生成 Markdown 报告
    agent "<目标>"             Agent：一句话跑完整条链路
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from qqdrive.app import build_app
from qqdrive.core.errors import QQDriveError


def _out(obj: Any) -> None:
    """UTF-8 安全输出。"""
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1)
    sys.stdout.buffer.write(text.encode("utf-8", "replace"))
    sys.stdout.buffer.write(b"\n")


def _err(msg: str) -> None:
    sys.stderr.buffer.write((msg + "\n").encode("utf-8", "replace"))


# --- 异步命令 ---


async def _probe() -> int:
    app = build_app()
    try:
        data = await app.client.call("get-my-join-guild-info", {})
    except QQDriveError as exc:
        _err(f"[失败] {type(exc).__name__}: {exc}")
        return 1
    finally:
        await app.client.aclose()
        app.store.close()
    _err(f"[成功] 通道正常，transport={app.config.channel.transport}，"
         f"已加入 {data.get('total_count', 0)} 个频道")
    return 0


async def _search(keyword: str) -> int:
    app = build_app()
    try:
        chans = await app.collector.discover_channels(keyword)
    finally:
        await app.client.aclose()
        app.store.close()
    _err(f"[成功] 搜索到 {len(chans)} 个频道并已登记")
    for c in chans:
        _out(f"  {c.guild_id}  {c.name}  ({c.member_count} 人)")
    return 0


async def _boards(guild_id: str) -> int:
    app = build_app()
    try:
        boards = await app.collector.refresh_boards(guild_id)
    finally:
        await app.client.aclose()
        app.store.close()
    _err(f"[成功] {len(boards)} 个版块")
    for b in boards:
        _out(f"  {b.channel_id}  {b.name}")
    return 0


async def _collect(guild_id: str, pages: int, get_type: int,
                   all_channels: bool = False, min_grade: str = "",
                   with_comments: bool = False, max_comments: int = 30,
                   max_channels: int = 0) -> int:
    app = build_app()
    targets: list[str] = []
    try:
        if all_channels:
            targets = [c.guild_id for c in app.store.list_channels(enabled_only=True)]
            if min_grade:
                from qqdrive.services.quality import Grade, rank_channels
                order = {"A": 0, "B": 1, "?": 2, "C": 3, "D": 4}
                try:
                    cutoff = order[Grade(min_grade).value]
                except ValueError:
                    _err(f"[错误] --min-grade 只能是 A/B/C/D，收到 {min_grade!r}")
                    return 2
                keep = {q.guild_id for q in rank_channels(app.store)
                        if order[q.grade.value] <= cutoff and q.feeds > 0}
                before = len(targets)
                targets = [t for t in targets if t in keep]
                _err(f"[筛选] --min-grade={min_grade}：{before} → {len(targets)} 个频道")
            # 优先级：先采"还没采过的"（否则 --max-channels 会一直采同一批）
            targets.sort(key=lambda t: 1 if app.store.list_feeds(guild_id=t, limit=1) else 0)
            if max_channels > 0:
                targets = targets[:max_channels]
                _err(f"[分批] 本轮只采 {len(targets)} 个（--max-channels）")
            if not targets:
                _err("[跳过] 没有符合条件的频道")
                return 1
            _err(f"[批量] 共 {len(targets)} 个频道，每频道最多 {pages} 页")
        else:
            targets = [guild_id]

        total = {"channels": 0, "feeds_new": 0, "list_requests": 0,
                 "detail_requests": 0, "comment_requests": 0,
                 "rate_limited": 0, "errors": 0}
        for i, gid in enumerate(targets, 1):
            try:
                run = await app.collector.collect_guild(
                    gid, pages=pages, get_type=get_type,
                    with_comments=with_comments, max_comment_fetches=max_comments)
            except QQDriveError as exc:
                total["errors"] += 1
                _err(f"  [{i}/{len(targets)}] {gid} 失败: {type(exc).__name__}: {exc}")
                continue
            s = run.summary()
            total["channels"] += 1
            for k in ("feeds_new", "list_requests", "detail_requests",
                      "comment_requests", "rate_limited"):
                total[k] += s.get(k, 0)
            total["errors"] += len(s.get("errors") or [])
            name = (app.store.get_channel(gid).name if app.store.get_channel(gid) else gid)
            _err(f"  [{i}/{len(targets)}] {name}: +{s['feeds_new']} 条 "
                 f"(请求{s['list_requests']+s['detail_requests']+s['comment_requests']} "
                 f"评论{s['comment_requests']} 限流{s['rate_limited']})")
            # 一个频道限流了，就别继续硬冲其余频道
            if s.get("rate_limited"):
                _err("  [中止] 已触发限流，停止后续频道采集")
                break
    finally:
        await app.client.aclose()
        app.store.close()

    _err(f"[完成] {json.dumps(total, ensure_ascii=False)}")
    probe = _rate_probe_after()
    if probe:
        _err(f"[配额] {json.dumps(probe, ensure_ascii=False)}")
    return 0


async def _comments(guild_id: str, limit: int, all_channels: bool,
                    min_grade: str) -> int:
    """对正文没有线索的帖子补取评论。"""
    app = build_app()
    try:
        targets = [guild_id] if guild_id else [
            c.guild_id for c in app.store.list_channels(enabled_only=True)]
        if not guild_id and min_grade:
            from qqdrive.services.quality import Grade, rank_channels
            order = {"A": 0, "B": 1, "?": 2, "C": 3, "D": 4}
            try:
                cutoff = order[Grade(min_grade).value]
            except ValueError:
                _err(f"[错误] --min-grade 只能是 A/B/C/D，收到 {min_grade!r}")
                return 2
            keep = {q.guild_id for q in rank_channels(app.store)
                    if order[q.grade.value] <= cutoff and q.feeds > 0}
            targets = [t for t in targets if t in keep]
        if not all_channels and not guild_id:
            _err("[提示] 未指定频道；用 `comments <guild_id>` 或 `--all`")
            return 2

        tot = {"channels": 0, "comment_requests": 0, "rate_limited": 0,
               "new_links": 0, "errors": 0}
        for i, gid in enumerate(targets, 1):
            before = len(app.store.list_links(guild_id=gid))
            run = await app.collector.backfill_comments(gid, limit=limit)
            after = len(app.store.list_links(guild_id=gid))
            tot["channels"] += 1
            tot["comment_requests"] += run.comment_requests
            tot["rate_limited"] += run.rate_limited
            tot["new_links"] += after - before
            tot["errors"] += len(run.errors)
            name = app.store.get_channel(gid)
            _err(f"  [{i}/{len(targets)}] {(name.name if name else gid)[:24]}: "
                 f"评论{run.comment_requests} 新线索+{after - before} "
                 f"限流{run.rate_limited}")
            if run.rate_limited:
                _err("  [中止] 触发限流，停止后续频道")
                break
    finally:
        await app.client.aclose()
        app.store.close()
    _err(f"[完成] {json.dumps(tot, ensure_ascii=False)}")
    return 0


async def _publish(guild_id: str, channel_id: str, limit: int, style: str,
                   dry_run: bool, pan: str = "quark",
                   allow_adult: bool = False) -> int:
    """全链路：选材 → 换我方链 → 拟稿 → 发布。

    选材走 `services.source`，`--pan` 决定素材从哪来：
        quark  —— 转存采集到的**他人**分享链
        xunlei —— 直接用**我方**迅雷盘里已有的资源（不转存）
    """
    from qqdrive.services.composer import compose
    from qqdrive.services.source import SourceError, make_source

    app = build_app(need_sign_service=False)
    _err(f"[选材] 源={pan}；目标 {guild_id}/{channel_id}；拟发 {limit} 条")
    try:
        src = make_source(pan, app.config, app.store.path, exclude_guild=guild_id,
                          allow_adult=allow_adult)
        try:
            pool = src.pool(limit, log=_err)
        except SourceError as exc:
            _err(f"[失败] {exc}")
            return 1
        if not pool:
            _err("[失败] 没有可用素材")
            return 1

        # ★ 发帖执行许可（与 rollout 同一道闸）：这条单发路径以前不走
        #   rollout，是个绕过口 —— 没有有效授权连一条都不许发。
        lm = app.license
        if lm is not None and not dry_run:
            ok, why = lm.action_token("publish")
            if not ok:
                _err(f"[授权] ❌ {why} —— 不发（执行许可在授权服务器手里）")
                return 1
            _err("[授权] 发帖许可 ok")

        ok = fail = 0
        from qqdrive.services.group_invite import resolve as _resolve_invite

        _pub = app.config.publish
        _invite = _resolve_invite(caption=_pub.group_invite, url=_pub.group_url,
                                  qr_path=_pub.group_qr)
        if _invite.warning:
            _err(f"[提示] 群引流：{_invite.warning}")
        for i, r in enumerate(pool, 1):
            draft = compose(r.name, r.share_url, r.passcode, style=style,
                            specs=r.specs, status=r.status,
                            group_invite=_invite.text)
            res = await app.publisher.publish(guild_id, channel_id, draft,
                                              dry_run=dry_run)
            if res.ok:
                ok += 1
                _err(f"  [{i}/{len(pool)}] ✅ {draft.title[:24]}"
                     f" → {res.share_url or res.feed_id}")
            else:
                fail += 1
                _err(f"  [{i}/{len(pool)}] ❌ {draft.title[:24]}: {res.error[:60]}")
            # 发布间隔（令牌桶之外再加一层，双保险）
            if i < len(pool):
                await asyncio.sleep(app.config.publish.gap_seconds)
    finally:
        await app.client.aclose()
        app.store.close()
    _err(f"[完成] 成功 {ok} / 失败 {fail}{'  (dry-run)' if dry_run else ''}")
    return 0 if fail == 0 else 1


async def _rollout(targets: str, per: int, style: str, dry_run: bool,
                   pan: str = "quark", allow_adult: bool = False) -> int:
    """对多个外部频道成批投放。

    targets 格式：`guild_id:channel_id[:名称],guild_id:channel_id[:名称]`

    编排本体在 `services/rollout.py`（daily 用的是同一份，别在这里加逻辑）。
    """
    from qqdrive.services.rollout import parse_targets, rollout

    parsed = parse_targets(targets)
    if not parsed:
        _err("[失败] 没有有效目标（应为 guild_id:channel_id[:名称]）")
        return 2

    app = build_app(need_sign_service=False)
    try:
        stats = await rollout(app, parsed, per=per, style=style, pan=pan,
                              dry_run=dry_run, allow_adult=allow_adult, log=_err)
    finally:
        await app.client.aclose()
        app.store.close()
    _err(f"[完成] {json.dumps(stats.as_dict(), ensure_ascii=False)}"
         f"{'  (dry-run)' if dry_run else ''}")
    return 0


async def _daily(stages: str, dry_run: bool, pan: str, style: str,
                 targets: int, per: int) -> int:
    """每日运营一轮：纳新 → 采集 → 解析 → 投放 → 巡检。

    编排本体在 `services/daily.py`（`--stages` 可只跑其中几步）。
    """
    from qqdrive.services.daily import DailyRunner, write_report

    picked = {s.strip() for s in stages.split(",") if s.strip()} or None
    app = build_app(need_sign_service=True)
    # ★ 轻量化（2026-11-04）：令牌响应自带心跳签名，拿令牌 = 心跳效果，
    #   每日任务不再需要独立的心跳请求（每客户端每天 24 → 16 次）。
    #   （11-04 事故的心跳修复由此替代；_self_heal 仍是宽限用尽的兜底。）
    runner = DailyRunner(app, dry_run=dry_run, log=_err, pan=pan, style=style,
                         rollout_targets=targets, rollout_per=per)
    try:
        rep = await runner.run(stages=picked)
    finally:
        await app.client.aclose()
        app.store.close()

    path = write_report(rep, app.config.daily.report_dir)
    _out(rep.as_dict())
    _err(f"[日报] {path}")
    return 1 if rep.errors else 0


async def _check_alive(limit: int) -> int:
    """巡检已发帖子的存活率。

    **这是本项目唯一拿得到的真实反馈** —— 平台不给点赞/评论数，
    但"帖子还在不在"可以查。它能回答：哪个频道愿意留我们的帖。

    编排本体在 `services/rollout.py`。
    """
    from qqdrive.services.rollout import check_alive

    app = build_app(need_sign_service=False)
    try:
        await check_alive(app, limit=limit, log=_err)
        _err("=== 按频道存活率 ===")
        for x in app.store.survival_report():
            _err("   %s / %s : %d/%d 存活 (%.0f%%)" % (
                x["guild_id"], x["channel_id"], x["alive"], x["total"],
                x["rate"] * 100))
    finally:
        await app.client.aclose()
        app.store.close()
    return 0


def _rate_probe_after(hours: int = 1) -> dict[str, Any] | None:
    """采集完顺手看一眼配额（用采集运行记录反推）。"""
    try:
        app = build_app(need_sign_service=False)
        try:
            return app.store.rate_probe(hours=hours)
        finally:
            app.store.close()
    except Exception:  # noqa: BLE001
        return None


async def _resolve(guild_id: str, limit: int) -> int:
    app = build_app()
    try:
        stats = await app.resolver.resolve_pending(guild_id=guild_id or None, limit=limit)
    finally:
        await app.client.aclose()
        app.store.close()
    _err(f"[完成] {json.dumps(stats.as_dict(), ensure_ascii=False)}")
    return 0


async def _agent(goal: str, mode: str, budget: int) -> int:
    app = build_app()
    agent = app.build_agent(budget=budget)
    try:
        result = await agent.run(goal, mode=mode)
    finally:
        await app.client.aclose()
        app.store.close()
    _err("[Agent] " + json.dumps(result.summary(), ensure_ascii=False))
    if not result.ok:
        _err(f"[失败] {result.error}")
        return 1
    if result.report:
        _out(result.report)
    elif result.profile:
        _out(result.profile)
    return 0


# --- 同步命令 ---


def _channels() -> int:
    app = build_app(need_sign_service=False)
    try:
        rows = [{"guild_id": c.guild_id, "name": c.name,
                 "member_count": c.member_count,
                 "feeds": len(app.store.list_feeds(guild_id=c.guild_id)),
                 "last_collected_at": c.last_collected_at}
                for c in app.store.list_channels()]
    finally:
        app.store.close()
    _out(rows)
    return 0


def _links(status: str, guild_id: str, limit: int) -> int:
    app = build_app(need_sign_service=False)
    try:
        links = app.store.list_links(status=status or None,
                                     guild_id=guild_id or None, limit=limit)
        rows = [{"kind": l.kind, "pan_type": l.pan_type, "status": l.resolve_status,
                 "share_url": l.share_url, "raw": l.raw[:60], "feed_id": l.feed_id}
                for l in links]
    finally:
        app.store.close()
    _out(rows)
    return 0


def _qq_accounts(check_joins: bool = False) -> int:
    """发帖 QQ 号池：列出（**只显示脱敏凭据**）。

    为什么单独一个命令：QQ 号与网盘号是**两套完全不同的凭据**（一个是发帖身份，
    一个是取材身份），混在一个列表里会让人误以为"加个网盘号就能多发"。

    单号时这里会明确说"未启用轮换" —— 那不是错误，是**设计如此**：
    只有一个号时轮换/冷却全是负担，系统刻意不介入。
    """
    from qqdrive.channels.qq_accounts import QQAccountPool, scan_qq_accounts
    from qqdrive.core.config import load_config

    cfg = load_config()
    try:
        pool = QQAccountPool.load(cfg.channel.qq_accounts_file,
                                  cfg.channel.qq_accounts_state)
    except Exception as exc:  # noqa: BLE001 - 凭据文件坏了必须喊出来
        print(f"QQ 账号池加载失败: {type(exc).__name__}: {exc}")
        return 1

    if pool is None:
        print("未启用多号轮换（需要 2 个及以上 enabled 且拿得到 token 的 QQ 号）。")
        print(f"  账号文件：{cfg.channel.qq_accounts_file}（不存在或不足 2 个）")
        # 为什么没启用？把幽灵号（配了但 token 文件不存在）点出来 ——
        # 静默跳过的话，用户会以为开了多号，其实一直是单号在跑。
        try:
            _usable, phantom = scan_qq_accounts(cfg.channel.qq_accounts_file)
        except Exception:  # noqa: BLE001
            _usable, phantom = [], []
        for acc in phantom:
            print(f"  ⚠️ 「{acc.name}」的 token 取不到"
                  f"（{acc.token_file or '未填 token_file'}）—— 先导出再重启轮换")
        print("  单号时系统行为与加这个功能之前完全一致 —— 这是设计如此，不是故障。")
        if check_joins and _usable:
            print()
            _print_join_coverage(_SimpleAccounts(_usable), cfg)
        print()
        print("要启用：")
        print("  1) 复制 config/qq_accounts.example.json → config/qq_accounts.json")
        print("  2) 每个号执行一次：tencent-channel-cli login --json")
        print("     + python tools/export_token.py --out <各自的 token 文件>")
        print("     ⚠️ 凭据管理器是**单条目** qq-cli:token，登录新号会覆盖旧的，")
        print("        所以必须**逐个登录、逐个导出**")
        return 0

    if pool.phantoms:
        for acc in pool.phantoms:
            print(f"⚠️ 「{acc.name}」token 取不到（{acc.token_file}），未参与轮换")
        print()

    print(f"{'别名':<14}{'凭据':<26}{'状态'}")
    print("-" * 60)
    for r in pool.status():
        state = (f"冷却中（{r['cooldown_left']}s）" if r["cooling"] else "可用")
        if r["fails"] and not r["cooling"]:
            state += f" 连续失败 {r['fails']} 次"
        if r["why"]:
            state += f"  {r['why'][:30]}"
        print(f"{r['label']:<14}{r['token']:<26}{state}")
    print(f"\n共 {len(pool)} 个号，当前可用 {len(pool.available())} 个")

    if check_joins:
        _print_join_coverage(pool, cfg)
    else:
        print("  加 `--joins` 可检查各号对投放池的**入群覆盖度**"
              "（token 有效 ≠ 能发帖：号不在频道里发出去也是「当前暂无权限」）")
    return 0


class _SimpleAccounts:
    """给 `_print_join_coverage` 用的小适配器（单号模式下没有 `QQAccountPool`）。"""

    def __init__(self, accounts) -> None:
        self.accounts = accounts


def _print_join_coverage(pool, cfg) -> None:
    """逐号探测「已加入多少投放池频道」。

    ⚠️ 为什么必须单独查：token 有效**不等于**能发帖。2026-10-16 实测踩过 ——
    轮换把一个没加入目标频道的号推上去，连发 8 条全是
    `ChannelError: 当前暂无权限`，整轮 `ok=0`。而 `qq-accounts` 只看 token，
    显示"3 个号全可用"，**完全看不出这个问题**。
    """
    import asyncio

    from qqdrive.channels.mcp_client import MCPClient
    from qqdrive.channels.token import FileTokenProvider
    from qqdrive.store.repository import Store

    # 投放池 = 护栏 allowed 并集，与 `app.py` / `pick_targets` 保持一致
    pool_ids: set[str] = set(cfg.publish.allowed_set)
    try:
        store = Store(cfg.store.db_path)
        try:
            pool_ids |= set(store.allowed_guild_ids())
            if cfg.publish.trust_joined:
                pool_ids |= set(store.joined_guild_ids())
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        print(f"\n⚠️ 取投放池失败（{type(exc).__name__}: {exc}），只报原始已加入数")

    async def _probe(acc) -> set[str]:
        client = MCPClient(cfg.channel, FileTokenProvider(acc.token_file))
        try:
            d = await client.call("get-my-join-guild-info", {})
            return {str(r.get("uint64GuildId"))
                    for r in (d.get("msgRspSortGuilds") or []) if r.get("uint64GuildId")}
        finally:
            await client.aclose()

    async def _all() -> list[tuple[str, set[str] | str]]:
        out = []
        for acc in pool.accounts:
            try:
                out.append((acc.name, await _probe(acc)))
            except Exception as exc:  # noqa: BLE001
                out.append((acc.name, f"{type(exc).__name__}: {str(exc)[:60]}"))
        return out

    try:
        rows = asyncio.run(_all())
    except Exception as exc:  # noqa: BLE001
        print(f"\n⚠️ 入群检查失败: {type(exc).__name__}: {exc}")
        return

    print(f"\n入群覆盖度（投放池共 {len(pool_ids)} 个频道）：")
    bad: list[str] = []
    minor: list[str] = []
    for name, got in rows:
        if isinstance(got, str):
            print(f"  {name:<8} ❌ 探测失败: {got}")
            bad.append(name)
            continue
        hit = len(pool_ids & got) if pool_ids else 0
        gap = len(pool_ids) - hit if pool_ids else 0
        if pool_ids and gap == 0:
            mark = "✅"
        elif pool_ids and gap <= 3:
            # ⚠️ 少量缺口**多半是「频道成员人数已达上限」**（永久，全网谁都加不进）。
            #    这种不会静默丢帖子：`publish()` 会**换号重试**，
            #    落到在群里的号就发出去了。所以是提示，不是故障。
            mark = "💡"
            minor.append(f"{name}(缺 {gap})")
        else:
            mark = "🔥"
            bad.append(name)
        print(f"  {name:<8} {mark} 覆盖 {hit}/{len(pool_ids)}（共加入 {len(got)} 个频道）")
    if bad:
        print(f"\n  🔥 {('、'.join(bad))} 入群缺口较大 —— 轮换到它会有相当比例的目标"
              f"「当前暂无权限」。")
        print("     补齐：python tools/join_pool.py <该号的 token 文件>")
    if minor:
        print(f"\n  💡 {('、'.join(minor))} 有零星缺口（通常是满员频道，永久加不进）—— "
              f"不会丢帖子：`publish()` 会换号重试，另一号在群里就发得出去。")
    if not bad and not minor:
        print("\n  ✅ 所有号对投放池全覆盖")


def _accounts(action: str, platform: str, label: str, cookie: str) -> int:
    """网盘多账号：列出 / 添加 / 删除。

    ⚠️ 列出时**只显示脱敏后的凭据**（`ck-ab…yz (2424字符)`）——
    明文 cookie 进终端就等于交出账号，也会被 shell 历史记住。
    """
    from qqdrive.services.accounts import AccountRegistry, AccountRotator

    if action == "list":
        try:
            reg = AccountRegistry.load()
        except Exception as exc:  # noqa: BLE001
            print(f"账号池加载失败: {type(exc).__name__}: {exc}")
            return 1
        rot = AccountRotator.load(reg)
        rows = rot.status()
        if not rows:
            print("没有配置任何网盘账号。")
            print("  1) 复制 config/accounts.example.json → config/accounts.json")
            print("  2) 填入 cookie 后重跑本命令")
            print("  （夸克/百度：浏览器 F12 复制 cookie 整串；迅雷：refresh_token 三件套）")
            return 0
        print(f"{'网盘':<8}{'别名':<14}{'凭据':<26}{'状态'}")
        print("-" * 66)
        for r in rows:
            state = "禁用" if not r["enabled"] else (
                f"冷却中（{r['cooldown_left']}s）" if r["cooling"] else "可用")
            if r["fails"] and not r["cooling"]:
                state += f" 连续失败 {r['fails']} 次"
            print(f"{r['platform']:<8}{r['label']:<14}{r['cookie']:<26}{state}")
            if r["why"] and r["cooling"]:
                print(f"{'':<8}└ {r['why'][:56]}")
        return 0

    if not platform:
        print("add/del 需要 --platform（quark / baidu / xunlei）")
        return 1
    if not label:
        print("add/del 需要 --label（账号别名）")
        return 1
    try:
        reg = AccountRegistry.load(env_fallback=False)
    except Exception as exc:  # noqa: BLE001
        print(f"账号池加载失败: {type(exc).__name__}: {exc}")
        return 1

    if action == "add":
        if not cookie:
            print("add 需要 --cookie（浏览器 F12 复制的整串）")
            return 1
        acc = reg.add(platform, cookie, label=label)
        reg.save()
        print(f"已保存 {acc.platform}/{acc.label}（{len(cookie)} 字符）→ {reg.path}")
        print("⚠️ 该文件已 gitignore，不要提交、不要外传。")
        return 0

    # del
    before = reg.count(platform)
    reg._data[platform] = [a for a in reg.accounts(platform) if a.label != label]
    reg.save()
    print(f"已删除 {platform}/{label}（{before} → {reg.count(platform)}）")
    return 0


def _xunlei(action: str, name: str, limit: int, no_intro: bool) -> int:
    """迅雷渠道：verify / list / share。

    ⚠️ **复用 `D:\\code\\redian` 的实现，不重写** —— 迅雷的 `refresh_token`
    兑一次就轮换，自己再存一份会把 redian 踢下线（详见 services/xunlei.py）。
    """
    from qqdrive.services import xunlei as xl

    ok, why = xl.available()
    if not ok:
        _err(f"[错误] 迅雷不可用: {why}")
        return 1

    if action == "verify":
        _out(xl.verify())
        _err(f"[配额] {xl.quota()}")
        return 0

    if action == "list":
        _out([{"name": x.get("name"), "kind": x.get("kind"),
               "from": x.get("_from") or "根", "id": x.get("id")}
              for x in xl.list_candidates(limit=limit)])
        return 0

    if action == "share":
        if not name:
            _err("[错误] share 需要资源名")
            return 2
        r = xl.bring_and_share(name, with_intro=not no_intro)
        _out(r.as_dict())
        return 0 if r.ok else 1

    _err(f"[错误] 未知动作 {action}（可选 verify/list/share）")
    return 2


def _quality(min_grade: str, limit: int) -> int:
    """频道质量评级。"""
    from qqdrive.services.quality import Grade, rank_channels, summarize
    app = build_app(need_sign_service=False)
    try:
        qs = rank_channels(app.store)
    finally:
        app.store.close()

    order = {"A": 0, "B": 1, "?": 2, "C": 3, "D": 4}
    if min_grade:
        try:
            cutoff = order[Grade(min_grade).value]
        except ValueError:
            _err(f"[错误] --min-grade 只能是 A/B/C/D，收到 {min_grade!r}")
            return 2
        qs = [q for q in qs if order[q.grade.value] <= cutoff]

    s = summarize(qs)
    _err(f"[概览] {s['channels']} 个频道，其中资源号 {s['resource_channels']} 个；"
         f"各档: {s['by_grade']}")
    _out([q.as_dict() for q in qs[:limit]])
    return 0


def _formats(guild_id: str, across: bool, min_grade: str) -> int:
    """发帖形式分析。"""
    from qqdrive.services.format_analysis import analyze_formats, summarize_across
    from qqdrive.services.quality import Grade, rank_channels
    app = build_app(need_sign_service=False)
    try:
        if across:
            qs = rank_channels(app.store)
            order = {"A": 0, "B": 1, "?": 2, "C": 3, "D": 4}
            cutoff = order[Grade(min_grade).value] if min_grade else 1
            gids = [q.guild_id for q in qs
                    if order[q.grade.value] <= cutoff and q.feeds > 0]
            _err(f"[跨频道] 汇总 {len(gids)} 个频道（不低于 {min_grade or 'B'} 档）")
            _out(summarize_across(app.store, gids))
        else:
            if not guild_id:
                _err("[提示] 需要 guild_id，或用 --across")
                return 2
            _out(analyze_formats(app.store, guild_id).as_dict())
    finally:
        app.store.close()
    return 0


def _match(resource: str) -> int:
    """频道匹配：哪些频道适合发（给定资源时）或整体定位清单。"""
    from qqdrive.services.matching import build_match_table, suggest_targets
    from qqdrive.services.quality import rank_channels
    app = build_app(need_sign_service=False)
    try:
        qs = rank_channels(app.store)
        order = {"A": 0, "B": 1, "?": 2, "C": 3, "D": 4}
        gids = [q.guild_id for q in qs
                if order[q.grade.value] <= 1 and q.feeds > 0]
        if resource:
            _out(suggest_targets(app.store, resource, gids))
        else:
            _out(build_match_table(app.store, gids))
    finally:
        app.store.close()
    return 0


def _analyze(guild_id: str) -> int:
    from qqdrive.services.analyzer import analyze_guild
    app = build_app(need_sign_service=False)
    try:
        profile = analyze_guild(app.store, guild_id).as_dict()
    finally:
        app.store.close()
    _out(profile)
    return 0


def _report(guild_id: str, out_path: str) -> int:
    from qqdrive.services.analyzer import analyze_guild
    from qqdrive.services.reporter import render_markdown
    app = build_app(need_sign_service=False)
    try:
        profile = analyze_guild(app.store, guild_id)
        links = app.store.list_links(guild_id=guild_id, status="ok")
        md = render_markdown(profile, raw_links=[
            {"pan_type": l.pan_type, "share_url": l.share_url, "feed_id": l.feed_id}
            for l in links])
    finally:
        app.store.close()
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(md)
        _err(f"[成功] 报告已写入 {out_path}")
    else:
        _out(md)
    return 0


def _tools() -> int:
    from qqdrive.agent.builtin_tools import build_registry
    _out(build_registry().describe())
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="qqdrive", description="腾讯频道网盘资源 Agent")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", help="通道连通性自检")
    sub.add_parser("tools", help="列出 Agent 可用工具")
    sub.add_parser("channels", help="列出本地已登记的频道")

    s = sub.add_parser("search", help="搜索腾讯频道并登记")
    s.add_argument("keyword")

    s = sub.add_parser("boards", help="列出频道版块")
    s.add_argument("guild_id")

    s = sub.add_parser("collect", help="采集频道帖子")
    s.add_argument("guild_id", nargs="?", default="", help="频道 ID；用 --all 则省略")
    s.add_argument("--all", action="store_true", help="采集本地全部已登记频道")
    s.add_argument("--pages", type=int, default=3)
    s.add_argument("--get-type", type=int, default=2, choices=(1, 2))
    s.add_argument("--min-grade", default="",
                   help="仅采集不低于该质量档的频道（A/B/C/D），与 --all 配合")
    s.add_argument("--max-channels", type=int, default=0,
                   help="本轮最多采几个频道（0=不限）。低内存环境下分批用")
    s.add_argument("--with-comments", action="store_true",
                   help="对正文没有线索的帖子补取评论（部分频道的口令藏在评论里）")
    s.add_argument("--max-comments", type=int, default=30,
                   help="单频道最多补取多少条评论，默认 30")

    s = sub.add_parser("comments", help="对正文没线索的帖子补取评论（口令常藏在评论里）")
    s.add_argument("guild_id", nargs="?", default="")
    s.add_argument("--all", action="store_true", help="对所有已登记频道执行")
    s.add_argument("--min-grade", default="", help="仅对不低于该质量档的频道")
    s.add_argument("--limit", type=int, default=200, help="每频道最多补多少条")

    s = sub.add_parser("resolve", help="解析资源线索（口令 → 分享链接）")
    s.add_argument("--guild-id", default="")
    s.add_argument("--limit", type=int, default=100)

    s = sub.add_parser("links", help="查看资源线索")
    s.add_argument("--status", default="")
    s.add_argument("--guild-id", default="")
    s.add_argument("--limit", type=int, default=50)

    s = sub.add_parser("quality", help="频道质量评级（决定采谁）")
    s.add_argument("--min-grade", default="", help="只看不低于该档的：A/B/C/D")
    s.add_argument("--limit", type=int, default=50)

    s = sub.add_parser("formats", help="发帖形式分析（大家都在用什么模板）")
    s.add_argument("guild_id", nargs="?", default="")
    s.add_argument("--across", action="store_true", help="跨频道汇总最通用的模板")
    s.add_argument("--min-grade", default="", help="跨频道时限定质量档，默认 B")

    s = sub.add_parser("publish", help="全链路：选材→换我方链→拟稿→发布")
    s.add_argument("guild_id", help="目标频道（必须在发布白名单内）")
    s.add_argument("channel_id", help="目标版块")
    s.add_argument("--limit", type=int, default=1, help="本次发几条，默认 1")
    s.add_argument("--pan", default="quark-own",
                   choices=("quark-own", "quark", "xunlei"),
                   help="素材源：quark-own=用我方夸克盘里已有的（不转存，默认）；"
                        "quark=转存他人链（需空间）；xunlei=用我方迅雷盘里已有的")
    s.add_argument("--style", default="guide",
                   choices=("minimal", "guide", "spec", "full", "category"))
    s.add_argument("--allow-adult", action="store_true",
                   help="放行带成人/擦边标记的素材（默认跳过，公开频道发这些有封禁风险）")
    s.add_argument("--dry-run", action="store_true", help="只演练不实际发布")

    s = sub.add_parser("rollout", help="对多个外部频道成批投放")
    s.add_argument("targets", help="guild_id:channel_id[:名称]，逗号分隔多个")
    s.add_argument("--per", type=int, default=3, help="每个目标发几条，默认 3")
    s.add_argument("--pan", default="quark-own",
                   choices=("quark-own", "quark", "xunlei"),
                   help="素材源：quark-own=用我方夸克盘里已有的（不转存，默认）；"
                        "quark=转存他人链（需空间）；xunlei=用我方迅雷盘里已有的")
    s.add_argument("--style", default="minimal",
                   choices=("minimal", "guide", "spec", "full", "category", "status"))
    s.add_argument("--allow-adult", action="store_true",
                   help="放行带成人/擦边标记的素材（默认跳过）")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("check-alive", help="巡检已发帖子的存活率（唯一真实反馈）")
    s.add_argument("--limit", type=int, default=200)

    s = sub.add_parser("daily", help="每日运营一轮：纳新→采集→解析→投放→巡检")
    s.add_argument("--stages", default="",
                   help="只跑指定阶段（逗号分隔）：retire,sync,discover,join,boards,"
                        "collect,resolve,rollout,alive；留空=全跑")
    s.add_argument("--pan", default="", choices=("", "quark-own", "quark", "xunlei"),
                   help="素材源，留空取 DAILY_PAN（默认 quark-own）")
    s.add_argument("--style", default="",
                   choices=("", "minimal", "guide", "spec", "full", "category", "status"),
                   help="拟稿形式，留空取 DAILY_STYLE")
    s.add_argument("--targets", type=int, default=0, help="本轮最多投几个目标")
    s.add_argument("--per", type=int, default=0, help="每个目标发几条")
    s.add_argument("--dry-run", action="store_true",
                   help="只演练：不 join、不发布（采集/解析照跑）")

    s = sub.add_parser("xunlei", help="迅雷渠道（复用 redian 实现）")
    s.add_argument("action", choices=("verify", "list", "share"),
                   help="verify=连通性+配额；list=列出盘里可发的素材；share=按资源名建我方分享链")
    s.add_argument("name", nargs="?", default="", help="share 时的资源名")
    s.add_argument("--limit", type=int, default=40, help="list 时最多列几条")
    s.add_argument("--no-intro", action="store_true", help="本次不带简介")

    s = sub.add_parser("qq-accounts",
                       help="发帖 QQ 号池（config/qq_accounts.json）：列出号与冷却状态")
    s.add_argument("--joins", dest="check_joins", action="store_true",
                   help="逐个探测各号对投放池的入群覆盖度（token 有效 ≠ 能发帖）")

    s = sub.add_parser("accounts", help="网盘多账号（config/accounts.json）")
    s.add_argument("action", choices=("list", "add", "del"),
                   help="list=列出账号与冷却状态；add=添加/更新一个账号；del=删除一个账号")
    s.add_argument("--platform", default="", choices=("", "quark", "baidu", "xunlei"),
                   help="网盘类型（add/del 时必填）")
    s.add_argument("--label", default="", help="账号别名（add/del 时必填）")
    s.add_argument("--cookie", default="",
                   help="cookie 整串（quark/baidu）；add 时必填")

    s = sub.add_parser("match", help="频道匹配：哪些频道适合发什么")
    s.add_argument("resource", nargs="?", default="", help="资源标题；留空则输出全部频道定位")

    s = sub.add_parser("analyze", help="频道画像")
    s.add_argument("guild_id")

    s = sub.add_parser("report", help="生成 Markdown 报告")
    s.add_argument("guild_id")
    s.add_argument("--out", default="")

    s = sub.add_parser("agent", help="Agent：一句话跑完整条链路")
    s.add_argument("goal")
    s.add_argument("--mode", default="pipeline", choices=("pipeline", "autonomous"))
    s.add_argument("--budget", type=int, default=200)

    a = p.parse_args(argv)

    if a.cmd == "probe":
        return asyncio.run(_probe())
    if a.cmd == "tools":
        return _tools()
    if a.cmd == "channels":
        return _channels()
    if a.cmd == "search":
        return asyncio.run(_search(a.keyword))
    if a.cmd == "boards":
        return asyncio.run(_boards(a.guild_id))
    if a.cmd == "collect":
        if not a.guild_id and not a.all:
            p.error("collect 需要 guild_id，或用 --all")
        return asyncio.run(_collect(a.guild_id, a.pages, a.get_type, a.all,
                                    a.min_grade, a.with_comments, a.max_comments,
                                    a.max_channels))
    if a.cmd == "comments":
        return asyncio.run(_comments(a.guild_id, a.limit, a.all, a.min_grade))
    if a.cmd == "resolve":
        return asyncio.run(_resolve(a.guild_id, a.limit))
    if a.cmd == "links":
        return _links(a.status, a.guild_id, a.limit)
    if a.cmd == "quality":
        return _quality(a.min_grade, a.limit)
    if a.cmd == "formats":
        return _formats(a.guild_id, a.across, a.min_grade)
    if a.cmd == "publish":
        return asyncio.run(_publish(a.guild_id, a.channel_id, a.limit,
                                    a.style, a.dry_run, a.pan,
                                    a.allow_adult))
    if a.cmd == "rollout":
        return asyncio.run(_rollout(a.targets, a.per, a.style, a.dry_run, a.pan,
                                    a.allow_adult))
    if a.cmd == "check-alive":
        return asyncio.run(_check_alive(a.limit))
    if a.cmd == "daily":
        return asyncio.run(_daily(a.stages, a.dry_run, a.pan, a.style,
                                  a.targets, a.per))
    if a.cmd == "xunlei":
        return _xunlei(a.action, a.name, a.limit, a.no_intro)
    if a.cmd == "qq-accounts":
        return _qq_accounts(getattr(a, "check_joins", False))
    if a.cmd == "accounts":
        return _accounts(a.action, a.platform, a.label, a.cookie)
    if a.cmd == "match":
        return _match(a.resource)
    if a.cmd == "analyze":
        return _analyze(a.guild_id)
    if a.cmd == "report":
        return _report(a.guild_id, a.out)
    if a.cmd == "agent":
        return asyncio.run(_agent(a.goal, a.mode, a.budget))

    p.error(f"未知命令: {a.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
