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
                   dry_run: bool) -> int:
    """全链路：选材 → 转存 → 换我方链 → 拟稿 → 发布。"""
    import sqlite3
    from qqdrive.services.composer import compose
    from qqdrive.services.format_analysis import parse_title_slots
    from qqdrive.services.quark import QuarkDrive

    app = build_app(need_sign_service=False)
    quark = None
    try:
        cfg = app.config
        if not cfg.quark.enabled:
            _err("[失败] 未配置 QUARK_COOKIE，无法转存")
            return 1
        quark = QuarkDrive(cfg.quark.cookie)

        con = sqlite3.connect(app.store.path)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """SELECT r.share_url, f.title FROM resource_link r
               JOIN feed f ON f.feed_id = r.feed_id
               WHERE r.resolve_status='ok' AND r.share_url LIKE '%pan.quark.cn%'
                 AND r.guild_id <> ?
               ORDER BY RANDOM() LIMIT ?""", (guild_id, limit)).fetchall()

        ok = fail = 0
        for i, row in enumerate(rows, 1):
            slots = parse_title_slots(row["title"])
            if not slots.name:
                continue
            tr = quark.bring_and_share(row["share_url"], resource_name=row["title"],
                                       save_dir=cfg.quark.save_dir, title=slots.name)
            if not tr.ok:
                fail += 1
                _err(f"  [{i}/{len(rows)}] 转存失败 {slots.name}: {tr.reason[:60]}")
                continue
            draft = compose(slots.name, tr.share_url, tr.passcode,
                            style=style, specs=tuple(slots.specs))
            res = await app.publisher.publish(guild_id, channel_id, draft,
                                              dry_run=dry_run)
            if res.ok:
                ok += 1
                _err(f"  [{i}/{len(rows)}] ✅ {draft.title[:24]} → {res.share_url or res.feed_id}")
            else:
                fail += 1
                _err(f"  [{i}/{len(rows)}] ❌ {draft.title[:24]}: {res.error[:60]}")
            # 发布间隔（令牌桶之外再加一层，双保险）
            if i < len(rows):
                await asyncio.sleep(cfg.publish.gap_seconds)
    finally:
        if quark:
            quark.close()
        await app.client.aclose()
        app.store.close()
    _err(f"[完成] 成功 {ok} / 失败 {fail}{'  (dry-run)' if dry_run else ''}")
    return 0 if fail == 0 else 1


async def _rollout(targets: str, per: int, style: str, dry_run: bool) -> int:
    """对多个外部频道成批投放。

    targets 格式：`guild_id:channel_id:名称,guild_id:channel_id:名称`

    逐目标推进，每个目标最多成功 `per` 条；由 Publisher 负责
    去重 / 黑名单 / 熔断 / 配额，本函数只负责"换下一个资源"的编排。
    """
    import sqlite3
    from qqdrive.services.composer import compose, resource_key
    from qqdrive.services.format_analysis import parse_title_slots
    from qqdrive.services.quark import QuarkDrive

    parsed = []
    for item in targets.split(","):
        parts = item.strip().split(":")
        if len(parts) < 2:
            _err(f"[跳过] 目标格式不对: {item!r}（应为 guild_id:channel_id[:名称]）")
            continue
        parsed.append((parts[2] if len(parts) > 2 else parts[0], parts[0], parts[1]))
    if not parsed:
        _err("[失败] 没有有效目标")
        return 2

    app = build_app(need_sign_service=False)
    quark = None
    try:
        cfg = app.config
        if not cfg.quark.enabled:
            _err("[失败] 未配置 QUARK_COOKIE")
            return 1
        quark = QuarkDrive(cfg.quark.cookie)

        con = sqlite3.connect(app.store.path)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """SELECT DISTINCT r.share_url, f.title FROM resource_link r
               JOIN feed f ON f.feed_id = r.feed_id
               WHERE r.resolve_status='ok' AND r.share_url LIKE '%pan.quark.cn%'
               ORDER BY RANDOM() LIMIT ?""", (per * len(parsed) * 6,)).fetchall()

        _err(f"[准备] {len(parsed)} 个目标 × {per} 条，转存备选池…")
        pool, seen = [], set()
        for r in rows:
            if len(pool) >= per * len(parsed) * 3:
                break
            sl = parse_title_slots(r["title"])
            if len(sl.name) < 2:
                continue
            k = resource_key(sl.name)
            if not k or k in seen:
                continue
            seen.add(k)
            tr = quark.bring_and_share(r["share_url"], resource_name=r["title"],
                                       save_dir=cfg.quark.save_dir, title=sl.name)
            if tr.ok:
                pool.append({"sl": sl, "url": tr.share_url, "pwd": tr.passcode})
        _err(f"[准备] 备选池 {len(pool)} 条")

        total = {"ok": 0, "dup": 0, "blocked": 0, "fail": 0}
        pi = 0
        for name, gid, ch in parsed:
            _err(f"--- {name} ({gid}/{ch}) ---")
            got = 0
            while got < per and pi < len(pool):
                p = pool[pi]
                sl = p["sl"]
                d = compose(sl.name, p["url"], p["pwd"], style=style,
                            specs=tuple(sl.specs), status=sl.status)
                r = await app.publisher.publish(gid, ch, d, dry_run=dry_run)
                if r.ok:
                    got += 1
                    total["ok"] += 1
                    _err(f"   ✅ {d.title[:26]}  → {r.feed_id or '-'}")
                    pi += 1
                elif r.duplicated:
                    total["dup"] += 1
                    pi += 1                     # 换下一个资源
                    continue
                elif r.blocked:
                    total["blocked"] += 1
                    _err(f"   ⛔ {r.error[:60]}")
                    break                       # 整个目标不可发，换下一个目标
                else:
                    total["fail"] += 1
                    _err(f"   ❌ {d.title[:22]}  {r.error[:52]}")
                    if app.publisher.tripped(gid, ch):
                        _err("   [熔断] 该目标连续失败达上限，跳过")
                        break
                    # 失败不算"已发"，换下一个资源继续试
                    pi += 1
                await asyncio.sleep(cfg.publish.gap_seconds)
            _err("")
    finally:
        if quark:
            quark.close()
        await app.client.aclose()
        app.store.close()
    _err(f"[完成] {json.dumps(total, ensure_ascii=False)}{'  (dry-run)' if dry_run else ''}")
    return 0


async def _check_alive(limit: int) -> int:
    """巡检已发帖子的存活率。

    这是本项目**唯一拿得到的真实反馈** —— 平台不给点赞/评论数，
    但"帖子还在不在"可以查。它能回答：哪个频道愿意留我们的帖。
    """
    import collections
    app = build_app(need_sign_service=False)
    try:
        recs = app.store.list_published(limit=limit)
        _err(f"[巡检] {len(recs)} 条已发帖记录")
        stat = collections.Counter()
        for i, r in enumerate(recs, 1):
            gid, ch = r["guild_id"], r["channel_id"]
            fid = r.get("feed_id") or ""
            name = r.get("resource_name") or ""
            if not fid:
                stat["(无 feed_id，跳过)"] += 1
                continue
            alive = True
            try:
                await app.client.call("get-feed-detail", {"feed_id": fid, "guild_id": gid})
                stat["存活"] += 1
            except QQDriveError:
                alive = False
                stat[f"已删·{gid}"] += 1
            app.store.record_survival(gid, ch, r["resource_key"], feed_id=fid,
                                      resource_name=name, alive=alive)
            if i % 10 == 0:
                _err(f"   …{i}/{len(recs)}")
            await asyncio.sleep(2.0)
        _err(f"[巡检完成] {dict(stat)}")
        _err("=== 按频道存活率 ===")
        for x in app.store.survival_report():
            _err("   %s / %s : %d/%d 存活 (%.0f%%)" % (
                x["guild_id"], x["channel_id"], x["alive"], x["total"], x["rate"]*100))
    finally:
        await app.client.aclose(); app.store.close()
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
    from qqdrive.services.quality import Grade, rank_channels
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

    s = sub.add_parser("publish", help="全链路：选材→转存→换我方链→拟稿→发布")
    s.add_argument("guild_id", help="目标频道（必须在发布白名单内）")
    s.add_argument("channel_id", help="目标版块")
    s.add_argument("--limit", type=int, default=1, help="本次发几条，默认 1")
    s.add_argument("--style", default="guide",
                   choices=("minimal", "guide", "spec", "full", "category"))
    s.add_argument("--dry-run", action="store_true", help="只演练不实际发布")

    s = sub.add_parser("rollout", help="对多个外部频道成批投放")
    s.add_argument("targets", help="guild_id:channel_id[:名称]，逗号分隔多个")
    s.add_argument("--per", type=int, default=3, help="每个目标发几条，默认 3")
    s.add_argument("--style", default="minimal",
                   choices=("minimal", "guide", "spec", "full", "category", "status"))
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("check-alive", help="巡检已发帖子的存活率（唯一真实反馈）")
    s.add_argument("--limit", type=int, default=200)

    s = sub.add_parser("xunlei", help="迅雷渠道（复用 redian 实现）")
    s.add_argument("action", choices=("verify", "list", "share"),
                   help="verify=连通性+配额；list=列出盘里可发的素材；share=按资源名建我方分享链")
    s.add_argument("name", nargs="?", default="", help="share 时的资源名")
    s.add_argument("--limit", type=int, default=40, help="list 时最多列几条")
    s.add_argument("--no-intro", action="store_true", help="本次不带简介")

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
                                    a.style, a.dry_run))
    if a.cmd == "rollout":
        return asyncio.run(_rollout(a.targets, a.per, a.style, a.dry_run))
    if a.cmd == "check-alive":
        return asyncio.run(_check_alive(a.limit))
    if a.cmd == "xunlei":
        return _xunlei(a.action, a.name, a.limit, a.no_intro)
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
