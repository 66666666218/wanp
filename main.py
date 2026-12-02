"""gzhzdfw CLI —— 公众号选题二创流水线

常用命令:
  python main.py list                      列出 redian 里值得洗的候选
  python main.py run --limit 3             洗稿出稿(存 outputs/)
  python main.py run --push                出稿并直接投公众号草稿箱
  python main.py push <article_id>         把已出稿的文章投草稿箱
  python main.py nurture                   出一篇养号原创稿(不带任何链接)
  python main.py account --list            管理多个公众号账号
  python main.py status                    查看处理记录
  python main.py rescan                    用当前规则重扫已出稿(修规则后必跑)
  python main.py check                     自检公众号凭证/LLM 是否可用
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

from config.settings import settings
from core import db
from core import log as _log
from sources import redian_source


def cmd_list(a: argparse.Namespace) -> int:
    done = db.processed_ids()
    cds = redian_source.list_candidates(
        days=a.days, only_swapped=not a.all, keyword=a.keyword,
        limit=a.limit, exclude_ids=done,
    )
    if not cds:
        print("无候选。试试 --days 30 或 --all")
        return 0
    print(f"{'ID':>6} {'评分':>5} {'阅读':>7} {'换链':>4}  标题")
    print("-" * 92)
    for c in cds:
        print(f"{c.article_id:>6} {c.score:>5} {c.read_num:>7} {'是' if c.swapped else '否':>4}  {c.title[:52]}")
    print(f"\n共 {len(cds)} 条 (已排除处理过的 {len(done)} 条)")
    return 0


def cmd_run(a: argparse.Namespace) -> int:
    from pipeline.runner import batch, process
    from sources.redian_source import list_candidates

    if a.id:
        cds = [c for c in list_candidates(days=0, only_swapped=False, limit=5000)
               if c.article_id == a.id]
        if not cds:
            print(f"未找到 article_id={a.id}")
            return 1
        for c in cds:
            process(c, variants=a.variants, style=a.style, push=a.push,
                    extra_instruction=a.instruction or "", theme=a.theme,
                    force_mode=a.mode, account_id=a.account)
        return 0

    batch(days=a.days, limit=a.limit, keyword=a.keyword,
          only_swapped=not a.all, variants=a.variants, style=a.style,
          push=a.push, extra_instruction=a.instruction or "", theme=a.theme,
          force_mode=a.mode, account_id=a.account)
    return 0


def cmd_push(a: argparse.Namespace) -> int:
    # ★ 走 dispatch 而不是直连 wechat_draft: 官方 API 与 mp 后台 cookie 两条路,
    #   有哪个用哪个。直连官方 API 时, 没配 AppSecret 的号一律失败。
    from pipeline import cover_pick
    from publishers import dispatch

    # ★ 用 db.session(): sqlite 的 `with conn` 只管事务、不关连接, 会漏 Connections
    with db.session() as c:
        rows = list(c.execute("SELECT * FROM rewrite_tasks WHERE article_id=? "
                              "ORDER BY variant_no", (a.id,)))
    if not rows:
        print(f"没有 article_id={a.id} 的处理记录, 请先 run")
        return 1
    # 多版稿件: 优先投"用户选定的那一版"; 没选定就投原创度最高的成稿版
    if a.variant:
        row = next((r for r in rows if r["variant_no"] == a.variant), None)
        if row is None:
            print(f"没有第 {a.variant} 版")
            return 1
    else:
        row = next((r for r in rows if r["picked"]), None)
        if row is None:
            row = max((r for r in rows if r["html_path"]),
                      key=lambda r: (1 if (r["compliance"] or "clean") == "clean" else 0,
                                     1 if not (r["facts"] or r["facts_missing"]) else 0,
                                     r["orig_score"] or 0, r["image_count"] or 0),
                      default=rows[0])
        print(f"投放第 {row['variant_no']} 版"
              f"{'（已选定）' if row['picked'] else '（未选定，取原创度最高）'}")
    html = Path(row["html_path"]).read_text(encoding="utf-8") if row["html_path"] else ""
    if not html:
        print("该记录没有产出的 HTML")
        return 1
    target = a.account if a.account is not None else int(row["account_id"] or 0)
    title = row["new_title"] or row["src_title"]

    # ★ 同号重复投由 dispatch 统一拦(传 source + force), 这里不再重复判断 ——
    #   两处各判一套, 迟早出现"CLI 拦住但网页没拦"的不一致。
    #   这里只留"跨号分发"这条业务策略提醒: 它需要 CLI 语境问清楚, 不适合丢给投放层。
    pushed = [x for x in (row["pushed_accounts"] or "").split(",") if x.strip()]
    if pushed and str(target) not in pushed and not a.force:
        print(f"! 这篇已经投过账号 {', '.join(pushed)}, 现在要再投 id={target} —— "
              f"同一篇内容出现在多个号里, 平台侧容易判定为同源矩阵。")
        print("  确认继续请加 --force")
        return 1

    if a.test:
        # ★ 测试稿两件事: 标题打标记(后台一眼能认出并删掉), 且**不写库**
        #   写库会把这篇标成 drafted, 之后正常流程会以为"这个资源已经发过了"。
        title = f"【测试勿发】{title}"[:64]
        print("测试模式: 标题加【测试勿发】前缀, 成功后不写库(不污染已发进度)")
    try:
        res = dispatch.push_draft(
            title=title,
            html=html, digest=row["digest"] or "",
            cover=cover_pick.cover_for_task(row).url,
            my_links=db.my_links_of(row),
            dry_run=a.dry_run,
            account_id=target,
            source=row["html_path"] or "",
            force=bool(getattr(a, "force", False)),
        )
    except Exception as e:  # noqa: BLE001
        print(f"投放失败: {e}")
        return 1
    print(f"[{res.account_name}] {res.message}")
    if res.media_id and not a.test:
        # ★ 登记逻辑收敛在 db.mark_pushed —— 原先这里自己拼 pushed_accounts,
        #   和 Web 端各拼一套, 结果库里出现了两种格式(见 core/db.parse_pushed)。
        db.mark_pushed(row["id"], res.account_id, res.media_id)
        # ★ 投出去的那版就是"选定版" —— 不标记的话下次不带 --variant 时,
        #   默认还会投 picked=1 的旧版本, 等于同一个号里堆两个不同的稿。
        #   server/routers/tasks.py 一直是这么做的, CLI 这条路之前漏了。
        db.pick(row["article_id"], row["variant_no"],
                account_id=res.account_id or row["account_id"])
    elif res.media_id and a.test:
        print("→ 去后台「内容管理 → 草稿箱」确认这篇存在，然后删掉它")
    return 0


def cmd_push_pending(a: argparse.Namespace) -> int:
    """把"已出稿、还没投"的安全版本批量投进草稿箱。

    为什么需要: 出稿和投放是两步。`AUTO_PUSH=0` 时 cron 只落本地,
    实测 37 篇成稿里有 26 篇一直没进草稿箱 —— 对"写公众号草稿"来说,
    这条链其实没走完。网页有"批量投放", 这里补一个等价的命令行入口。
    """
    from pipeline import cover_pick, filters
    from publishers import dispatch

    groups: dict[int, list] = {}
    cut = 0.0
    if getattr(a, "today", False):
        from datetime import datetime
        cut = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    elif getattr(a, "days", 0):
        cut = time.time() - float(a.days) * 86400
    for r in db.list_tasks(2000, kind="resource"):
        if cut and float(r["updated_at"] or r["created_at"] or 0) < cut:
            continue
        # ★ --account 是"只补这个号名下的稿", 不是"把别号的稿改投到这个号":
        #   后者会把 C 号的稿塞进 A 号草稿箱, 多账号下是事故。
        if a.account is not None and int(r["account_id"] or 0) != int(a.account):
            continue
        groups.setdefault(r["article_id"], []).append(r)

    todo: list[tuple[int, object, int]] = []
    for aid, vs in groups.items():
        # 已经投过任何一版的文章不再动 —— 避免同一篇在草稿箱里出现两份
        if any(v["status"] == "drafted" for v in vs):
            continue
        # 内容红线必须在这里再拦一道: 库里的历史成稿可能是规则收紧之前生成的
        # (实测待投清单里混着《…1-68集》《…100页PDF》这类现在已明确不发的)
        if filters.blocked_reason(vs[0]["src_title"] or ""):
            continue
        eligible = [v for v in vs
                    if v["status"] == "rewritten" and v["html_path"]
                    and Path(v["html_path"]).exists()
                    and (v["compliance"] or "clean") != "block"]
        if not a.allow_review:
            eligible = [v for v in eligible if (v["orig_level"] or "") == "safe"]
        if not eligible:
            continue
        picked = [v for v in eligible if v["picked"]]
        best = picked[0] if picked else max(
            eligible, key=lambda v: (1 if (v["compliance"] or "clean") == "clean" else 0,
                                     1 if not (v["facts"] or v["facts_missing"]) else 0,
                                     v["orig_score"] or 0, v["image_count"] or 0))
        # 成稿标题也要过红线: 历史稿可能是规则收紧前生成的
        if filters.blocked_reason(best["new_title"] or ""):
            continue
        target = a.account if a.account is not None else int(best["account_id"] or 0)
        pushed = set().union(*(db.pushed_ids(v["pushed_accounts"]) for v in vs))
        if target in pushed:
            continue
        todo.append((aid, best, target))
    if a.limit:
        todo = todo[:a.limit]
    if not todo:
        print("没有待投放的稿子（都投过 / 没有 safe 版本 / 没有 HTML）")
        return 0

    print(f"待投 {len(todo)} 篇" + ("（dry-run，不实际创建草稿）" if a.dry_run else ""))
    ok = fail = 0
    for aid, best, target in todo:
        print(f"  #{aid} v{best['variant_no']} → 账号 {target}: {best['new_title'][:40]}")
        if a.dry_run:
            continue
        try:
            html = Path(best["html_path"]).read_text(encoding="utf-8")
            # ★ 封面必须走 cover_for_task：成品无图时它还会借同资源/同类高阅读的
            #   CDN 封面。之前只用 resolve_cover，0 图稿投出去就是一块灰。
            picked = cover_pick.cover_for_task(best)
            if not picked.ok:
                print("     ! 没找到可用封面（草稿会无封面）")
            res = dispatch.push_draft(
                title=best["new_title"] or best["src_title"],
                html=html, digest=best["digest"] or "",
                cover=picked.url,
                my_links=db.my_links_of(best),
                account_id=target,
                source=best["html_path"],
            )
            db.mark_pushed(best["id"], res.account_id, res.media_id, best["html_path"])
            db.pick(aid, best["variant_no"], account_id=res.account_id or target)
            ok += 1
            print(f"    ✓ {res.account_name}: {res.message}")
        except Exception as e:  # noqa: BLE001 - 单篇失败不拖垮整批
            fail += 1
            print(f"    ✗ {e}")
    print(f"完成: 成功 {ok} · 失败 {fail}")
    return 0 if fail == 0 else 1


def cmd_pick(a: argparse.Namespace) -> int:
    db.pick(a.id, a.variant)
    print(f"已选定 article_id={a.id} 的第 {a.variant} 版")
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    rows = db.list_tasks(a.limit)
    if not rows:
        print("暂无记录")
        return 0
    print(f"{'ID':>6} {'版':>3} {'风格':>10} {'排版':>6} {'图':>3} {'字数':>6} {'状态':>10} 新标题")
    print("-" * 106)
    for r in rows:
        mark = "★" if r["picked"] else " "
        th = r["theme"] if "theme" in r.keys() else ""
        print(f"{r['article_id']:>6} {r['variant_no']:>3} {r['style'] or '-':>10} "
              f"{th or '-':>6} {r['image_count']:>3} {r['word_count']:>6} {r['status']:>10}{mark} "
              f"{(r['new_title'] or r['src_title'])[:34]}")
        if r["error"]:
            print(f"        ! {r['error'][:80]}")
    return 0


def cmd_rm(a: argparse.Namespace) -> int:
    """删除某篇的版本记录(不删 outputs 里的文件), 便于用新参数重跑"""
    with db.session() as c:
        n = c.execute("DELETE FROM rewrite_tasks WHERE article_id=?", (a.id,)).rowcount
    print(f"已删除 article_id={a.id} 的 {n} 条版本记录(文件保留在 outputs/)")
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    """近 N 天的样本报告: 成稿质量 / 决策分布 / 爆款例外 / 每日产出。

    用途: 跑两天后先看数据再调策略。只读本地库, 不发任何网络请求。
    """
    import statistics
    from datetime import datetime

    days = max(1, int(a.days or 2))
    cut = time.time() - days * 86400
    acct = a.account
    cond, args = ("", []) if acct is None else (" AND COALESCE(account_id,0)=?", [int(acct)])
    with db.session() as c:
        tasks = list(c.execute(
            "SELECT * FROM rewrite_tasks WHERE created_at >= ?" + cond + " ORDER BY id",
            (cut, *args)))
        decisions = list(c.execute(
            "SELECT action, COUNT(*) n FROM decisions WHERE created_at >= ?" + cond
            + " GROUP BY action", (cut, *args)))
        proven = c.execute(
            "SELECT COUNT(*) FROM decisions WHERE created_at >= ?" + cond
            + " AND reasons LIKE '%爆款例外%'", (cut, *args)).fetchone()[0]

    def med(key):
        vals = sorted(int(t[key] or 0) for t in tasks if t[key])
        return int(statistics.median(vals)) if vals else 0

    def counter(key):
        out: dict[str, int] = {}
        for t in tasks:
            k = str(t[key] or "—")
            out[k] = out.get(k, 0) + 1
        return out

    print(f"样本窗口: 近 {days} 天" + (f" · 账号 {acct}" if acct is not None else " · 全部账号"))
    print(f"成稿任务: {len(tasks)} 版 / {len({t['article_id'] for t in tasks})} 篇")
    print("  状态:", counter("status"))
    print("  原创:", counter("orig_level"), " 合规:", counter("compliance"))
    dup = sum(1 for t in tasks if t["status"] == "dup" or (t["dup"] or ""))
    print(f"  撞车: {dup} 版")
    print(f"  字数中位 {med('word_count')} · 图中位 {med('image_count')} · "
          f"token 中位 {med('tokens')} · 原创分中位 {med('orig_score')}")
    fails = [(t["error"] or "")[:60] for t in tasks if t["status"] == "failed"]
    if fails:
        print("  失败:", len(fails), "→", fails[:3])
    print("决策变化:", {k: v for k, v in decisions} or "—",
          f" · 爆款例外 {int(proven or 0)} 条")

    per_day: dict[str, dict] = {}
    for t in tasks:
        day = datetime.fromtimestamp(float(t["updated_at"] or t["created_at"] or 0)).strftime("%m-%d")
        d = per_day.setdefault(day, {"v": 0, "a": set(), "drafted": 0})
        d["v"] += 1
        d["a"].add(t["article_id"])
        if t["status"] == "drafted":
            d["drafted"] += 1
    if per_day:
        print("每日产出:")
        for day in sorted(per_day):
            d = per_day[day]
            print(f"  {day}: {len(d['a'])} 篇 / {d['v']} 版 / 已投 {d['drafted']}")

    # 题材簇: 同一批稿里反复出现的 4-gram。只观察, 不改策略;
    # 用来判断"是不是一天全在发同一个题材"(类目多样性只看大类, 抓不到这种)。
    try:
        from collections import Counter as _Counter

        from sources.demand import grams as _grams

        cnt = _Counter()
        for t in tasks:
            for g in set(_grams(t["src_title"] or "")):
                cnt[g] += 1
        clusters = [(g, n) for g, n in cnt.most_common(12) if n >= 3]
        if clusters:
            print("题材簇(4-gram, ≥3 篇): " +
                  " · ".join(f"{g}×{n}" for g, n in clusters))
    except Exception:  # noqa: BLE001 - 统计失败不影响报告
        pass

    if tasks:
        safe = sum(1 for t in tasks if t["orig_level"] == "safe")
        print(f"安全率: {safe}/{len(tasks)} = {safe / len(tasks):.0%}")
    return 0


def cmd_clean(a: argparse.Namespace) -> int:
    """清理 outputs/ 里的旧成稿。

    每次出稿都会新建一个带时间戳的目录, 跑久了会堆很多。
    默认**只报告不删除**; 确认无误再加 --apply。
    已选定/已投草稿的版本对应的文件一律保留。
    """
    out = Path(settings.output_dir)
    if not out.exists():
        print("outputs/ 不存在")
        return 0
    keep: set[str] = set()
    for r in db.list_tasks(1000):
        if r["picked"] or r["status"] == "drafted":
            for k in ("md_path", "html_path"):
                if r[k]:
                    keep.add(str(Path(r[k]).parent.resolve()).lower())

    cutoff = time.time() - a.days * 86400
    victims: list[tuple[Path, int]] = []
    for d in out.iterdir():
        if not d.is_dir():
            continue
        try:
            mtime = max((f.stat().st_mtime for f in d.rglob("*") if f.is_file()), default=d.stat().st_mtime)
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        except OSError:
            continue
        if mtime < cutoff and str(d.resolve()).lower() not in keep:
            victims.append((d, size))

    victims.sort(key=lambda x: x[0].stat().st_mtime)
    total = sum(s for _, s in victims)
    print(f"超过 {a.days} 天且未选定/未投放的成稿目录: {len(victims)} 个, "
          f"约 {total/1024/1024:.1f} MB")
    for d, s in victims[:20]:
        print(f"  {d.name}  ({s/1024:.0f} KB)")
    if len(victims) > 20:
        print(f"  ... 另有 {len(victims)-20} 个")

    if not a.apply:
        print("\n这是预演。确认后加 --apply 才会真的删除。")
        return 0
    import shutil

    n = 0
    for d, _ in victims:
        try:
            shutil.rmtree(d)
            n += 1
        except OSError as e:
            print(f"  删除失败 {d.name}: {e}")
    print(f"已删除 {n} 个目录")
    return 0


def cmd_rescan(a: argparse.Namespace) -> int:
    """用当前规则重扫已出稿。

    检测规则会迭代(比如修掉"最好查一下"这类误报), 库里存的是**当时**的结论,
    不重扫的话旧结论会一直误导"批量投草稿"的筛选。
    """
    from pipeline import aiflavor, compliance, originality

    rows = db.list_tasks(a.limit)
    n = 0
    filled = 0
    orig_fixed = 0
    for r in rows:
        if not r["md_path"] or not Path(r["md_path"]).exists():
            continue
        txt = Path(r["md_path"]).read_text(encoding="utf-8")
        c = compliance.check(txt)
        f = aiflavor.check(txt)
        sets: dict[str, object] = {}
        if (r["compliance"] or "") != c.level:
            sets["compliance"] = c.level
        if (r["flavor_score"] or 0) != f.score:
            sets["flavor_score"] = f.score
        # 历史成稿没记我方链接 → 从数据源回填, 否则投放前的白名单审计会一直跳过
        if not (r["my_links"] or ""):
            ml = redian_source.my_pan_links(r["article_id"])
            if ml:
                sets["my_links"] = "\n".join(ml)
                filled += 1
        # 原创度也要重算: 早期记录的分数是 0/空(调试期留下的), 展示成"高风险",
        # 而"批量投草稿"是按原创度筛的 —— 不修就会把好稿筛掉、把坏稿放进去。
        if a.orig and (not r["orig_score"] or not (r["orig_level"] or "")):
            src = ""
            try:
                from sources.mp_fetcher import fetch_article

                src = fetch_article(r["src_url"] or "").text
            except Exception:  # noqa: BLE001
                src = redian_source.article_text(r["article_id"])
                if src:
                    print(f"  {r['article_id']} v{r['variant_no']}: 抓不到原文, "
                          f"用 redian 存的 {len(src)} 字降级比对(分数会偏高)")
            if src:
                o = originality.check(txt, src)
                sets["orig_score"] = o.score
                sets["orig_level"] = o.level
                orig_fixed += 1
        if sets:
            cols = ", ".join(f"{k}=?" for k in sets)
            with db.session() as cc:
                cc.execute(f"UPDATE rewrite_tasks SET {cols} WHERE id=?",
                           (*sets.values(), r["id"]))
            n += 1
            if "compliance" in sets:
                print(f"  {r['article_id']} v{r['variant_no']}: "
                      f"{r['compliance'] or '-'} → {c.level}")
            if "orig_score" in sets:
                print(f"  {r['article_id']} v{r['variant_no']}: 原创度 "
                      f"{r['orig_score'] or 0} → {sets['orig_score']} [{sets['orig_level']}]")
    print(f"复核 {len(rows)} 条, 修正 {n} 条(回填链接 {filled} 条, 重算原创度 {orig_fixed} 条)")
    return 0


def _stats_interactions(a: argparse.Namespace, accts: dict, mp_stats) -> int:
    """互动数据（点赞/在看/分享/留言）采集与报表。

    单篇详情页是 SSR 页面、且有频控，所以默认只拉**最近 N 篇**
    （`--limit`，默认 10），每篇之间限速。`--probe` 额外把原始 HTML
    存下来，用于微信改版后重新校准解析器。
    """
    limit = int(getattr(a, "limit", 0) or 0) or 10
    probe = bool(getattr(a, "probe", False))
    saved_total = 0
    for aid, acct in accts.items():
        rows = mp_stats.fetch_article_stats(acct, days=a.days)
        if not rows:
            print(f"\n== {acct.label}（{aid}）· 近 {a.days} 天没有已发表文章 ==")
            continue
        probe_path = ""
        if probe:
            probe_path = str(Path("outputs") / f"detailpage_{aid}.html")
        items = mp_stats.fetch_article_interactions(
            acct, rows, limit=limit,
            min_interval=float(getattr(a, "interval", 2.0) or 2.0),
            probe_path=probe_path)
        # 当天还没有快照行时用这份 meta 补 title/ref_date，避免写出空标题的幽灵行
        meta = {(int(r["msg_id"]), int(r.get("item_idx") or 1)): r
                for r in rows if r.get("msg_id")}
        saved_total += mp_stats.save_interactions(aid, items, meta=meta)
        print(f"\n== {acct.label}（{aid}）· 互动数据 {len(items)}/{min(limit, len(rows))} 篇 ==")
        for (mid, idx), it in sorted(
                items.items(), key=lambda kv: -(kv[1].get("read_uv") or 0)):
            daily = mp_stats.aggregate_daily(it.get("daily") or [])
            peak = max(daily.values()) if daily else 0
            reads = it.get("read_uv") or 0
            inter = sum(it.get(k) or 0 for k in ("like", "zaikan", "share", "comment"))
            rate = f"{inter / reads * 100:.2f}%" if reads else "—"
            print(f"  阅读 {reads:>5} · 赞 {it.get('like') or 0:>3} · "
                  f"在看 {it.get('zaikan') or 0:>3} · 分享 {it.get('share') or 0:>3} · "
                  f"留言 {it.get('comment') or 0:>3} · 互动率 {rate:>7}"
                  f"{f' · 峰值日 {peak}' if peak else ''}")
    if not saved_total:
        print("\n  没有采到互动数据。可能原因：会话已失效，或页面结构变了"
              "（用 --probe 保存原始 HTML 后核对解析器）")
        return 1
    print(f"\n  已写入 {saved_total} 篇的互动数据")
    _print_interaction_report(a, mp_stats)
    _print_decay(a, mp_stats)
    return 0


def _print_decay(a: argparse.Namespace, mp_stats) -> None:
    """打印单篇阅读的衰减曲线（发布后第几天起量/第几天死）。

    这是"什么时候该补采/什么时候该放弃一篇"的直接依据：
    峰值在第 1 天的题材值得隔天再看一眼，Day0 就死的题材不用再投入。
    """
    prof = mp_stats.decay_profile(account_id=int(a.account or 0), days=a.days)
    if not prof["samples"]:
        print(f"\n  近 {a.days} 天还没有采到单篇每日序列"
              "（跑 stats --interactions 时会顺带落库）")
        return
    print(f"\n== 阅读衰减曲线（近 {a.days} 天，{prof['samples']} 篇有序列） ==")
    bars = prof["by_day"]
    peak = max(bars.values()) if bars else 0
    for day, med in bars.items():
        width = int(round(med / peak * 40)) if peak else 0
        print(f"  第 {day} 天  中位 {med:>5}  {'█' * width}")
    tops = sorted(prof["peak_day"].items(), key=lambda kv: -kv[1])[:3]
    print("  峰值日分布: " + " · ".join(f"第{d}天 {n} 篇" for d, n in tops))


def _print_interaction_report(a: argparse.Namespace, mp_stats) -> None:
    """打印互动率排行（只读库，不发请求）。

    除互动率外同时显示**完读率**与**粉丝数**：
    互动率必须配粉丝量看（0–2 粉的号 8% 互动率绝对量也只有个位数），
    完读率则用来区分"没人点"和"点进来没看完" —— 这两种问题的处方完全不同。
    """
    rep = mp_stats.interaction_report(account_id=int(a.account or 0), days=a.days)
    if not rep:
        print(f"\n  近 {a.days} 天还没有采过互动数据（先跑 stats --interactions）")
        return
    print(f"\n== 互动率排行（近 {a.days} 天，仅含已采集的 {len(rep)} 篇） ==")
    print(f"  {'互动率':>7} {'完读':>6} {'粉':>4} {'阅读':>6}  "
          f"{'赞':>3} {'在看':>3} {'分享':>3} {'留言':>3}  标题")
    for r in rep[:a.top]:
        rate = f"{r['rate'] * 100:.2f}%" if r["rate"] is not None else "—"
        # 0.0 是"真的没人读完"，不是缺失，所以判 None 而不判真假值
        fin = (f"{r['finish_ratio'] * 100:.0f}%"
               if r["finish_ratio"] is not None else "—")
        fans = str(r["friends"]) if r["friends"] is not None else "—"
        print(f"  {rate:>7} {fin:>6} {fans:>4} {r['reads']:>6}  "
              f"{r['like']:>3} {r['zaikan']:>3} {r['share']:>3} {r['comment']:>3}  "
              f"{r['title'][:34]}")


def cmd_stats(a: argparse.Namespace) -> int:
    """已发表文章的真实阅读数据：按账号/渠道/类目分析，可导入记忆系统。"""
    from pipeline import memory
    from publishers import mp_stats, mp_store
    from sources.redian_source import norm_title

    accts = {x.id: x for x in mp_store.list_enabled()}
    if a.account:
        if int(a.account) not in accts:
            print(f"  id={a.account} 不存在或已停用")
            return 1
        accts = {int(a.account): accts[int(a.account)]}
    if getattr(a, "trend", False):
        t = mp_stats.trend(days=a.days)
        print(f"== 每日新增阅读（近 {a.days} 天）==")
        for aid, days in sorted(t["daily"].items()):
            name = accts[aid].label if aid in accts else f"号{aid}"
            print(f"  {name}: " + " · ".join(f"{d} {n}" for d, n in days.items()))
        if t["gainers"]:
            print("\n== 累计增长最快 ==")
            for g in t["gainers"]:
                name = accts.get(g["account_id"])
                print(f"  +{g['gain']:>5}  {name.label if name else g['account_id']}"
                      f"  {g['title'][:44]}")
        if not t["daily"]:
            print("  还没有足够的每日快照（每天导入一次后才会出现趋势）")
        return 0
    if getattr(a, "report", False):
        # 只读库出报表：不登录、不请求接口，随时可跑
        _print_interaction_report(a, mp_stats)
        _print_decay(a, mp_stats)
        return 0
    if getattr(a, "interactions", False) or getattr(a, "probe", False):
        return _stats_interactions(a, accts, mp_stats)
    data: dict[int, list[dict]] = {}
    friends: dict[int, int] = {}
    for aid, acct in accts.items():
        rows = mp_stats.fetch_article_stats(acct, days=a.days)
        data[aid] = rows
        fcnt = mp_stats.fetch_friend_count(acct)
        if fcnt is not None:
            friends[aid] = fcnt
        total = sum(r["total"] for r in rows)
        ch = {mp_stats.CHANNELS.get(k, k): v
              for k, v in mp_stats.channel_summary(rows).items()}
        fans = f" · 粉丝 {fcnt}" if fcnt is not None else ""
        print(f"\n== {acct.label}（{aid}）· 近 {a.days} 天 {len(rows)} 篇 / 阅读 {total}{fans} ==")
        print("  渠道:", " · ".join(f"{k} {v}" for k, v in ch.items()) or "无数据")
        for r in rows[:a.top]:
            parts = " ".join(f"{mp_stats.CHANNELS.get(k, k)}:{v}"
                             for k, v in r["channels"].items())
            print(f"  {r['total']:>6}  {r['ref_date']}  {r['title'][:44]}")
            print(f"          {parts}")

    if data:
        mp_stats.save_snapshots(data, friends)   # 每天落一份快照，才有"每日新增"趋势

    if a.analyze:
        print("\n== 类目表现（按账号） ==")
        for aid, rows in data.items():
            if not rows:
                continue
            agg: dict[str, list[int]] = {}
            for r in rows:
                cat = memory.features(r["title"])["resource_type"]
                agg.setdefault(cat, []).append(int(r["total"]))
            print(f"  {accts[aid].label}:")
            for cat, vals in sorted(agg.items(), key=lambda kv: -sum(kv[1])):
                print(f"    {cat:6} {len(vals):>2} 篇 · 总阅读 {sum(vals):>6} · "
                      f"均值 {sum(vals) // max(len(vals), 1):>4} · 最高 {max(vals):>5}")

    if a.import_stats:
        from core import db
        matched = []
        history = []
        unmatched = 0
        for aid, rows in data.items():
            by_title = {}
            for t in db.list_tasks(5000, account_id=aid, status="drafted"):
                by_title[norm_title(t["new_title"] or "")] = t
            for r in rows:
                t = by_title.get(norm_title(r["title"]))
                if t:
                    matched.append({"task_id": t["id"], "account_id": aid,
                                    "title": r["title"], "read_num": r["total"],
                                    "res_key": t["res_key"] or "",
                                    "category": memory.features(r["title"])["category"]})
                else:
                    # 历史文章（本项目开始前发的）没有对应 task：用负 id 入库，
                    # 仍然能学"这个号的类目/标题表现"，只是没有资源身份。
                    unmatched += 1
                    mid = int(r.get("msg_id") or 0)
                    history.append({"task_id": -(mid * 10 + aid) if mid else
                                    -(abs(hash(r["title"])) % 10 ** 12 + aid),
                                    "account_id": aid, "title": r["title"],
                                    "read_num": r["total"], "res_key": "",
                                    "category": memory.features(r["title"])["category"]})
        n = memory.record_outcomes(matched + history)
        mp_stats.mark_imported(articles=sum(len(v) for v in data.values()),
                               matched=len(matched), history=len(history),
                               written=n)
        # 注意：这里没有把 rows 传给 maybe_interactions —— `--import` 是手动命令，
        # 用户跑完可能还想自己看一眼再决定采互动；cron 路径才做复用。
        print(f"\n  已导入记忆: {n} 条（匹配本项目草稿 {len(matched)} 条 / "
              f"历史文章 {len(history)} 条）")
    return 0


def cmd_memory(a: argparse.Namespace) -> int:
    """数据记忆：重建 / 查看 / 解释 / 导入本号阅读数据。"""
    from pipeline import memory

    if a.rebuild:
        res = memory.rebuild(days=a.days)
        if not res.get("ok"):
            print(f"  ✗ 重建失败: {res.get('error')}")
            return 1
        print(f"  ✓ 样本 {res['samples']} 篇 / 特征 {res['features']} 条 / "
              f"基线中位 {res['baseline']:.0f} / 示例 {res['examples']} 条")
        return 0
    if a.import_outcomes:
        n = memory.import_outcomes(a.import_outcomes)
        print(f"  ✓ 已导入 {n} 条本号阅读数据")
        return 0
    if a.explain:
        import sqlite3

        from sources.redian_source import connect_redian
        try:
            with connect_redian() as c:
                c.row_factory = sqlite3.Row
                r = c.execute("SELECT id,title,pan_urls,read_num FROM wechat_articles "
                              "WHERE id=?", (int(a.explain),)).fetchone()
        except Exception as e:  # noqa: BLE001
            print(f"  读取 redian 失败: {e}")
            return 1
        if not r:
            print(f"  redian 里没有 article_id={a.explain}")
            return 1
        pops = (r["pan_urls"] or "").split()
        sc, note, conf = memory.score(r["title"], pops)
        print(f"#{r['id']} {r['title']}")
        print(f"  原文阅读 {r['read_num']} · 记忆分 {sc} · 置信 {conf} · {note}")
        for x in memory.explain(r["title"], pops):
            print(f"    {x['dim']:14} {x['value']:8} n={x['n']:4} "
                  f"score={x['score']} 中位阅读={x['read_med']}")
        return 0

    s = memory.summary(a.top)
    import time as _t
    last = (_t.strftime("%m-%d %H:%M", _t.localtime(s["last_rebuild"]))
            if s["last_rebuild"] else "从未重建")
    print(f"== 数据记忆 ==\n  上次重建: {last} · 基线阅读中位 {s['baseline']:.0f} · "
          f"有效特征 {s['features']} 条 · 本号阅读记录 {s['outcomes']} 条")
    print("\n  高分模式（n>=5）:")
    for r in s["top"]:
        print(f"    {r['dim']:14} {r['value']:8} n={r['n']:4} "
              f"中位 {r['read_med']:>6.0f} → {r['score']:5.1f} 分 "
              f"(conf {r['conf']:.2f})")
    if s["examples"]:
        print("\n  高阅读示例（只学句式，不要照抄）:")
        for e in s["examples"]:
            print(f"    [{e['read_num']:>6}] {e['title'][:48]}")
    print("\n  重建: python main.py memory --rebuild")
    print("  解释: python main.py memory --explain <redian_id>")
    return 0


def _sync_haoxu_accounts() -> int:
    """出稿前把号续托管号的 cookie 同步成最新（号续每天 00:01 switch 会换 cookie）。

    只处理 renew_owner=haoxu 的启用号；本项目的 switch 不会碰它们。
    """
    from publishers import haoxu, mp_store

    if not haoxu.available():
        return 0
    items = haoxu.list_accounts(include_disabled=True)
    if not items:
        return 0
    synced = 0
    for acct in mp_store.list_enabled():
        if getattr(acct, "renew_owner", "self") != "haoxu":
            continue
        h = haoxu.find_for(acct, items)
        if not h or not h.cookie:
            continue
        _haoxu_apply(acct, h, renew=False, with_proxy=True)
        mp_store.save(acct)
        synced += 1
    return synced


def cmd_cron(a: argparse.Namespace) -> int:
    from pipeline import scheduler

    # 记忆每天重建一次（距上次 >20h），让决策用上最近的高阅读模式。
    try:
        from pipeline import memory
        memory.maybe_rebuild()
    except Exception as e:  # noqa: BLE001 - 记忆失败不能拖垮出稿
        print(f"  ! 记忆重建跳过: {e}")

    # 号续托管的号：号续每天 00:01 会 switch 并更换 cookie，
    # 出稿前必须先同步，否则 06:00 用的还是昨天的会话。
    try:
        n = _sync_haoxu_accounts()
        if n:
            print(f"  · 号续凭证已同步: {n} 个号")
    except Exception as e:  # noqa: BLE001 - 同步失败不能拖垮出稿
        print(f"  ! 号续凭证同步跳过: {e}")

    # 本号阅读数据每天导入一次（mp 后台内容分析），闭环更新 own_ 特征。
    imported_rows: dict[int, list[dict]] = {}
    try:
        from publishers import mp_stats
        if getattr(settings, "mp_stats_import", True):
            res = mp_stats.maybe_import(days=getattr(settings, "mp_stats_days", 30))
            if res:
                imported_rows = res.get("rows") or {}
                print(f"  · 阅读数据已导入: {res['articles']} 篇 "
                      f"(匹配 {res['matched']} / 历史 {res['history']})")
    except Exception as e:  # noqa: BLE001
        print(f"  ! 阅读数据导入跳过: {e}")

    # 互动数据（点赞/在看/分享/留言）：只有详情页 SSR 才有，逐篇请求 + 频控，
    # 所以放在阅读导入**之后**、只补最近几天、每号限篇数。
    # 传入 imported_rows 复用上一步刚拉到的文章列表，避免为同一批文章再打 7×N 次接口。
    try:
        from publishers import mp_stats
        if getattr(settings, "mp_stats_interactions", True):
            res = mp_stats.maybe_interactions(
                days=getattr(settings, "mp_interactions_days", 3),
                limit=getattr(settings, "mp_interactions_limit", 0),
                rows_by_acct=imported_rows)
            if res:
                print(f"  · 互动数据已补采: {res['saved']} 篇"
                      f"（{res['accounts']} 个号）")
    except Exception as e:  # noqa: BLE001
        print(f"  ! 互动数据补采跳过: {e}")

    return scheduler.start(
        interval_min=a.interval or settings.auto_interval_min,
        once=a.once, days=a.days,
        limit=a.limit or settings.auto_limit,
        variants=a.variants or settings.auto_variants,
        push=a.push,
        agent=getattr(a, "agent", True),
        account_id=getattr(a, "account", 0),
        all_accounts=getattr(a, "all_accounts", False),
    )


def _print_merge_status() -> int:
    """打印合并开关 + 今日批次（读操作，无需开总开关）。"""
    from config.settings import settings
    from core import db
    from server.merge_scheduler import _window_days

    enabled = bool(getattr(settings, "publish_auto_merge", False)
                   and getattr(settings, "wx_allow_freepublish", False))
    print("=== 每日合并多图文 ===")
    print(f"  自动合并 PUBLISH_AUTO_MERGE: "
          f"{'开' if getattr(settings, 'publish_auto_merge', False) else '关'}")
    print(f"  发表总开关 WX_ALLOW_FREEPUBLISH: "
          f"{'开' if getattr(settings, 'wx_allow_freepublish', False) else '关'}")
    print(f"  → 合并线程: {'会启动' if enabled else '不会启动'}"
          f" · 每天 {getattr(settings, 'publish_merge_at', '07:30')} 合并 → "
          f"{getattr(settings, 'publish_send_at', '08:00')} 发表")
    print(f"  每号最多 {getattr(settings, 'publish_merge_max', 8)} 篇 · "
          f"只取最近 {_window_days()} 天 · "
          f"首条{'带' if getattr(settings, 'publish_notify_first', True) else '不带'}群发通知")
    st = db.merge_stats()
    print(f"  今日({st['date']}): 批次 {st['accounts']} / 已排定时 {st['scheduled']}"
          f" / 已发出 {st['sent']} / 仅合并 {st['merged']} / 失败 {st['failed']}"
          f" / 篇数 {st['items']}")
    rows = db.list_merge_batches(limit=20)
    if not rows:
        print("  (还没有合并批次)")
        return 0
    print(f"\n  {'id':<5}{'日期':<12}{'号':<5}{'篇':<4}{'状态':<11}多图文 / 定时")
    for r in rows:
        print(f"  {r['id']:<5}{r['merge_date']:<12}{r['account_id']:<5}"
              f"{r['item_count']:<4}{r['status']:<11}"
              f"{r['merged_appmsgid'] or '—'}"
              + (f" / {r['schedule_id']}" if r["schedule_id"] else ""))
        if r["error"]:
            print(f"        └ {str(r['error'])[:110]}")
    return 0


def _run_merge(account: int = 0, dry_run: bool = False) -> int:
    """立即跑一轮合并。dry_run 只打印将合并哪些篇，不建草稿不删原稿。"""
    from config.settings import settings

    if not getattr(settings, "wx_allow_freepublish", False):
        print("  ✗ 自动发表未开启（WX_ALLOW_FREEPUBLISH=0），不会合并。")
        return 1
    from publishers import mp_merge
    from server.merge_scheduler import _window_days

    results = mp_merge.merge_all(
        limit=int(getattr(settings, "publish_merge_max", 8) or 8),
        due_at=mp_merge.send_due_of_today(),
        notify=bool(getattr(settings, "publish_notify_first", True)),
        window_days=_window_days(),
        account_id=int(account or 0), dry_run=dry_run,
    )
    if not results:
        print("  (没有启用的公众号)")
        return 0
    bad = 0
    for r in results:
        flag = "✓" if r.ok else ("·" if r.status == "skipped" else "✗")
        print(f"  {flag} 号 {r.account_id}{('（' + r.account_name + '）') if r.account_name else ''}"
              f" {r.status}: {r.message}")
        for e in r.errors:
            print(f"      ! {e[:140]}")
        if not r.ok and r.status != "skipped":
            bad += 1
    if dry_run:
        print("  (dry-run：没有建草稿、没有删原稿、没有排定时)")
    return 0 if bad == 0 else 1


def _backfill_merge_status() -> int:
    """把历史上停在 scheduled 的合并批次按排程终态补正（只读之外只写批次状态）。"""
    from core import db

    n = db.backfill_merge_batch_status()
    print(f"  ✓ 已按排程终态补正 {n} 条合并批次" if n else "  · 没有需要补正的批次")
    return 0


def cmd_publish(a: argparse.Namespace) -> int:
    """定时发表: 建/列/取消/立即执行 —— 会真的把草稿发出去（需显式开开关）。

    ★ 默认 WX_ALLOW_FREEPUBLISH=0 时所有写操作直接拒绝，读操作（--list/--status）
      照常可用，方便先看清楚有哪些任务。
    """
    from datetime import datetime

    from config.settings import settings
    from core import db

    # ★ import 调度器要放在开关判断之后：模块级 import 会顺带把 playwright
    #   相关依赖链拉进来；读 --list 的用户可能只是想知道有没有任务。
    from server import publish_scheduler

    sch = publish_scheduler.scheduler

    if a.merge_status:
        return _print_merge_status()

    if getattr(a, "merge_backfill", False):
        return _backfill_merge_status()

    if a.merge:
        return _run_merge(account=int(a.account or 0), dry_run=bool(a.dry_run))

    if a.list or a.status:
        st = sch.status()
        print("=== 定时发表 ===")
        print(f"  总开关 WX_ALLOW_FREEPUBLISH: {'开' if st['allow_freepublish'] else '关'}")
        print(f"  群发开关 PUBLISH_ALLOW_MASS: {'开' if st['allow_mass'] else '关'}")
        print(f"  调度线程: {'运行中' if st['thread_alive'] else '未运行'}"
              f" · 每 {st['scan_sec']} 秒扫描 · 未点击失败最多重试 {st['max_attempts']} 次")
        s = st.get("stats") or {}
        print(f"  任务: 待执行 {s.get('pending', 0)} / 已发 {s.get('sent', 0)}"
              f" / 失败 {s.get('failed', 0)} / 未知 {s.get('unknown', 0)}"
              f" / 已取消 {s.get('canceled', 0)}")
        print(f"  ★ 累计已群发 {s.get('mass_sent', 0)} 篇（不是本月剩余额度）")
        if not a.list:
            return 0
        rows = db.list_schedules(limit=a.limit)
        if not rows:
            print("  (没有任务)")
            return 0
        print(f"\n  {'id':<5}{'状态':<10}{'模式':<9}{'账号':<6}{'到点':<18}标题")
        for r in rows:
            when = datetime.fromtimestamp(float(r["due_at"] or 0)).strftime("%m-%d %H:%M")
            print(f"  {r['id']:<5}{r['status']:<10}{r['mode']:<9}{r['account_id']:<6}"
                  f"{when:<18}{(r['title'] or r['appmsgid'])[:38]}")
            if r["last_error"]:
                print(f"        └ {str(r['last_error'])[:100]}")
        return 0

    if a.run:
        if not sch.enabled():
            print("  ✗ 自动发表未开启（WX_ALLOW_FREEPUBLISH=0），不会执行任何任务。")
            print("   真要开启：.env 里设 WX_ALLOW_FREEPUBLISH=1 后重试。")
            return 1
        res = sch.run_once(limit=a.limit or 5)
        for r in res.get("results") or []:
            flag = "✓" if r.get("ok") else "✗"
            print(f"  {flag} #{r.get('id')} {r.get('verdict')} "
                  f"{r.get('step', '')} {r.get('error', '')[:80]}")
        if not res.get("results"):
            print("  (没有到点的任务)")
        return 0 if res.get("ok") else 1

    if getattr(a, "resend", 0):
        if not getattr(settings, "wx_allow_freepublish", False):
            print("  ✗ 自动发表未开启（WX_ALLOW_FREEPUBLISH=0），不能补发。")
            return 1
        if not getattr(settings, "publish_allow_mass", False):
            print("  ✗ 群发未开启（PUBLISH_ALLOW_MASS=0），不能补发。")
            return 1
        prev = db.get_schedule(int(a.resend))
        if prev is None:
            print(f"  ✗ 任务 {a.resend} 不存在")
            return 1
        try:
            sid = db.create_resend_schedule(
                account_id=int(prev["account_id"]), appmsgid=str(prev["appmsgid"]),
                due_at=time.time() + 60, previous_schedule_id=int(a.resend))
        except Exception as e:  # noqa: BLE001 - 不暴露库内或请求细节
            print(f"  ✗ 补发登记失败: {type(e).__name__}")
            return 1
        if not sid:
            print(f"  ✗ 任务 {a.resend} 不满足补发条件：必须是同号已点过提交的 "
                  "unknown 群发、今天没有真正发出的群发、且草稿仍唯一绑定在 "
                  "scheduled 合并批次上。")
            return 1
        print(f"  ✓ 已补建任务 #{sid}（补 {a.resend}），立即执行请: "
              f"python main.py publish --now {sid}")
        return 0

    if a.now:
        try:
            res = publish_scheduler.run_now(int(a.now))
        except publish_scheduler.ScheduleUnavailable as exc:
            print(f"  ✗ 任务 #{a.now}：{exc}")
            return 1
        print(f"  {'✓' if res.get('ok') else '✗'} {res.get('verdict')} "
              f"{res.get('step', '')} {res.get('error', '')}")
        return 0 if res.get("ok") else 1

    if a.cancel:
        if not db.cancel_schedule(int(a.cancel)):
            print(f"  ✗ 任务 {a.cancel} 不存在或已在执行/已终结")
            return 1
        print(f"  ✓ 已取消任务 {a.cancel}")
        return 0

    if a.add:
        if not getattr(settings, "wx_allow_freepublish", False):
            print("  ✗ 自动发表未开启（WX_ALLOW_FREEPUBLISH=0），不能建任务。")
            return 1
        if a.mode == "mass" and not getattr(settings, "publish_allow_mass", False):
            print("  ✗ 群发未开启（PUBLISH_ALLOW_MASS=0）。群发会推全部粉丝并"
                  "消耗每月 4 次额度。")
            return 1
        if a.mode == "mass" and not a.confirm_mass:
            print("  ✗ 群发必须显式加 --confirm-mass 确认。")
            return 1
        appmsgid = str(a.appmsgid or "").strip()
        if not appmsgid:
            print("  ✗ --appmsgid 不能为空")
            return 1
        due_at = time.time() + 60
        if a.at:
            try:
                due_at = datetime.strptime(a.at.strip(), "%Y-%m-%d %H:%M").timestamp()
            except ValueError:
                print(f"  ✗ 时间格式不对: {a.at!r}（要 YYYY-MM-DD HH:MM）")
                return 1
        # 草稿核对：避免建一条永远发不出去的任务
        from publishers import mp_draft, mp_store

        acct = mp_store.get(int(a.account or 0)) if a.account else mp_store.default()
        if acct is None:
            print("  ✗ 没有可用的 mp 账号，先 mplogin 扫码")
            return 1
        item = mp_draft.get_draft_item(acct, appmsgid)
        if not item:
            print(f"  ✗ 草稿 {appmsgid} 不在号 {acct.label} 的草稿箱里")
            return 1
        title, task_id, article_id, html_path = str(item.get("title") or ""), 0, 0, ""
        if a.task:
            t = db.task_by_id(int(a.task))
            if t is None:
                print(f"  ✗ 成稿记录 {a.task} 不存在")
                return 1
            task_id, article_id = int(t["id"]), int(t["article_id"] or 0)
            html_path = str(t["html_path"] or "")
            title = title or str(t["new_title"] or t["src_title"] or "")
        sid = db.create_schedule(
            account_id=int(acct.id or 0), appmsgid=appmsgid, due_at=due_at,
            task_id=task_id, article_id=article_id, html_path=html_path,
            title=title, mode=a.mode, confirm_mass=a.confirm_mass,
            notify=bool(a.notify) and a.mode == "publish",
            created_by="cli",
        )
        if not sid:
            print("  ✗ 这个草稿已经有一条在途的定时任务了")
            return 1
        when = datetime.fromtimestamp(due_at).strftime("%Y-%m-%d %H:%M")
        print(f"  ✓ 已建任务 #{sid}: {when} {a.mode} 到号 {acct.label}")
        print(f"    《{title[:40]}》 appmsgid={appmsgid}")
        print("    调度器在网页服务里运行；也可 `python main.py publish --run` 手动跑一轮。")
        return 0

    print("用法: main.py publish [--list|--status|--run|--add ...|--now ID|--cancel ID"
          "|--resend ID|--merge [--dry-run]|--merge-status]")
    return 1


def cmd_decide(a: argparse.Namespace) -> int:
    """智能决策: 该发什么 / 发几版 / 用什么风格。默认只看不动手。"""
    from pipeline import decider

    # ★ 0=CLI"没指定" → 默认号的真实 id: 报告与执行同一口径,
    #   不停留影子号 0(配额/进度/own_titles 全按真号算)。
    acct = a.account or 0
    if not acct:
        from publishers import dispatch as _dsp

        acct = _dsp._target_id(0)
    if a.apply:
        res = decider.apply(limit=a.limit, days=a.days, push=a.push,
                            variants=a.variants, pool=a.pool, force=a.force,
                            account_id=acct)
        return 0 if res.get("articles", 0) or not res.get("published") else 1

    ds = decider.evaluate(days=a.days, pool=a.pool,
                          quota=(9999 if a.force else None), account_id=acct)
    if not ds:
        print("候选池为空。redian 里可能还没有「已换取我方盘链」的文章(跑 `list --all` 看看)")
        return 0

    sh = [d for d in ds if d.action == "publish"]
    ho = [d for d in ds if d.action == "hold"]

    if a.verbose:
        for d in ds[:a.limit or 10]:
            print(decider.detail(d))
            print()
    # ★ 传归一后的 acct, 不能传 a.account —— 后者是 CLI 原始值(0 表示"没指定"),
    #   会让汇总行显示"账号 0 · 今日已推进 0/6", 而实际已推进 7/6。评估用的是 acct,
    #   显示却用 0, 等于报告和执行两套口径。
    print(decider.explain(ds, limit=a.limit, account_id=acct))
    if sh and not a.apply:
        print("\n建议今天发:")
        for d in sh:
            print(f"  #{d.cd.article_id} {d.score:.1f} 分 · {d.variants} 版 · {d.style} · {d.cat}")
            print(f"    {d.cd.title}")
            for p in d.pros()[:3]:
                print(f"      ▲ {p}")
            for c in d.cons()[:2]:
                print(f"      ▼ {c}")
        print("\n落地出稿: python main.py decide --apply")
        print("出稿并投草稿箱: python main.py decide --apply --push")
    if a.show_hold and ho:
        print("\n先存着的(信号还没起来 / 配额满):")
        for d in ho[:10]:
            print(f"  #{d.cd.article_id} {d.score:.1f} {d.cd.title[:40]}  ← {d.chain()[:40]}")
    return 0


def cmd_ref(a: argparse.Namespace) -> int:
    """预览一条选题会拿到哪些跨平台参考（不洗稿、不联网）。"""
    from pipeline import reference
    from sources.redian_source import Candidate

    cd = Candidate(article_id=0, title=a.title, url="", author="", content="",
                   publish_at="", pan_urls=[], my_pan_urls=[])
    p = reference.profile(cd, days=a.days, limit=a.limit)
    print(f"参考概况: {p.summary()}")
    if p.stale:
        print("数据较旧: " + ("、".join(f"{k} 停在 {p.latest.get(k) or '未知'}"
                                       for k in sorted(p.stale))))
    note = reference.render(p)
    print(note if note else "\n（没有同类数据，洗稿时不会注入跨平台参考）")
    return 0


def cmd_cover(a: argparse.Namespace) -> int:
    """研究一篇成稿可以从哪些同行文章借封面（默认只看候选，--fetch 真去抓）。"""
    from pipeline import cover_pick
    from sources.redian_source import Candidate, _split, _split_links, connect_redian, resource_key

    try:
        with connect_redian() as c:
            r = c.execute(
                "SELECT id, COALESCE(title,''), COALESCE(url,''), COALESCE(author,''), "
                "COALESCE(content,''), COALESCE(publish_at,''), COALESCE(pan_urls,''), "
                "COALESCE(my_pan_urls,'') FROM wechat_articles WHERE id=?",
                (a.id,)).fetchone()
    except Exception as e:  # noqa: BLE001
        print(f"读 redian 失败: {e}")
        return 1
    if not r:
        print(f"redian 里没有 article_id={a.id}")
        return 1
    pan = _split(r[6])
    cd = Candidate(article_id=int(r[0]), title=r[1], url=r[2], author=r[3],
                   content=r[4], publish_at=r[5], pan_urls=pan,
                   my_pan_urls=_split_links(r[7]),
                   res_key=resource_key(pan[0]) if pan else "")
    cands = cover_pick.candidates(cd, days=a.days, limit=a.limit)
    print(f"#{cd.article_id} {cd.title[:50]}")
    print(f"可借封面候选 {len(cands)} 篇（同资源优先、阅读数其次）:")
    for c in cands[:a.limit]:
        tags = "同资源" if c.same_resource else f"相似 {c.sim:.2f}"
        print(f"  #{c.source_article_id:>6} 阅读 {c.read_num:>6} {tags:<10} {c.source_title[:38]}")
        print(f"         {c.source_url[:110]}")
    if a.fetch:
        got = cover_pick.best_cover(cd, days=a.days, limit=a.limit,
                                    min_read=a.min_read)
        print("\n选中封面: " + (got.url or "(没有可用封面)"))
        if got.note:
            print("来源: " + got.note)
    else:
        print("\n(加 --fetch 实际抓取并选一张；不抓取不会产生任何网络请求)")
    return 0


def cmd_burst(a: argparse.Namespace) -> int:
    """扫描爆款候选；加 --generate 立即出稿并提醒（仍然只建草稿）。"""
    from pipeline import burst

    if getattr(a, "test_alert", False):
        return 0 if burst.send_test() else 1

    # 热点桥: 热榜爆发 → 同题材文章(已带链可加急 / 未转存列清单)。默认只打印。
    if getattr(a, "hotspot", False):
        from sources import hotspot as _hs

        rep = _hs.scan(days=a.days)
        print(f"  {_hs.report_text(rep) or '当前没有活跃热点'}")
        if rep.ready:
            print(f"\n可加急(已带我方链, {len(rep.ready)} 篇):")
            for m in rep.ready:
                print(f"  #{m.article_id:>6} {m.reason} {m.title[:40]}")
                print(f"          python main.py burst --generate --id {m.article_id}")
        if rep.pending:
            print(f"\n待转存(别人已发带盘链, {len(rep.pending)} 篇):")
            for line in _hs.pending_lines(rep):
                print("  " + line)
            print("  → 转存由 redian 侧完成, 本工具不自行转存; 转好后自动进候选池。")
        if getattr(a, "notify", False):
            msgs = burst.alert_hotspot_ready(rep) + burst.alert_hotspot_pending(rep)
            print(f"\n已发送 {len(msgs)} 条提醒")
        return 0

    if getattr(a, "force", False) and not getattr(a, "id", 0):
        print("  --force 需要配合 --id 指定具体爆款，避免一次放行全部候选")
        return 1

    # 手动指定某条爆款（配合 --generate 立即出稿；--force 忽略今日名额）
    if getattr(a, "id", 0):
        sigs = burst.scan(days=a.days, account_id=a.account,
                          limit=max(a.limit, 200))
        sig = next((s for s in sigs if s.article_id == a.id), None)
        if sig is None:
            # 决策池只保留最近 300 条，稍早的爆款会轮出池子；手动指定 id 时
            # 直接回数据源按 id 找，避免“刚看到提醒、几分钟后就放行不了”。
            try:
                from sources.redian_source import list_candidates

                for cd in list_candidates(days=max(a.days, 7), limit=500):
                    if cd.article_id != a.id:
                        continue
                    sig = burst.detect(cd)
                    if sig is not None:
                        sig.score = float(cd.score or 0)
                    break
            except Exception as e:  # noqa: BLE001 - 兜底失败仍按未找到处理
                print(f"  ! 按 id 直接查找失败: {e}")
        if sig is None:
            print(f"  ✗ 没有找到 #{a.id} 的爆款候选"
                  f"（阅读未达 {settings.burst_read}、发布超过 "
                  f"{settings.burst_max_age_days} 天，或原文没有我方盘链）")
            return 1
        if not a.generate:
            print(f"  #{sig.article_id} {sig.level} 分数 {sig.score:.1f} "
                  f"{sig.reason} {sig.title[:42]}")
            print(f"  加急出稿: python main.py burst --generate --id {sig.article_id}")
            return 0
        msg = burst.generate(sig, account_id=a.account, force=a.force)
        print(f"  #{sig.article_id} {sig.title[:40]} → {msg}")
        if msg.startswith("草稿已出"):
            burst.alert(sig, kind="draft", message=msg)
        else:
            burst.alert(sig, kind="found", message=msg)
        return 0

    if a.generate:
        if getattr(a, "all_accounts", False):
            from pipeline.scheduler import rotation_targets

            targets = burst.order_targets(rotation_targets(True))
            msgs: list[str] = []
            for aid in targets:
                msgs += burst.tick(account_id=aid, days=a.days, limit=a.limit)
            if not msgs:
                print("没有发现新的爆款候选（所有号）")
        else:
            msgs = burst.tick(account_id=a.account, days=a.days, limit=a.limit)
            if not msgs:
                print("没有发现新的爆款候选")
        for m in msgs:
            print("  " + m)
        return 0

    sigs = burst.scan(days=a.days, account_id=a.account, limit=a.limit)
    if not sigs:
        print(f"没有达到爆款阈值(阅读 >= {settings.burst_read})的候选")
        return 0
    print(f"发现 {len(sigs)} 条爆款候选(阈值 {settings.burst_read}):")
    for s in sigs:
        print(f"  #{s.article_id:>6} {s.level:<6} 分数 {s.score:5.1f} "
              f"{s.reason:<24} {s.title[:42]}")
    print("\n加急出稿: python main.py burst --generate")
    print("只提醒不自动出稿: BURST_AUTO_GEN=0")
    return 0


def cmd_cache(a: argparse.Namespace) -> int:
    from sources import cache

    if a.clear:
        n = cache.clear()
        print(f"已清空抓取缓存 {n} 条")
    else:
        print(f"当前缓存 {cache.size()} 篇(保留 7 天)")
    return 0


def cmd_nurture(a: argparse.Namespace) -> int:
    """养号稿: 纯原创、正能量、不带任何链接。默认每 NURTURE_INTERVAL_DAYS 天一篇。"""
    from pipeline import nurture

    # ★ 0=CLI"没指定" → 默认号的真实 id(与 dispatch/decider/runner/nurture.generate
    #   同口径): 状态显示也看真号的养号节奏, 不停留影子号 0。
    acct = a.account or 0
    if not acct:
        from publishers import dispatch as _dsp

        acct = _dsp._target_id(0)
    st = nurture.status(acct)
    if a.status:
        print("== 养号稿 ==")
        print(f"  开关: {'开' if st['enabled'] else '关'}"
              f"  ·  节奏: 每 {st['interval_days']} 天一篇"
              f"  ·  方向池: {st['directions']} 个"
              f"  ·  视角: 账号 {acct}")
        print(f"  上次出稿: {st['last_text'] or '（从无）'}")
        if st["due"]:
            eta = "（就在今天）"
        else:
            eta = f"（还有 {st['days_left']} 天）"
        print(f"  下次可出: {st['next_text']}{eta}")
        quota = max(0, int(settings.nurture_push_per_day))
        try:
            used = db.nurture_pushed_today(acct)
        except Exception:  # noqa: BLE001
            used = 0
        backlog = 0 if quota <= 0 else len(db.nurture_backlog(acct, limit=500))
        print(f"  投放额度: 今天已投 {used}/{quota} 篇 · 积压待投 {backlog} 篇"
              f"（每号每天慢慢投，一次投太多会被风控）")
        print(f"  累计: {st['count']} 篇")
        rows = db.nurture_tasks(10, account_id=acct)
        if rows:
            print(f"\n{'ID':>6} {'状态':>10} {'字数':>6}  标题")
            print("-" * 78)
            for r in rows:
                print(f"{r['article_id']:>6} {r['status']:>10} {r['word_count']:>6}  "
                      f"{(r['new_title'] or '')[:44]}")
        return 0

    if a.push_backlog:
        force_q = bool(getattr(a, "force", False))
        limit = max(1, int(a.limit)) if getattr(a, "limit", 0) else None
        out = nurture.push_backlog(acct, limit=limit, force_quota=force_q)
        if not out:
            print("没有可投的积压养号稿（额度用完或库里没有 status=rewritten 的）")
            return 0
        for t in out:
            print(f"✓ 养号稿已投: {t.new_title}  ({t.status}, 草稿 {t.draft_media_id or '-'})")
        return 0

    # 养号稿每日单发：正常由 server 调度器到点跑；CLI 只给排障用。
    if getattr(a, "publish", False) or getattr(a, "publish_status", False):
        from server import nurture_publish_scheduler as np_sched

        st = np_sched.scheduler.status()
        print("== 养号稿每日单发 ==")
        print(f"  开关: {'开' if st['enabled'] else '关'}"
              f"  ·  时间点: 每天 {st['publish_at']} 之后"
              f"  ·  标签: {st['auto_tag'] or '（全部启用号）'}")
        print(f"  线程: {'运行中' if st['thread_alive'] else '未运行'}"
              f"  ·  上次: {'—' if not st['last_run'] else time.strftime('%H:%M:%S', time.localtime(st['last_run']))}")
        if st["last_error"]:
            print(f"  上次错误: {st['last_error']}")
        for r in st["last_results"]:
            print(f"  · 号{r['account_id']} 草稿 {r['appmsgid']}: "
                  f"{r.get('verdict')}/{r.get('step')} {r.get('error') or ''}")
        if getattr(a, "publish_status", False) and not getattr(a, "publish", False):
            return 0
        if not st["enabled"]:
            print("  ✗ 未开启（需 NURTURE_PUBLISH_ENABLED=1 且 WX_ALLOW_FREEPUBLISH=1）")
            return 1
        res = np_sched.scheduler.run_once(force=bool(getattr(a, "force", False)))
        if res.get("skipped") == "not_yet":
            print(f"  还没到今天的 {st['publish_at']}；确实要现在发就加 --force")
            return 0
        for it in res.get("results") or []:
            print(f"  · 号{it['account_id']} {it['title'][:32]}: "
                  f"{it.get('verdict')}/{it.get('step')} "
                  f"{it.get('error') or it.get('message') or ''}")
        if not res.get("results"):
            print("  (今天各号都已排过或没有已投未发的养号稿)")
        return 0

    out = nurture.generate(account_id=acct, direction=a.direction or "",
                           variants=a.variants, push=a.push, force=a.force)
    if not out:
        print("没有出稿。若是没到周期, 加 --force; 若是连续踩禁项/撞车, 用 --direction 手动指定立意")
        return 1
    for r in out:
        print(f"✓ [{r.direction}] {r.task.new_title}  ({r.task.word_count} 字, "
              f"{r.task.status}) → {r.task.html_path}")
    return 0


def cmd_account(a: argparse.Namespace) -> int:
    """多账号管理: 查看 / 新增 / 批量导入 / 设默认 / 删除。"""
    from core import accounts

    if getattr(a, "import_file", ""):
        from pathlib import Path as P

        p = P(a.import_file)
        if not p.exists():
            print(f"文件不存在: {p}")
            return 1
        ok = skipped = 0
        for i, line in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # 支持逗号/制表符/分号分隔
            for sep in (",", "\t", ";"):
                if sep in line:
                    parts = [x.strip() for x in line.split(sep)]
                    break
            else:
                parts = line.split()
            if len(parts) < 3:
                print(f"  第 {i} 行格式不对(需要 名字,appid,secret): {line[:50]}")
                skipped += 1
                continue
            name, appid, secret = parts[0], parts[1], parts[2]
            author = parts[3] if len(parts) > 3 else ""
            if any(x.appid == appid for x in accounts.list_accounts()):
                print(f"  第 {i} 行跳过: appid 已存在({appid[-4:]})")
                skipped += 1
                continue
            aid = accounts.add(name, appid, secret, author, "批量导入")
            print(f"  第 {i} 行 ✓ id={aid}「{name}」")
            ok += 1
        print(f"\n导入完成: 新增 {ok} 个, 跳过 {skipped} 个")
        if ok:
            print("下一步: python main.py onboard  # 逐号体检, 确认每个号都能取到 token")
        return 0

    if a.add:
        if not a.add.strip():
            print("名字不能为空")
            return 1
        aid = accounts.add(a.add, a.appid or "", a.secret or "", a.author or "", a.note or "")
        if len([x for x in accounts.list_accounts() if x.id != accounts.ENV_ID]) == 1:
            accounts.set_default(aid)
            print("（这是第一个落库账号，已自动设为默认）")
        print(f"✓ 已添加账号 id={aid}「{a.add}」")
        return 0

    if a.default is not None:
        if accounts.get(a.default) is None:
            print(f"账号 id={a.default} 不存在")
            return 1
        accounts.set_default(a.default)
        print(f"✓ 默认账号已改为 id={a.default}")
        return 0

    if a.rm is not None:
        if not accounts.delete(a.rm):
            print(f"删不掉：id={a.rm} 不存在，或是 .env 默认账号(请直接改 .env)")
            return 1
        print(f"✓ 已删除账号 id={a.rm}（历史成稿记录保留）")
        return 0

    accts = accounts.list_accounts()
    if not accts:
        print("还没有任何可用账号。")
        print("  方式一: 在 .env 里填 WX_APPID / WX_APPSECRET")
        print("  方式二: python main.py account --add 资源号 --appid wx... --secret ...")
        return 0
    d = accounts.default_account()
    print(f"{'ID':>4} {'默认':>4} {'凭证':>6} {'出稿/已投/养号':>16}  名字")
    print("-" * 84)
    for x in accts:
        st = db.account_stats(x.id)
        trio = f"{st['rewritten']}/{st['drafted']}/{st['nurture']}"
        star = "★" if d and x.id == d.id else ""
        cred = "已配" if x.configured else "未配"
        tag = "（.env）" if x.source == "env" else ""
        print(f"{x.id:>4} {star:>4} {cred:>6} {trio:>16}  {x.name}{tag}")
    return 0


def cmd_check(a: argparse.Namespace) -> int:
    from pathlib import Path as P

    print("== 数据源 ==")
    p = P(settings.redian_db)
    print(f"  redian DB: {p} {'✓ 存在' if p.exists() else '✗ 不存在'}")
    if p.exists():
        try:
            cds = redian_source.list_candidates(days=30, limit=1, only_swapped=True)
            print(f"  可洗候选(30天内已换链): {'有' if cds else '无'}")
        except Exception as e:  # noqa: BLE001
            print(f"  查询失败: {e}")

    print("== LLM ==")
    print(f"  provider: {settings.llm_provider}  model: {settings.llm_model}")
    print(f"  api_key: {'✓ 已配置' if settings.llm_api_key else '✗ 未配置'}")

    print("== 智能决策 ==")
    # ★ 0=CLI"没指定" → 默认号的真实 id: 体检看到的配额/进度是真号的账,
    #   不停留影子号 0(与 decider/runner/dispatch 同口径)。
    acct = 0 if settings.per_account_progress else None
    if acct == 0:
        from publishers import dispatch as _dsp

        acct = _dsp._target_id(0)
    scope = "本号" if acct is not None else "全部账号"
    print(f"  每日配额: {db.advanced_today(acct)}/{settings.quota_for(acct)} 已推进"
          f"(其中投草稿 {db.drafted_today(acct)}) · 统计口径: {scope}")
    print(f"  多账号: 进度按号={'是' if settings.per_account_progress else '否(全局唯一)'}"
          f"  ·  同资源冷却={'跨账号' if settings.cross_account_cooldown else '仅本号'}"
          f"  ·  去重={'跨账号' if settings.cross_account_dedup else '仅本号'}")
    print(f"  阈值: ≥{settings.decide_pass} 建议发 / ≥{settings.decide_hold} 先存着"
          f"  ·  同资源冷却 {settings.cooldown_days} 天")
    # 池子大小必须显式打出来: 它藏在代码默认值里时, "每天只看得到最近 6 小时入库的稿子"
    # 这件事完全不可见 —— 2026-10-23 就是靠翻源码才发现的(默认 60 ⇒ SQL 180 条)。
    print(f"  候选池: 取 {settings.decide_pool} 条(回溯 SQL 窗口 {settings.decide_pool * 3} 条)"
          f"  ·  调小会漏掉早入库的稿子")
    try:
        from sources import demand

        for s in demand.sources_report(settings.demand_days):
            flag = "✗ 无近期数据(已剔除)" if s["stale"] else "✓ 在更新"
            print(f"  需求源 {s['label']:<10} {s['rows']:>6} 条 / {settings.demand_days} 天"
                  f"  权重 {s['weight']}  {flag}")
    except Exception as e:  # noqa: BLE001
        print(f"  需求源自检失败: {e}")

    print("== 内容红线(影视/短剧/文档搬运不发) ==")
    try:
        from pipeline import filters as _flt
        from sources import redian_source as _rs

        on = settings.block_content
        print(f"  开关: {'✓ 开启' if on else '✗ 关闭(BLOCK_CONTENT=0)'}")
        if settings.block_extra:
            print(f"  额外禁用词: {settings.block_extra}")
        if settings.block_allow:
            print(f"  放行白名单: {settings.block_allow}")
        if on:
            sample = _rs.list_candidates(days=7, limit=400, only_swapped=True)
            hits = _flt.summarize([c.title for c in sample])
            n = sum(hits.values())
            print(f"  近 7 天候选 {len(sample)} 条 → 会被拦 {n} 条"
                  f"({n / max(len(sample), 1):.0%})")
            for k, v in sorted(hits.items(), key=lambda x: -x[1]):
                print(f"    {k}: {v} 条")
            if not n:
                print("    ⚠ 一条都没拦到 —— 词表可能失效了, 检查 pipeline/filters.py")
    except Exception as e:  # noqa: BLE001
        print(f"  检查失败: {e}")

    print("== 公众号草稿箱 ==")
    try:
        from core import accounts as _accts

        lst = _accts.list_accounts()
        d = _accts.default_account()
        print(f"  官方凭证号: {len(lst)}  默认: {d.name if d else '（无）'}")
        for x in lst:
            print(f"    id={x.id:<3} {x.name:<14} "
                  f"{'✓ 凭证齐全' if x.configured else '✗ 未配凭证'}"
                  f"{'  ← .env' if x.source == 'env' else ''}")
    except Exception as e:  # noqa: BLE001
        print(f"  账号读取失败: {e}")
    # ★ mp 后台登录态号必须单独列 —— 这两张表是两回事(accounts / mp_accounts),
    #   只报前者会让"两个号都能投"看起来像"一个号都没有"。
    try:
        from publishers import mp_draft as _mpd
        from publishers import mp_store as _mps

        mps = _mps.list_all()
        print(f"  mp后台登录态号: {len(mps)}")
        for m in mps:
            tag = "✓ 可用" if m.configured else "✗ 登录不完整(需重新扫码)"
            line = f"    id={m.id:<3} {_vw(m.name, 10)} bizuin={m.bizuin or '?':<12} {tag}"
            if m.configured:
                st = _mpd.draft_stats(m)
                if st.get("ok"):
                    line += (f"  草稿 {st['draft']} 篇 · 已群发 {st['sent']} 篇"
                             f" · 图片素材 {st['img']} 张")
                else:
                    line += f"  读数失败({st.get('error', '')})"
            print(line)
    except Exception as e:  # noqa: BLE001
        print(f"  mp 账号读取失败: {e}")
    # ★ 两套账号表(accounts 官方 / mp_accounts 后台)id 空间独立, 撞车时
    #   push_draft(account_id=N) 按"官方优先"投到官方号 N —— 用户以为投的是
    #   mp 号 N, 草稿却进了官方号的箱子。5 号矩阵下这是最隐蔽的串号形态。
    try:
        from core import accounts as _accts2
        from publishers import mp_store as _mps2

        off_ids = {x.id for x in _accts2.list_accounts() if x.id != _accts2.ENV_ID}
        mp_ids = {m.id for m in _mps2.list_all()}
        clash = sorted(off_ids & mp_ids)
        if clash:
            print(f"  ⚠ id 重叠: {clash} 同时存在于两套账号表 —— 显式指定这些 id 时"
                  f"会优先走官方 API, 可能投错号。建议把官方号改成 100+ 的 id 段")
    except Exception:  # noqa: BLE001
        pass
    print(f"  appid: {'✓ 已配置' if settings.wx_appid else '✗ 未配置'}")
    print(f"  appsecret: {'✓ 已配置' if settings.wx_appsecret else '✗ 未配置'}")
    print("  出口 IP: python main.py ip 查看 —— 每个号的白名单填**同一个** IP 即可"
          "(多账号不需要多 IP)")
    print(f"  群发开关: {'开启(危险)' if settings.wx_allow_freepublish else '关闭 ✓ 只投草稿'}")
    try:
        from publishers import wechat_draft

        print(f"  封面素材缓存: {wechat_draft.material_cache_size()} 张(同图复用, 不重复占永久素材名额)")
        print(f"  草稿箱上限(官方 API 口径): {wechat_draft.DRAFT_LIMIT} 条"
              "(满了 draft/add 会被拒, 投递前自动预检)")
        print("    ★ 走 mp 后台的号不受这个数字约束(实测号B 后台 132 篇仍在正常新建),"
              "真实条数看上面那行")
        print("  每篇草稿的接口调用: 封面 1 次(命中缓存则 0) + 草稿 1 次 + 回读 1 次"
              " · token 缓存 7200s")
    except Exception:  # noqa: BLE001
        pass
    if settings.wx_appid and settings.wx_appsecret:
        try:
            from publishers import wechat_draft

            tk = wechat_draft.get_token()
            print(f"  access_token: ✓ 获取成功 ({tk[:12]}...)")
            try:
                n = wechat_draft.draft_box_size(tk, force=True)
                print(f"  草稿箱占用: {n}/{wechat_draft.DRAFT_LIMIT} 条(读到条数 = draft 权限已开通)")
            except Exception as e:  # noqa: BLE001
                print(f"  草稿箱占用: ? {e}")
        except Exception as e:  # noqa: BLE001
            print(f"  access_token: ✗ {e}")

    # 对外请求计量: 回答"采集到底发了多少请求、消耗了什么"
    try:
        from core import metrics

        snap = metrics.snapshot(days=1)
        print("\n== 对外请求(今日) ==")
        for it in snap["items"]:
            extra = f" · 缓存挡住 {it['cache']} 次" if it["cache"] else ""
            fail = f" · 失败 {it['fail']}" if it["fail"] else ""
            print(f"  {it['label']}: {it['call']} 次{extra}{fail}")
        print("  ★ 采集只是匿名 GET 文章页: 不调 api.weixin.qq.com, 不碰微信读书")
    except Exception:  # noqa: BLE001
        pass

    print("== 养号稿 ==")
    try:
        from pipeline import nurture

        st = nurture.status()
        print(f"  {'✓ 开' if st['enabled'] else '✗ 关'}"
              f"  ·  每 {st['interval_days']} 天一篇"
              f"  ·  累计 {st['count']} 篇")
        if st["due"]:
            print("  现在就该出一篇了: python main.py nurture --push")
        else:
            print(f"  下次可出: {st['next_text']}（还有 {st['days_left']} 天）")
    except Exception as e:  # noqa: BLE001
        print(f"  读取失败: {e}")

    print("== 投放能力（草稿箱）==")
    try:
        from publishers import dispatch as _dc

        rows = _dc.list_route_summary()
        if not rows:
            print("  ✗ 没有任何号可用 —— 所有自动投放都会失败")
            print("    ① 官方 API: 管理员实名后启用 AppSecret, 再 `python main.py account add`")
            print("    ② mp 后台:  `python main.py mplogin --name 号A`（扫码即可, 不需要管理员）")
        for r in rows:
            route = "官方 API" if r["route"] == _dc.ROUTE_OFFICIAL else "mp 后台"
            print(f"  ✓ id={r['id']:<2} {_vw(r['name'], 10)} → {_vw(route, 9)}({r['note']})")
        # ★ 自动投放(scheduler/runner/Web)走的是**默认号**, 单独确认它有路可走 ——
        #   有号可用 ≠ 默认号可用, 这两个不是一回事。
        d = _dc.route_of()
        if not d:
            print("  ⚠ 默认号没有可用路线 —— cron --push / 网页投放会失败")
        else:
            print(f"  默认号路线: {'官方 API' if d == _dc.ROUTE_OFFICIAL else 'mp 后台'}")
    except Exception as e:  # noqa: BLE001
        print(f"  读取失败: {e}")
    return 0


def cmd_ip(a: argparse.Namespace) -> int:
    """查本机出口 IP —— 配公众号 IP 白名单时要抄的那个地址。"""
    from publishers import wechat_draft

    print("== 本机出口 IP(微信服务器看到的地址) ==")
    info = wechat_draft.outbound_ips(timeout=8)
    if not info["ips"] and not info["ipv6"]:
        print("  ✗ 查不到(没联网或被拦截)。可在浏览器打开 ipip.net 看当前公网 IP")
        return 1
    for src, ip in info["by_source"].items():
        print(f"  {src:<20} {ip or '(查询失败)'}")
    print()
    if info["ips"]:
        print(f"  → 填这个到白名单(IPv4): {'、'.join(info['ips'])}")
    if info["ipv6"]:
        print(f"  IPv6 出口(仅供参考, 公众号白名单不支持): {'、'.join(info['ipv6'])}")
    print()
    print(f"  {info['hint']}")
    print()
    print("  多账号不需要多 IP: 同一个出口 IP 可以同时加进任意多个公众号的白名单。")
    print("  IP 白名单的作用是「授权谁能用我的 appsecret」, 不是「这个号只能从某个地点访问」。")
    print("  真正需要隔离的是内容(网盘链接/封面图/文风/发布时间), 不是网络出口。")
    return 0


def cmd_onboard(a: argparse.Namespace) -> int:
    """接号体检: 逐号真跑一遍最小链路(取 token → 读草稿箱), 不往草稿箱塞东西。"""
    import json as _json

    from publishers import probe

    results = ([probe.probe(a.account, deep=not a.no_net)]
               if a.account is not None else probe.probe_all(deep=not a.no_net))

    if a.json:
        print(_json.dumps([r.to_dict() for r in results], ensure_ascii=False, indent=1))
        return 0 if all(r.verdict == "ok" for r in results) else 1

    if not results:
        print("还没有任何账号。两种添加方式：")
        print("  python main.py account --add 资源号A --appid wx... --secret ...")
        print("  python main.py account --import accounts.txt   # 每行 名字,appid,secret[,作者]")
        return 1

    print(f"== 账号体检（{'不联网' if a.no_net else '真实调用接口'}） ==")
    print(f"{'ID':>4}  {'名字':<14} {'状态':<10} {'草稿箱':>9}  下一步")
    print("-" * 96)
    for r in results:
        label = probe.VERDICT_LABEL.get(r.verdict, r.verdict)
        box = f"{r.draft_count}/{r.draft_limit}" if r.draft_count >= 0 else "—"
        print(f"{r.account_id:>4}  {r.name[:14]:<14} {label:<10} {box:>9}  {r.next_step}")
        for n in r.notes:
            print(f"{'':>4}  · {n}")
        if r.token_error and r.verdict not in ("no_cred",):
            print(f"{'':>4}  ! {r.token_error[:150]}")

    print()
    print(f"总结: {probe.summarize(results)}")
    if any(r.verdict == "ip" for r in results):
        print("提示: IP 白名单是最常见的失败原因, 跑 python main.py ip 拿本机出口 IP")
    return 0 if all(r.verdict == "ok" for r in results) else 1


def cmd_links(a: argparse.Namespace) -> int:
    """链接归属自检: 所有成稿里的网盘链接, 是不是都是我们的。

    这是"唯一变现入口"的独立体检 —— 不依赖投放流程, 随时能跑。
    三条结论:
      ✓ 全部是我方链接
      ! 有稿子没链接(投出去白写)
      ✗ 有稿子的链接不是我们的(必须处理, 投出去等于给别人引流)
    """
    from pathlib import Path as _P

    from pipeline import link_swap

    with db.session() as c:
        rows = c.execute(
            "SELECT id, article_id, variant_no, kind, status, my_links, html_path, md_path "
            "FROM rewrite_tasks WHERE COALESCE(html_path,'') <> '' "
            "ORDER BY article_id DESC, variant_no"
        ).fetchall()
    if not rows:
        print("还没有成稿。先 python main.py decide --apply 出几篇")
        return 0

    ok = empty = bad = gone = 0
    bad_rows: list[str] = []
    print(f"{'#文章':>7} {'版':>2} {'类型':<8} {'我方':>3} {'他人':>3}  结论")
    print("-" * 78)
    for r in rows:
        d = dict(r)
        p = d["html_path"]
        mine = db.my_links_of(d) or []
        if not p or not _P(p).exists():
            gone += 1
            continue
        txt = _P(p).read_text(encoding="utf-8", errors="ignore")
        foreign = link_swap.audit(txt, mine)
        # ★ pan_identity 而非 normalize_pan: 我方链接常带 "(提取码 8888) [百度]",
        #   整串归一化对不上正文裸 URL, 会误报成"没有我方链接"。
        norm = {link_swap.pan_identity(u) for u in mine}
        hit = sum(1 for u in link_swap.find_pan_links(txt)
                  if link_swap.pan_identity(u) in norm)
        if foreign:
            bad += 1
            tag = f"✗ 他人链接 {foreign[0][:44]}"
            bad_rows.append(f"#{d['article_id']} v{d['variant_no']} → {foreign[0]}")
        elif hit == 0 and (d["kind"] or "resource") == "resource":
            empty += 1
            tag = "! 没有我方链接"
        elif hit == 0:
            ok += 1
            tag = "✓ 养号稿(按设计无链接)"
        else:
            ok += 1
            tag = "✓ 全部是我方链接"
        print(f"{d['article_id']:>7} {d['variant_no']:>2} {d['kind'] or 'resource':<8} "
              f"{hit:>3} {len(foreign):>3}  {tag}")

    print()
    print(f"合计 {len(rows)} 篇 · ✓ {ok} · ! 无链接 {empty} · ✗ 他人链接 {bad}"
          + (f" · 文件已丢 {gone}" if gone else ""))
    if bad_rows:
        print("\n必须处理的稿子:")
        for line in bad_rows:
            print(f"  {line}")
        print("\n处理办法: 重新出稿(python main.py run <id> --force), 或手动把链接换成自己的")
        return 1
    if empty:
        print("\n没有我方链接的资源稿投出去等于白写 —— 先到 redian 完成转存")
        return 0
    print("✓ 链接全部是我方的")
    return 0


def cmd_source(a: argparse.Namespace) -> int:
    """数据源体检: redian 接上了没有、数据新不新、能吃多少。"""
    import json as _json

    from sources import redian_source

    h = redian_source.health(a.days)
    if a.json:
        print(_json.dumps(h, ensure_ascii=False, indent=1))
        return 0 if h["ok"] else 1

    print("== 数据源（redian 只读） ==")
    print(f"  库文件: {h['db']}")
    if not h["exists"]:
        for w in h["warnings"]:
            print(f"  ✗ {w}")
        return 1
    print(f"  大小/改动: {h['size_mb']} MB · {h['file_mtime']}（{h['file_age']}）")
    print(f"  文章: 合计 {h['articles']['total']} 篇 · 近 {h['days']} 天 "
          f"{h['articles']['in_window']} 篇 · 今天 {h['articles']['today']} 篇")
    print(f"  最新一篇: {h['articles']['latest'] or '—'}（{h['articles']['latest_age']}）")
    print(f"  换链: 近 {h['days']} 天已换 {h['swapped']['in_window']} 篇 · "
          f"未换(待转存) {h['swapped']['pending']} 篇"
          + (f" · 标了但链不可用 {h['swapped']['unusable']} 篇"
             if h['swapped'].get('unusable') else ""))
    print(f"  供给侧: {h['benchmarks']} 个对标号 · {h['resources']} 个不同网盘资源")
    if h["demand"]:
        print("  需求信号:")
        for d in h["demand"]:
            print(f"    {d['label']:<10} {d['rows']:>6} 条 · 最新 {d['age']}"
                  f"{'  [停更]' if d['stale'] else ''}")
    m = h.get("monitor") or {}
    if m:
        print(f"  监控表: 对标号 {m['bench_total']} 个(活跃 {m['bench_active']} / "
              f"近 {h['days']} 天有更新 {m['bench_fresh']}) · "
              f"待消化线索 {m['cand_pending']} 条")
        print(f"  阅读采样: {m['traffic_samples']} 条 · "
              f"近 {h['days']} 天候选里有阅读数的 {m['read_num_filled']} 篇")
    r = h.get("radar") or []
    if r:
        print("  选题雷达(redian 已发现但还没洗过的资源):")
        for x in r[:6]:
            print(f"    {x['term']:<18} {x['n_accounts']:>2} 个号 / {x['n_titles']:>2} 个标题 · "
                  f"最新 {x['latest'] or '—'}")
    from sources import extra

    ex = extra.health()
    if ex:
        print("  外部数据源(其它项目接入):")
        for e in ex:
            stat = f"{e['rows']:>6} 条可用" if e["ok"] else f"读不到: {e['error'][:50]}"
            print(f"    {e['label']:<12} {stat}")
    else:
        print("  外部数据源: 未接入(要接就改 config/extra_sources.py)")
    print()
    if h["warnings"]:
        for w in h["warnings"]:
            print(f"  ! {w}")
    else:
        print("  ✓ 数据源在正常更新，可以直接吃")
    print("  说明: 本系统只读 SQLite，不与 redian 争写锁、不发任何网络请求")
    return 0 if h["ok"] else 1


# ---------- 自研 mp 后台投放层(扫码登录 → 建草稿) ----------
def _verify_renew_after_login(acct, verify_switch: bool = False) -> dict:
    """登录/导入后立即探测续期能力；拿到 permit=1 就记录，必要时才 switch 验证。

    ★ 2026-10-28 实测：扫码登录后立刻 `switch`，服务端会作废写会话
      （get_acct_list 200003、编辑器打不开）。所以默认**不 switch**：
      先保留可写的登录会话，permit=1 只做只读验证；日常续期由
      `mpkeepalive` 每 20h 执行。需要专门验证 switch 时传 verify_switch=True。

    返回 {"permit": bool, "switched": bool, "ok": bool, "desc": str}。
    """
    out = {"permit": False, "switched": False, "ok": False, "desc": ""}
    try:
        from publishers import mp_renew
        # 新登录/新导入 = 新会话，清掉旧的失败退避
        mp_renew.clear_retry(acct)
        desc = mp_renew.describe_permit(acct)
        out["desc"] = desc
        print(f"  续期能力: {desc}")
        if "permit=1" in desc:
            out["permit"] = True
            # 普通登录只做 keepalive 探测（不 switch），保住写会话；
            # --verify-switch / 真续期时才 switch。
            res = mp_renew.renew(acct, force_switch=verify_switch)
            mp_renew.save_if_changed(acct, res)
            out["ok"] = bool(res.ok)
            out["switched"] = bool(res.switched)
            print(f"  登录后验证: {'✓' if res.ok else '✗'} {res.text}")
            if res.switched:
                print("    已真实执行 switchacct 续期，后续每 20h 自动续一次。")
            else:
                print("    已保留登录写会话（本次未 switch）；"
                      "permit=1 已生效，后续由 mpkeepalive 每 20h 自动 switch。")
            if not res.ok:
                print("    ⚠ 登录后验证失败，请把上面的输出发给开发排查。")
        elif "permit=0" in desc:
            print("  ⚠ 未获得 switch 续期权限：这次登录**不能**无人值守续期。")
            print("    原因见上（扫码微信可见账号数/是否勾选）；只有重新扫码并")
            print("    勾选「登录后，免扫码切换我的公众号、服务号、小程序」才能解决。")
    except Exception as e:  # noqa: BLE001 - 探测失败不影响登录
        out["desc"] = f"探测失败: {e}"
        print(f"  （续期能力探测失败: {e}）")
    return out


def _parse_pushed_accounts(text: str) -> dict[int, str]:
    """解析 `pushed_accounts`（格式 `1:100000109,2:100000909`）→ {账号id: 草稿id}。"""
    out: dict[int, str] = {}
    for part in (text or "").split(","):
        part = part.strip()
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        if k.strip().isdigit() and v.strip():
            out[int(k.strip())] = v.strip()
    return out


def cmd_cover_fix(a: argparse.Namespace) -> int:
    """给已投草稿补封面（只改草稿，不发布）。

    背景：push-pending 早期只从成品 HTML 取首图，0 图稿投出去就是一块灰。
    这里用**草稿箱列表**（一次请求就能看到每篇的 `img_url`）找出无封面草稿，
    再用 cover_for_task 借一张 CDN 封面，走 `operate_appmsg?sub=update` 回填。
    """
    from pipeline import cover_pick
    from publishers import mp_draft, mp_store

    accts = {x.id: x for x in mp_store.list_enabled()}
    if a.account:
        if int(a.account) not in accts:
            print(f"  id={a.account} 不存在或已停用")
            return 1
        accts = {int(a.account): accts[int(a.account)]}
    cut = time.time() - float(a.days) * 86400 if a.days else 0.0

    # (账号id, 草稿id) → rewrite_tasks 行（补封面要用它的标题/正文/来源）
    # ★ 这里必须查全部 kind：养号稿 article_id 是负数，只查 resource 会漏掉。
    rows: dict[tuple[int, str], object] = {}
    for r in db.list_tasks(5000):
        if cut and float(r["updated_at"] or r["created_at"] or 0) < cut:
            continue
        for aid, mid in _parse_pushed_accounts(r["pushed_accounts"]).items():
            if aid in accts:
                rows[(aid, mid)] = r

    def _acct_fallback(acct, title: str):
        """最后兜底：按**这一篇的标题**生成封面。

        ★ 不再从草稿箱里拿一张现成封面：那可能是完全无关的文章
          （实测「汽水音乐」→「手机灰度模式」、「设计号关注横幅」→「Win11 镜像」）。
        """
        from pipeline import image_pick

        u = image_pick.make_cover_url(acct, title or "未命名")
        return (cover_pick.CoverPick(url=u, note="按标题生成封面") if u
                else cover_pick.CoverPick())

    todo: list[tuple[int, object, str, object | None]] = []
    for aid, acct in accts.items():
        covers = mp_draft.list_draft_covers(acct)
        if not covers:
            print(f"  ! {acct.label}: 读不到草稿箱，跳过")
            continue
        missing = [mid for mid, img in covers.items() if not img]
        print(f"  {acct.label}: 草稿 {len(covers)} 篇，无封面 {len(missing)} 篇")
        for mid in missing:
            todo.append((aid, acct, mid, rows.get((aid, mid))))
    if a.limit:
        todo = todo[:a.limit]
    if not todo:
        print("所有草稿都有封面")
        return 0
    print(f"待处理 {len(todo)} 篇" + ("（dry-run）" if a.dry_run else ""))
    ok = fail = 0
    touched: dict[int, list[str]] = {}
    for aid, acct, mid, row in todo:
        if row is None:
            # 历史草稿：库里没有成稿记录，用 sub=edit 把原文取回来再带封面写回。
            item = mp_draft.get_draft_item(acct, mid)
            if not item or not item.get("Title") or not item.get("Content"):
                print(f"  ! 草稿 {mid}（{acct.label}）取不到原文，跳过")
                fail += 1
                continue
            picked = _acct_fallback(acct, item.get("Title") or "")
            if not picked.ok:
                print(f"  ! 草稿 {mid}（{acct.label}）无可用封面，跳过")
                fail += 1
                continue
            print(f"  → 草稿 {mid}（{acct.label}）[库中无记录]: {picked.note}")
            if a.dry_run:
                continue
            res = mp_draft.update_draft_http(
                acct, mid, item["Title"], item["Content"],
                digest=item.get("Digest") or "", author=item.get("Author") or "",
                cover_url=picked.url)
            if res.ok:
                touched.setdefault(aid, []).append(mid)
                ok += 1
            else:
                print(f"     ✗ 更新失败: {res.error}")
                fail += 1
            continue
        if not Path(str(row["html_path"] or "")).exists():
            print(f"  ! #{row['article_id']} 草稿 {mid} 的 HTML 已清理，跳过")
            fail += 1
            continue
        picked = cover_pick.cover_for_task(row)
        if not picked.ok:
            picked = _acct_fallback(acct, row["new_title"] or row["src_title"])
        if not picked.ok:
            print(f"  ! #{row['article_id']} 草稿 {mid}（{acct.label}）无封面候选，跳过")
            fail += 1
            continue
        print(f"  → #{row['article_id']} 草稿 {mid}（{acct.label}）: {picked.note or '借封面'}")
        if a.dry_run:
            continue
        try:
            html = Path(row["html_path"]).read_text(encoding="utf-8")
            res = mp_draft.update_draft_http(
                acct, mid, row["new_title"] or row["src_title"], html,
                digest=row["digest"] or "", author=row["src_author"] or "",
                cover_url=picked.url)
            # 正文图直接当封面会被微信拒（ret=420001），改用借来的封面重试一次。
            if (not res.ok and "420001" in (res.error or "")
                    and picked.note == "成品首图"):
                alt = cover_pick.cover_for_task(row, force_borrow=True)
                if not alt.ok:
                    alt = _acct_fallback(acct, row["new_title"] or row["src_title"])
                if alt.ok:
                    print(f"     正文图被拒(420001)，改借封面: {alt.note or '借封面'}")
                    res = mp_draft.update_draft_http(
                        acct, mid, row["new_title"] or row["src_title"], html,
                        digest=row["digest"] or "", author=row["src_author"] or "",
                        cover_url=alt.url)
        except Exception as e:  # noqa: BLE001
            print(f"     ✗ 更新异常: {type(e).__name__}: {e}")
            fail += 1
            continue
        if res.ok:
            touched.setdefault(aid, []).append(mid)
            ok += 1
        else:
            print(f"     ✗ 更新失败: {res.error}")
            fail += 1

    # 统一复查：更新接口 ret=0 不代表封面一定生效，用列表接口再确认一次。
    if touched and not a.dry_run:
        still = []
        for aid, mids in touched.items():
            covers = mp_draft.list_draft_covers(accts[aid])
            for mid in mids:
                if not covers.get(mid):
                    still.append(f"{accts[aid].label}:{mid}")
        if still:
            print(f"  ⚠ 仍有 {len(still)} 篇封面为空: {', '.join(still)}")
            fail += len(still)
            ok -= len(still)
        else:
            print(f"  ✓ 复查通过：{ok} 篇封面均已生效")
    print(f"完成: 补上 {ok} · 失败/跳过 {fail}")
    return 0 if fail == 0 else 1


def cmd_cover_audit(a: argparse.Namespace) -> int:
    """封面体检 + 补正：找出比例不合规/缺失的封面，重挑一张能对得上的。

    两类问题都会处理：
      1. **比例不合规**：库里存着 1:1 / 1.78 的方图或窄图封面（实测 14 张源图，
         占 130 行成稿）。公众号前台按 2.35:1 展示，方图上下会被砍掉一截。
      2. **完全没封面**：成稿有 HTML 但 cover_url 为空（实测 397 行）。

    补正顺序（每步都要求结果比例合格，不合格继续往下走）：
      ① 库里存的本地封面文件（我们自己画的 900×383，天生合格）；
      ② 按标题现生成 —— 唯一必然和本文对得上的来源；
      ③ 原文章封面（题材天然一致）。

    只读写本地库和 outputs/，不碰线上草稿。要回写草稿箱请用 `cover-fix`。
    """
    from pipeline import cover_pick, image_pick
    from sources.mp_fetcher import fetch_cover

    cut = time.time() - float(a.days) * 86400 if a.days else 0.0
    rows = [r for r in db.list_tasks(5000)
            if not cut or float(r["updated_at"] or r["created_at"] or 0) >= cut]
    # ★ 只体检"有可能被发出去"的记录：dup/failed 是判重和失败稿，本来就不会投，
    #   给它们补封面纯属噪音（实测 55 行，其中 38 行连 HTML 都没有）。
    rows = [r for r in rows
            if (r["status"] or "") in ("rewritten", "drafted")
            and r["html_path"] and Path(str(r["html_path"])).exists()]
    if a.status:
        rows = [r for r in rows if (r["status"] or "") == a.status]
    if a.account:
        rows = [r for r in rows if int(r["account_id"] or 0) == int(a.account)]
    if not rows:
        print("没有匹配的成稿记录")
        return 0

    # 图片比例只按 URL 下载一次，同一张封面在多行里复用时不必重复下载
    ratio_cache: dict[str, float] = {}

    def _ratio_of(url: str) -> float:
        """URL 指向图片的宽高比；取不到返回 0（当作"未知，需补正"）。"""
        if url in ratio_cache:
            return ratio_cache[url]
        data = image_pick.download_image(url)
        img = image_pick._open(data) if data else None
        r = image_pick.cover_ratio(img) if img is not None else 0.0
        ratio_cache[url] = r
        return r

    # (行, 问题标签) —— 标签只用于打印，不参与判断
    todo: list[tuple[object, str]] = []
    ok = 0
    for r in rows:
        cover = (r["cover_url"] or "").strip()
        if not cover:
            todo.append((r, "无封面"))
            continue
        if not cover.startswith(("http://", "https://")):
            # 本地封面是我们自己画的 900×383，比例天生合格
            ok += 1
            continue
        ratio = _ratio_of(cover)
        if ratio and abs(ratio - image_pick.COVER_RATIO) <= image_pick.COVER_RATIO_TOL:
            ok += 1
        else:
            todo.append((r, f"比例 {ratio:.2f}" if ratio else "取不到图"))

    bad_n = len(todo) - sum(1 for _, t in todo if t == "无封面")
    print(f"共 {len(rows)} 行成稿：合格 {ok} · 比例不合规 {bad_n} · 无封面 {len(todo) - bad_n}")
    if not todo:
        return 0
    if a.limit:
        todo = todo[:a.limit]
    print(f"待补正 {len(todo)} 行" + ("（dry-run，只检查）" if a.dry_run else ""))

    def ok_target(img) -> bool:
        return image_pick.cover_ratio_ok(img)

    fixed = skipped = failed = 0
    for r, note in todo:
        title = r["new_title"] or r["src_title"] or ""
        stored = (r["cover_url"] or "").strip()
        new = ""

        # ① 出稿时定稿的本地封面文件仍存在 → 比例天生合格，直接用
        if stored and not stored.startswith(("http://", "https://")) and Path(stored).is_file():
            new = stored

        # ② 按标题现生成 —— 唯一必然和本文对得上的来源
        if not new:
            new = cover_pick.make_cover_file(title, r["digest"] or "")

        # ③ 仍失败则借原文章封面（题材天然一致），但必须比例合格
        if not new and (r["src_url"] or ""):
            u = fetch_cover(r["src_url"])
            if u:
                img = image_pick._open(image_pick.download_image(u) or b"")
                if img is not None and ok_target(img):
                    new = u

        if not new:
            print(f"  ! #{r['article_id']} v{r['variant_no']} 补正失败（无可用来源）")
            failed += 1
            continue
        if new == stored:
            skipped += 1
            continue
        print(f"  → #{r['article_id']} v{r['variant_no']} [{note}] {new[:70]}")
        if a.dry_run:
            continue
        try:
            db.set_task_cover(int(r["id"]), new)
            fixed += 1
        except Exception as e:  # noqa: BLE001 - 单行失败不拖垮整批
            print(f"     ✗ 写库失败: {e}")
            failed += 1
    print(f"完成: 补正 {fixed} · 跳过 {skipped} · 失败 {failed}"
          + ("（dry-run）" if a.dry_run else ""))
    if fixed and not a.dry_run:
        print("提示: 已入草稿箱的稿子要同步线上封面，请再跑 `python main.py cover-fix`")
    return 0 if failed == 0 else 1


def _candidate_from_row(row):
    """把 rewrite_tasks 行转成 cover_pick/image_pick 需要的 Candidate。"""
    from sources.redian_source import Candidate
    links = [x for x in str(row["my_links"] or "").replace(",", " ").split()
             if x.startswith(("http://", "https://"))]
    return Candidate(article_id=int(row["article_id"] or 0),
                     title=row["src_title"] or "", url=row["src_url"] or "",
                     author=row["src_author"] or "", content="", publish_at="",
                     pan_urls=[], my_pan_urls=links, res_key=row["res_key"] or "")


def _inject_body_images(content: str, urls: list[str], caption: str = "") -> str:
    """把配图插到第一段之后（同行多把图放在开头附近）。"""
    from html import escape as _esc
    block = "".join(
        f'<p><img src="{_esc(u)}" style="max-width:100%;height:auto;'
        f'display:block;margin:16px auto;border-radius:6px;" /></p>' for u in urls)
    if caption:
        block += (f'<p style="margin:8px 0 20px;text-align:center;font-size:13px;'
                  f'color:#999;">{_esc(caption)}</p>')
    m = re.search(r"</p>", content, re.I)
    if m:
        return content[:m.end()] + block + content[m.end():]
    return content + block


def cmd_image_fix(a: argparse.Namespace) -> int:
    """给正文没有图的已投草稿补图（只改草稿，不发布）。

    顺序：同资源/同类高阅读借图（去水印）→ 本地速览卡；上传 CDN 后写回草稿。
    """
    from pipeline import image_pick
    from publishers import mp_draft, mp_store

    accts = {x.id: x for x in mp_store.list_enabled()}
    if a.account:
        if int(a.account) not in accts:
            print(f"  id={a.account} 不存在或已停用")
            return 1
        accts = {int(a.account): accts[int(a.account)]}
    rows: dict[tuple[int, str], object] = {}
    for r in db.list_tasks(5000):
        for aid, mid in _parse_pushed_accounts(r["pushed_accounts"]).items():
            if aid in accts:
                rows[(aid, mid)] = r

    todo = []
    limit = int(a.limit or 0)
    stop = False
    for aid, acct in accts.items():
        covers = mp_draft.list_draft_covers(acct)
        for mid in covers:
            item = mp_draft.get_draft_item(acct, mid)
            if not item:
                continue
            if "<img" in (item.get("Content") or "").lower():
                continue
            todo.append((aid, acct, mid, item, rows.get((aid, mid)), covers.get(mid) or ""))
            if limit and len(todo) >= limit:
                stop = True
                break
        if stop:
            break
    if limit:
        todo = todo[:limit]
    if not todo:
        print("所有草稿正文都已有图")
        return 0
    print(f"待补正文图 {len(todo)} 篇" + ("（dry-run）" if a.dry_run else ""))
    ok = fail = 0
    for aid, acct, mid, item, row, cover in todo:
        title = item.get("Title") or ""
        digest = item.get("Digest") or ""
        if a.dry_run:
            print(f"  → 草稿 {mid}（{acct.label}）: {title[:30]}")
            continue
        urls: list[str] = []
        note = ""
        if row is not None and int(row["article_id"] or 0) > 0:
            urls = image_pick.borrow_body_images(
                acct, _candidate_from_row(row), limit=1)
            if urls:
                note = "借同资源/同类图"
        if not urls:
            u = image_pick.make_card_url(
                acct, title, [x for x in re.split(r"[。！？；\n]", digest) if x.strip()][:4],
                key=f"{aid}_{mid}", tag="内容速览")
            if u:
                urls = [u]
                note = "本地速览卡"
        if not urls:
            print(f"  ! 草稿 {mid}（{acct.label}）没有可用配图，跳过")
            fail += 1
            continue
        print(f"  → 草稿 {mid}（{acct.label}）: {note}")
        if a.dry_run:
            continue
        content = _inject_body_images(item.get("Content") or "", urls, digest[:30])
        res = mp_draft.update_draft_http(
            acct, mid, title, content, digest=digest,
            author=item.get("Author") or "", cover_url=cover)
        after = mp_draft.get_draft_item(acct, mid) or {}
        if res.ok and "<img" in (after.get("Content") or "").lower():
            print("     ✓ 正文图已补上")
            ok += 1
        else:
            print(f"     ✗ 失败: {res.error or '正文仍无图'}")
            fail += 1
        # 批量改草稿要限速：连续几百次写操作容易触发风控。
        time.sleep(max(0.0, float(getattr(a, "sleep", 1.5))))
    print(f"完成: 补上 {ok} · 失败/跳过 {fail}")
    return 0 if fail == 0 else 1


def cmd_mplogin(a: argparse.Namespace) -> int:
    """扫码登录一个公众号, 把登录态加密存起来(只需一次, 运营者身份也够用)。"""
    import os

    from publishers import mp_session, mp_store
    print("== 扫码登录公众号 ==")
    name = a.name
    if a.account:
        old = mp_store.get(a.account)
        if old:
            name = name or old.name
            print(f"  覆盖已有号: {old.label} (id={old.id}, bizuin={old.bizuin})")
    print(f"  账号名: {name or '(未命名)'}")
    print("  ★ 只需能登录后台: 管理员或运营者都行, **不需要启用 AppSecret**")
    print("  ★ 绑运营者路径: 号主在「设置与开发 → 人员设置 → 运营者管理」邀请你,")
    print("    你微信点同意即可(前提: 你的微信号已关注该号 + 已开通账号保护)")
    print("  ★ 续期**不是**靠每 4h 访问后台：服务端会话按登录时间到期（实测 54h~97h），")
    print("    访问后台只续客户端 cookie，不会延长服务端会话。")
    print()
    print("  ★★ 这一次扫码必须拿到 permit=1，否则无法无人值守续期：")
    print("     1) 用**能看到 ≥2 个公众号/服务号/小程序**的微信扫码（只绑 1 个永远没有该选项）；")
    print("     2) 手机确认页勾选「登录后，免扫码切换我的公众号、服务号、小程序」；")
    print("     3) 浏览器弹出账号列表时点选目标号（脚本也会尝试按昵称自动点选）。")
    print("    拿到 permit=1 后，系统每 20h 自动 switchacct，不再需要扫码。")
    qr = a.qr or os.path.join(
        "outputs", f"mplogin_{name or 'scan'}_{time.strftime('%H%M%S')}.png")
    try:
        os.makedirs(os.path.dirname(qr) or ".", exist_ok=True)
    except Exception:
        pass
    fn = mp_session.scan_login if a.fast else mp_session.scan_login_browser
    # ★ 多账号微信扫码后会弹账号列表；必须把目标昵称传给浏览器，让它点对号。
    #   以前 mplogin 没传 select_account，等于自动点选功能只存在于 mpkeepalive 里，
    #   手工登录反而更容易落到列表第一项（小程序/别的号）。
    target_name = ""
    old_acct = mp_store.get(a.account) if a.account else None
    if old_acct:
        target_name = old_acct.nickname or old_acct.name or ""

    # ---- 账号级浏览器身份：UA / 分辨率 / 指纹噪声 / 出口代理 ----
    # 同一账号重登复用旧 profile；新账号按 bizuin/名称稳定生成，避免多号同指纹。
    import json as _json

    from core import db as _db
    group = (getattr(a, "group", "") or
             (old_acct.proxy_group if old_acct else ""))
    prof: dict = {}
    if old_acct and old_acct.browser_profile:
        try:
            prof = _json.loads(old_acct.browser_profile)
        except Exception:  # noqa: BLE001
            prof = {}
    seed = ((old_acct.bizuin if old_acct else "")
            or (old_acct.name if old_acct else "")
            or name or f"tmp-{int(time.time())}")
    if not prof:
        prof = mp_session.browser_profile(seed, group)
    else:
        prof.setdefault("proxy_group", group)
    # 代理自动失败转移：旧代理 failed 或换了组时，重新从池里选一个可用代理。
    old_proxy_failed = False
    if old_acct and old_acct.proxy:
        try:
            pr = next((r for r in _db.list_proxies()
                       if str(r["url"]) == old_acct.proxy), None)
            old_proxy_failed = pr is not None and (pr["status"] or "") == "failed"
        except Exception:  # noqa: BLE001
            pass
    group_changed = bool(getattr(a, "group", "") and old_acct
                         and a.group != (old_acct.proxy_group or ""))
    if (old_proxy_failed or group_changed) and not getattr(a, "proxy", ""):
        prof["proxy"] = _db.pick_proxy(seed, group)
    ua = (getattr(a, "ua", "") or (old_acct.ua if old_acct else "")
          or prof.get("ua") or settings.mp_ua)
    proxy = (getattr(a, "proxy", "")
             or ("" if (old_proxy_failed or group_changed)
                 else (old_acct.proxy if old_acct else ""))
             or prof.get("proxy") or settings.mp_proxy)
    if getattr(a, "no_proxy", False):
        # 本次登录强制本机 IP：避免新号自动分到号续那批共享代理上
        proxy = ""
        prof["proxy"] = ""
    vp = prof.get("viewport") or {"width": 1280, "height": 1024}
    dpr = float(prof.get("device_scale_factor") or 1.0)
    init_script = mp_session.profile_init_script(seed, group)
    print(f"  浏览器身份: UA=Chrome/{ua.split('Chrome/')[-1].split(' ')[0] if 'Chrome/' in ua else '?'}"
          f" · {vp.get('width')}x{vp.get('height')} · DPR={dpr:g}"
          f" · 代理={'有' if proxy else '本机'}"
          f" · seed={seed[:12]}")
    if not a.fast:
        print("  (用浏览器登录, 微信改接口也不受影响; 想走纯 HTTP 加 --fast)")
    try:
        if a.fast:
            acct = fn(name, timeout=a.timeout, qr_png=qr, log=print)
        else:
            def _pop_qr(p: str) -> None:
                """把二维码弹到桌面：浏览器窗口可能被挡住，弹图最直观。"""
                try:
                    os.startfile(p)  # type: ignore[attr-defined]
                    print(f"  · 已弹出二维码图片: {p}")
                except Exception as e:  # noqa: BLE001
                    print(f"  （弹二维码失败，请打开 {p}: {e}）")

            acct = fn(name, timeout=a.timeout, qr_png=qr, log=print,
                      select_account=target_name, on_qr=_pop_qr,
                      ua=ua, proxy=proxy, viewport=vp,
                      device_scale_factor=dpr,
                      timezone_id=prof.get("timezone_id", "Asia/Shanghai"),
                      locale=prof.get("locale", "zh-CN"),
                      init_script=init_script)
    except mp_session.MPLoginError as e:
        print(f"\n  ✗ 登录失败: {e}")
        print(f"  → 下一步: {e.hint}")
        return 1
    # 无论浏览器/纯 HTTP，都把这次的身份固定到账号上。
    acct.ua = ua
    acct.proxy = proxy
    acct.proxy_group = group
    acct.browser_profile = _json.dumps(prof, ensure_ascii=False)

    # ★ 扫码后先打印这个登录上下文能看到什么：测试号有没有生效、permit 是多少，
    #   在"按 bizuin 校验/保存"之前就能看到，避免又白扫一次。
    try:
        from publishers import mp_renew
        _probe = mp_renew.acct_info(acct)
        print(f"  扫码会话可见: permit={_probe.permit} "
              f"公众号={_probe.visible_accounts} 小程序={_probe.visible_wxa} "
              f"服务号={_probe.visible_service} 商品={_probe.visible_products}")
        if _probe.account_names:
            print("    公众号: " + "、".join(_probe.account_names))
        if _probe.wxa_names:
            print("    小程序: " + "、".join(_probe.wxa_names))
        if _probe.account_names and not acct.nickname:
            # 浏览器登录页有时提取不到昵称；用 get_acct_list 的真实名称补上，
            # 避免 mpls 一直显示"真实名称未知"。
            acct.nickname = _probe.account_names[0]
    except Exception as e:  # noqa: BLE001 - 诊断失败不影响登录
        print(f"  （扫码会话探测失败: {e}）")
    # ★ 扫码时如果浏览器弹出“选择账号”（微信管理多个公众号时会出现），很容易点错。
    #   这里按 bizuin 校验，扫错号就不落库，避免把两个号的登录态/名称搞混。
    if a.account:
        old = mp_store.get(a.account)
        if old and old.bizuin and acct.bizuin and str(old.bizuin) != str(acct.bizuin):
            # ★ 扫到同微信下的另一个已存在号：不要丢弃这次登录，保存到它自己的行。
            #   以前直接 return，等于白扫一次（实测顺心漫笔/顺心鮟鱇经常被默认选中）。
            same = mp_store.by_bizuin(acct.bizuin)
            if same:
                print(f"\n  ⚠ 你扫的是「{same.label}」(id={same.id}, bizuin={acct.bizuin})，")
                print(f"    不是目标「{old.label}」(id={old.id}, bizuin={old.bizuin})；")
                print(f"    已把这次登录保存到「{same.label}」，不会覆盖目标号。")
                acct.id = same.id
                acct.name = same.name or acct.name
                acct.nickname = acct.nickname or same.nickname
                mp_store.save(acct)
                _verify_renew_after_login(acct)
                print("  → 如要登录目标号，请重新扫码，并在手机上手动点选目标公众号。")
                return 0
            print(f"\n  ✗ 你扫的是「{acct.label}」(bizuin={acct.bizuin})，")
            print(f"    与要覆盖的「{old.label}」(bizuin={old.bizuin}) 不是同一个号。")
            print("    为避免搞混，本次不保存。请用目标账号的管理员/运营者微信重新扫码。")
            return 1
    else:
        # 没指定 --account 时按 bizuin 自动对上库里已有的号，保留原来的别名，
        # 这样用户不必先知道"这个号在库里叫第几号"。
        same = mp_store.by_bizuin(acct.bizuin)
        if same and same.name:
            acct.name = same.name
    aid = mp_store.save(acct)
    print(f"\n  ✓ 登录成功: {acct.label} (bizuin={acct.bizuin}, id={aid})")
    print(f"    登录态已加密存库; token 长度 {len(acct.token)}")
    verdict = _verify_renew_after_login(acct)
    if getattr(a, "require_permit", False) and not verdict.get("permit"):
        print("\n  ✗ 本次接入未拿到 permit=1，**不满足无人值守续期的条件**。")
        print("    登录态已保存，但只能按观测寿命（约 2.25~4 天）使用；")
        print("    如需长期自动续期，请换一个绑定 ≥2 个账号的微信重新扫码，")
        print("    并在手机确认页勾选「免扫码切换」。")
        return 2
    print("  → 下一步: python main.py mpls 看一眼 / python main.py mpdraft --html <文件> 试投一篇")
    return 0


def cmd_cloud_license(a: argparse.Namespace) -> int:
    """云端卡密：状态 / 激活 / 心跳 / 解绑。"""
    from core import cloud_license

    action = getattr(a, "action", "status") or "status"
    try:
        if action == "activate":
            if not getattr(a, "key", ""):
                print("  ✗ 用法: python main.py cloud-license activate --key <卡密>")
                return 1
            st = cloud_license.activate(a.key)
        elif action == "heartbeat":
            st = cloud_license.heartbeat()
        elif action == "deactivate":
            cloud_license.deactivate()
            print("  ✓ 已清除本机卡密缓存")
            return 0
        else:
            st = cloud_license.status(refresh=True)
    except cloud_license.CloudLicenseError as exc:
        print(f"  ✗ {exc}")
        return 1

    print("== 云端卡密 ==")
    print(f"  状态: {'有效' if st.valid else '无效'}"
          + (f"（{st.reason}）" if st.reason else ""))
    print(f"  产品: {st.product or '(未激活)'}  ·  卡密尾号: {st.card_tail or '-'}")
    print(f"  机器码: {st.machine_code}")
    if st.expires_at:
        left = f"{st.days_left:g} 天" if st.days_left is not None else "?"
        print(f"  到期: {st.expires_at}（剩余 {left}）")
    print(f"  服务器: {cloud_license._server()}")
    return 0 if st.valid else 1


def cmd_mpls(a: argparse.Namespace) -> int:
    from publishers import mp_session, mp_store
    accts = mp_store.list_all()
    if not accts:
        print("== mp 登录态 ==")
        print("  还没有任何号。先执行: python main.py mplogin --name 号A")
        return 0
    print(f"== mp 登录态（{len(accts)} 个号）==")
    dflt = mp_store.default()
    for x in accts:
        star = "★" if (dflt and dflt.id == x.id) else " "
        tag = f"  [{x.note}]" if x.note else ""
        # 优先显示公众号真实名称（nickname）；拿不到时明确标注，别用"号A"冒充账号名。
        shown = x.label if x.nickname else f"{x.label}(真实名称未知, 重扫后自动补全)"
        alias = (f"  别名={x.name}" if x.nickname and x.name
                 and x.name != x.nickname else "")
        off = "" if x.enabled else "  （已停用，不参与调度/续期）"
        owner = ("  [续期由号续负责]" if getattr(x, "renew_owner", "self") == "haoxu"
                 else "")
        net = (f"  [代理:{_mask_proxy(x.proxy)}"
               + (f" 组:{x.proxy_group}" if x.proxy_group else "") + "]"
               if x.proxy else "  [本机IP]")
        print(f"  {star} id={x.id}  {shown}  bizuin={x.bizuin}  "
              f"更新于 {x.age_text()}{alias}{tag}{off}{owner}{net}")
    if a.probe:
        print("\n== 逐个探测（只读，不写任何东西）==")
        from publishers import mp_renew
        for x in accts:
            if not x.enabled:
                print(f"  - {x.label}: 已停用，跳过探测")
                continue
            ok, msg = mp_session.probe(x)
            if ok:
                can, why = mp_session.can_edit(x)
                perm = mp_renew.describe_permit(x)
                print(f"  ✓ {x.label}: 读有效 · 写{'可用' if can else '不可用: ' + why}"
                      f" · {perm}")
            else:
                print(f"  ✗ {x.label}: {msg}")
                print(f"     → {mp_session.relogin_hint(x)}")
    return 0


def cmd_mpprobe(a: argparse.Namespace) -> int:
    from publishers import mp_renew, mp_session, mp_store
    accts = mp_store.list_enabled()
    if not accts:
        print("  还没有登录任何号: python main.py mplogin --name 号A")
        return 1
    bad = 0
    for x in accts:
        ok, msg = mp_session.probe(x)
        if ok:
            can, why = mp_session.can_edit(x)
            perm = mp_renew.describe_permit(x)
            print(f"  ✓ {x.label}: 读有效({msg}) · 写{'可用' if can else '不可用: ' + why}"
                  f" · {perm}")
        else:
            print(f"  ✗ {x.label}: {msg}")
            bad += 1
            print(f"     → {mp_session.relogin_hint(x)}")
    return 0 if bad == 0 else 1


def _haoxu_pick(items, selector: str):
    """按 id/名称/wxid/bizuin 精确匹配号续账号；没有精确命中时做唯一模糊匹配。"""
    sel = (selector or "").strip()
    if not sel:
        return None
    exact = [h for h in items
             if sel in (h.id, h.name, h.wxid, h.bizuin)]
    if exact:
        return exact[0]
    fuzzy = [h for h in items
             if sel in (h.name or "") or sel in (h.wxid or "") or sel in (h.bizuin or "")]
    return fuzzy[0] if len(fuzzy) == 1 else None


def _haoxu_apply(acct, h, *, renew: bool = False, with_proxy: bool = True) -> None:
    """把号续的 cookie/token/指纹/代理/浏览器身份写进本项目账号。

    ★ 只抄凭证，不 switch。号续默认仍负责续期（renew_owner=haoxu），
      mpkeepalive 会跳过这些号，避免两边 switch 互相顶号。
    """
    import json as _json
    import time as _time

    from core import db as _db

    acct.cookies = dict(h.cookie or {})
    if h.token:
        acct.token = h.token
    if h.fingerprint:
        acct.fingerprint = h.fingerprint
    if h.ua:
        acct.ua = h.ua

    proxy_url = h.proxy_url if with_proxy else ""
    if proxy_url:
        acct.proxy = proxy_url
        acct.proxy_group = "haoxu"
        try:
            _db.add_proxy_ex(h.proxy_label or "号续代理", proxy_url,
                             note=f"号续导入({h.label})", group_name="haoxu")
        except Exception as e:  # noqa: BLE001 - 代理入库失败不影响账号导入
            print(f"    ! 代理入库失败: {e}")

    try:
        prof = _json.loads(acct.browser_profile or "{}") or {}
    except Exception:  # noqa: BLE001
        prof = {}
    if h.ua:
        prof["ua"] = h.ua
    if h.viewport:
        prof["viewport"] = h.viewport
    if proxy_url:
        prof["proxy"] = proxy_url
        prof["proxy_group"] = "haoxu"
    prof.setdefault("locale", "zh-CN")
    prof.setdefault("timezone_id", "Asia/Shanghai")
    acct.browser_profile = _json.dumps(prof, ensure_ascii=False)

    acct.renew_owner = "self" if renew else "haoxu"
    acct.note = "haoxu"
    acct.updated_at = _time.time()


def cmd_mpimport_haoxu(a: argparse.Namespace) -> int:
    """从号续本地库导入 cookie（号续的号通常 permit=1，可 cookie-only 自动续期）。"""
    import time as _time

    from publishers import haoxu, mp_renew, mp_store
    from publishers.mp_session import MPAccount

    items = haoxu.list_accounts(include_disabled=True)
    if not items:
        print(f"  ✗ 读不到号续库: {haoxu.db_path()}")
        print("    确认号续已安装并至少登录过一个号；或用 HAOXU_DB 指定路径。")
        return 1
    if a.list:
        print(f"== 号续账号（{len(items)} 个）==")
        for x in items:
            print(f"  {x.label:24} wxid={x.wxid or '-':18} bizuin={x.bizuin or '-':12} "
                  f"switch_on={int(x.switch_on)} status={x.status} "
                  f"proxy={x.proxy_label or '本机'} exit={x.exit_ip or '-'}")
        return 0

    # ---- 单号导入/同步：先拿一个号试跑（--haoxu 名称/id/bizuin）----
    if getattr(a, "haoxu", ""):
        h = _haoxu_pick(items, a.haoxu)
        if h is None:
            print(f"  ✗ 号续里找不到「{a.haoxu}」；先跑 --list 看名称")
            return 1
        if not h.cookie or not h.bizuin:
            print(f"  ✗ 号续「{h.label}」cookie/bizuin 不完整，换一个号")
            return 1
        existing = mp_store.by_bizuin(h.bizuin)
        if existing:
            acct = existing
            print(f"  = 号续「{h.label}」已在本项目（id={acct.id}），按同步处理")
        else:
            acct = MPAccount(name=h.name or h.wxid, nickname=h.name,
                             bizuin=h.bizuin, cookies=dict(h.cookie),
                             token=h.token, fingerprint=h.fingerprint,
                             note="haoxu", enabled=True)
            print(f"  + 新号：{h.label} bizuin={h.bizuin}")
        _haoxu_apply(acct, h, renew=a.renew, with_proxy=not a.no_proxy)
        print(f"    代理: {h.proxy_label or '本机'}"
              + (f"（出口 {h.exit_ip}）" if h.exit_ip else "")
              + f" · 指纹: {h.fingerprint[:8] or '无'}"
              + f" · UA: {h.ua[:40] or '全局'}")
        if a.dry_run:
            print("    （dry-run，未写库）")
            return 0
        aid = mp_store.save(acct)
        print(f"  ✓ 已写入 id={aid}；renew_owner={acct.renew_owner}"
              + ("（本项目接管续期）" if a.renew else "（号续负责续期，本项目只发稿）"))
        # 只读探测：带代理走一次 get_acct_list，验证 cookie/permit/出口
        print(f"  {mp_renew.describe_permit(acct)}")
        if a.renew:
            print("  ⚠ 已接管续期：请到号续里关掉该号的自动续期，否则两边 switch 会互相顶号。")
        return 0

    # ---- 模式 S: 只同步（号续负责续期，本项目只拿凭证去发稿）----
    # ★ 这是"登进号续、我读凭证"的正确姿势：号续每天 00:01 自己 switch，
    #   本项目只把最新的 cookie/token/fingerprint 抄过来用，**绝不 switch**。
    #   两边同时 switch 会互相作废 session，所以同步后把 renew_owner 标成 haoxu，
    #   mpkeepalive 会跳过这些号。
    if getattr(a, "sync", False):
        accts = mp_store.list_enabled()
        if a.account:
            one = mp_store.get(a.account)
            if not one:
                print(f"  id={a.account} 不存在")
                return 1
            accts = [one]
        skipped_self = [x for x in accts if haoxu.owned_by_us(x)]
        for x in skipped_self:
            print(f"  = {x.label}: 本项目接管续期(renew_owner=self)，跳过同步"
                  "（号续副本比本地 switch 会话旧，覆盖会顶掉会话）")
        accts = haoxu.sync_targets(accts)
        synced = miss = 0
        for acct in accts:
            h = haoxu.find_for(acct, items)
            if not h or not h.cookie or not h.bizuin:
                print(f"  - {acct.label}: 号续里没有匹配/不完整（bizuin={acct.bizuin}）")
                miss += 1
                continue
            age = ((_time.time() - h.last_renew_ts) / 3600
                   if h.last_renew_ts else None)
            print(f"  → {acct.label} ← 号续「{h.label}」bizuin={h.bizuin} "
                  + (f"最近续期 {age:.1f}h 前" if age is not None else "无续期记录"))
            if a.dry_run:
                synced += 1
                continue
            _haoxu_apply(acct, h, renew=False, with_proxy=not a.no_proxy)
            mp_store.save(acct)
            # 只读探测 permit；不 switch（switch 交给号续）
            print(f"    已同步 · {mp_renew.describe_permit(acct)}")
            synced += 1
        print(f"\n同步 {synced} 个，未匹配 {miss} 个"
              + (f"，本项目接管跳过 {len(skipped_self)} 个" if skipped_self else "")
              + ("（dry-run，未写库）" if a.dry_run else ""))
        print("  号续负责续期；本项目 mpkeepalive 会跳过这些号，避免两边 switch 互相顶号。")
        print("  如需本项目接管：mpimport-haoxu --account N --renew，并在号续里关掉该号续期。")
        return 0

    # ---- 模式 A: 把号续里所有在用号作为新账号导入 ----
    if a.add_all:
        existing = {str(x.bizuin or "") for x in mp_store.list_all() if x.bizuin}
        added = skipped = 0
        for h in items:
            if h.status != 1 or not h.cookie or not h.bizuin:
                continue
            if h.bizuin in existing:
                print(f"  = {h.label}: 已存在（bizuin={h.bizuin}），跳过")
                skipped += 1
                continue
            print(f"  + {h.label} bizuin={h.bizuin} "
                  f"switch_on={int(h.switch_on)}")
            if a.dry_run:
                added += 1
                continue
            acct = MPAccount(name=h.name, nickname=h.name, bizuin=h.bizuin,
                             cookies=dict(h.cookie), token=h.token,
                             fingerprint=h.fingerprint, note="haoxu", enabled=True)
            _haoxu_apply(acct, h, renew=a.renew, with_proxy=not a.no_proxy)
            aid = mp_store.save(acct)
            print(f"    id={aid} · 代理={h.proxy_label or '本机'}"
                  + (f"（出口 {h.exit_ip}）" if h.exit_ip else ""))
            added += 1
            if a.renew:
                desc = mp_renew.describe_permit(acct)
                print(f"    id={aid} · {desc}")
                res = mp_renew.renew(acct, force_switch=True)
                mp_renew.save_if_changed(acct, res)
                print(f"    续期验证: {'✓' if res.ok else '✗'} {res.text}")
        print(f"\n新增 {added} 个，跳过 {skipped} 个"
              + ("（dry-run，未写库）" if a.dry_run else ""))
        if added and not a.dry_run:
            print("  ⚠ 同一批号不要同时让号续和本项目续期：switch 会作废另一边的 session。")
            print("     二选一：停用号续里这些号的续期，或只把本项目当只读备份。")
        return 0

    if a.account:
        one = mp_store.get(a.account)
        if not one:
            print(f"  id={a.account} 不存在")
            return 1
        accts = [one]
    else:
        accts = mp_store.list_enabled()

    matched = 0
    for acct in accts:
        h = haoxu.find_for(acct, items)
        if not h:
            print(f"  - {acct.label}: 号续里没有匹配的账号（bizuin={acct.bizuin}）")
            continue
        if not h.cookie or not h.bizuin:
            print(f"  - {acct.label}: 号续「{h.label}」cookie 不完整，跳过")
            continue
        matched += 1
        print(f"  → {acct.label} ← 号续「{h.label}」bizuin={h.bizuin} "
              f"switch_on={int(h.switch_on)}")
        if a.dry_run:
            continue
        _haoxu_apply(acct, h, renew=a.renew, with_proxy=not a.no_proxy)
        mp_store.save(acct)
        desc = mp_renew.describe_permit(acct)
        print(f"    已导入 · {desc}")
        if a.renew:
            print("    ⚠ 本项目已接管续期：请在号续里关掉该号的自动续期，"
                  "否则两边 switch 会互相顶号。")
        if a.renew:
            res = mp_renew.renew(acct, force_switch=True)
            mp_renew.save_if_changed(acct, res)
            print(f"    续期验证: {'✓' if res.ok else '✗'} {res.text}")
            for n in res.notes:
                print(f"      · {n}")

    print(f"\n匹配 {matched}/{len(accts)} 个号"
          + ("（dry-run，未写库）" if a.dry_run else ""))
    if matched == 0:
        print("号续里没有同一批公众号的 cookie。")
        print("两条路：① 把这几个号也登进号续，再跑本命令；")
        print("       ② 用绑定≥2 个账号的微信在 mplogin 里重新扫码并勾选「免扫码切换」。")
    return 0


def _mpimport_batch(a: argparse.Namespace) -> int:
    """批量导入 JSON 里的多个 cookie。

    支持两种格式：
      [{"name":"号D","nickname":"顺心漫笔","cookie":"k=v; k=v", "token":"..."}]
      {"号D": "k=v; k=v", "号E": "k=v; k=v"}
    """
    import json as _json

    from publishers import mp_renew, mp_session, mp_store

    try:
        data = _json.load(open(a.batch, encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"  ✗ 读不到批量文件 {a.batch}: {e}")
        return 1
    entries: list[dict] = []
    if isinstance(data, dict):
        for name, v in data.items():
            if isinstance(v, str):
                entries.append({"name": name, "cookie": v})
            elif isinstance(v, dict):
                entries.append({"name": name, **v})
    elif isinstance(data, list):
        entries = [x for x in data if isinstance(x, dict)]
    if not entries:
        print("  ✗ 文件里没有可导入的条目")
        return 1

    print(f"== 批量导入 {len(entries)} 个号 ==")
    ok = fail = 0
    for i, ent in enumerate(entries, 1):
        name = str(ent.get("name") or ent.get("nickname") or f"号{i}")
        raw = str(ent.get("cookie") or "").strip()
        if not raw:
            print(f"  - {name}: 没有 cookie，跳过")
            fail += 1
            continue
        print(f"  [{i}/{len(entries)}] {name}")
        if getattr(a, "dry_run", False):
            # dry-run 也真正解析并探测一次，只是不写库 —— 用来判断供应商的 cookie
            # 到底是不是 permit=1，避免导进来才发现不能续。
            try:
                acct = mp_session.import_cookie(raw, name=name, log=print)
                desc = mp_renew.describe_permit(acct)
                print(f"    {desc}")
                if getattr(a, "require_permit", False) and "permit=1" not in desc:
                    print("    ✗ 不是 permit=1，不能用于无人值守续期")
                    fail += 1
                else:
                    ok += 1
            except Exception as e:  # noqa: BLE001
                print(f"    ✗ 验证失败: {e}")
                fail += 1
            continue
        try:
            acct = mp_session.import_cookie(raw, name=name, log=print)
        except Exception as e:  # noqa: BLE001
            print(f"    ✗ 导入失败: {e}")
            fail += 1
            continue
        if ent.get("nickname"):
            acct.nickname = str(ent["nickname"])
        if ent.get("fingerprint"):
            acct.fingerprint = str(ent["fingerprint"])
        if ent.get("ua"):
            acct.ua = str(ent["ua"])
        if ent.get("proxy"):
            acct.proxy = str(ent["proxy"])
        if ent.get("browser_profile"):
            acct.browser_profile = str(ent["browser_profile"])
        want_biz = str(ent.get("bizuin") or "")
        if want_biz and acct.bizuin and want_biz != acct.bizuin:
            print(f"    ✗ bizuin 不一致：文件 {want_biz}，实际 {acct.bizuin}，未保存")
            fail += 1
            continue
        try:
            aid = mp_store.save(acct)
        except Exception as e:  # noqa: BLE001
            print(f"    ✗ 保存失败: {e}")
            fail += 1
            continue
        print(f"    ✓ 已存库 id={aid} bizuin={acct.bizuin}")
        if getattr(a, "renew", False):
            desc = mp_renew.describe_permit(acct)
            print(f"    {desc}")
            res = mp_renew.renew(acct, force_switch=True)
            mp_renew.save_if_changed(acct, res)
            print(f"    续期验证: {'✓' if res.ok else '✗'} {res.text}")
            if getattr(a, "require_permit", False) and "permit=1" not in desc:
                print("    ✗ 不是 permit=1，不能用于无人值守续期")
                fail += 1
                continue
        elif getattr(a, "require_permit", False):
            desc = mp_renew.describe_permit(acct)
            if "permit=1" not in desc:
                print(f"    {desc}")
                print("    ✗ 不是 permit=1，不能用于无人值守续期")
                fail += 1
                continue
        ok += 1
    print(f"\n完成: 成功 {ok} · 失败/跳过 {fail}"
          + ("（dry-run，未写库）" if getattr(a, "dry_run", False) else ""))
    if ok and not getattr(a, "dry_run", False):
        print("  → 下一步: python main.py mpls --probe 检查 permit / 绑定数量")
    return 0 if fail == 0 else 1


def cmd_mpimport(a: argparse.Namespace) -> int:
    """导入浏览器里已登录的 mp 后台 cookie(不想再扫码时用)。"""
    from publishers import mp_session, mp_store
    if getattr(a, "batch", ""):
        return _mpimport_batch(a)
    raw = a.cookie or ""
    if not raw and a.file:
        try:
            with open(a.file, encoding="utf-8") as f:
                raw = f.read()
        except Exception as e:
            print(f"  ✗ 读不到文件 {a.file}: {e}")
            return 1
    if not raw:
        print("  从剪贴板/粘贴读取 cookie，粘贴完按 Ctrl+Z 回车（或直接 Ctrl+C 取消）:")
        try:
            raw = sys.stdin.read()
        except Exception:
            raw = ""
    if not raw.strip():
        print("  ✗ 没有拿到 cookie 内容")
        return 1

    print("== 导入 mp 后台 cookie ==")
    try:
        acct = mp_session.import_cookie(raw, name=a.name, log=print)
    except mp_session.MPLoginError as e:
        print(f"\n  ✗ 导入失败: {e}")
        print(f"  → 下一步: {e.hint}")
        return 1
    # 账号级身份：显式参数优先，否则用全局默认；每个号可不同。
    acct.ua = getattr(a, "ua", "") or acct.ua or settings.mp_ua
    acct.proxy = (getattr(a, "proxy", "") or acct.proxy
                  or settings.mp_proxy)
    if getattr(a, "dry_run", False):
        from publishers import mp_renew
        desc = mp_renew.describe_permit(acct)
        print(f"\n  ✓ cookie 可用: {acct.label} (bizuin={acct.bizuin})")
        print(f"  {desc}")
        print("  （dry-run，未写库）")
        if getattr(a, "require_permit", False) and "permit=1" not in desc:
            print("\n  ✗ 这份 cookie 不是 permit=1，**不能用于无人值守续期**。")
            print("    需要从能看到 ≥2 个账号、且勾选过「免扫码切换」的登录上下文导出。")
            return 2
        return 0
    aid = mp_store.save(acct)
    print(f"\n  ✓ 已导入并存库: {acct.label} (id={aid})")
    # 续期能力：permit=1 才能靠 switchacct 长期免扫码；permit=0 只能活一个会话周期。
    verdict = _verify_renew_after_login(acct)
    if getattr(a, "require_permit", False) and not verdict.get("permit"):
        print("\n  ✗ 这份 cookie 未拿到 permit=1，**不满足无人值守续期的条件**。")
        print("    已保存，但只能按观测寿命（约 2.25~4 天）使用。")
        return 2
    print("  → 下一步: python main.py mpls 看一眼 / python main.py mpdraft <html> 试投一篇")
    return 0


def cmd_mpexport(a: argparse.Namespace) -> int:
    """导出 mp 登录态（cookie/token/fingerprint）到本地文件。

    ★ 号续也有 Cookie 导出；自研系统要能双向迁移就得有。
    ★ 导出文件等于账号控制权，默认写到 outputs/，只在本机使用，不要发群/提交 git。
    """
    import json as _json
    import time as _time

    from publishers import mp_store

    if a.account:
        one = mp_store.get(a.account)
        if not one:
            print(f"  id={a.account} 不存在")
            return 1
        accts = [one]
    else:
        accts = mp_store.list_all()
    accts = [x for x in accts if x.cookies and x.bizuin]
    if not accts:
        print("  ✗ 没有可导出的登录态")
        return 1

    rows = []
    for x in accts:
        rows.append({
            "id": x.id,
            "name": x.name,
            "nickname": x.nickname,
            "bizuin": x.bizuin,
            "cookie": "; ".join(f"{k}={v}" for k, v in x.cookies.items()),
            "token": x.token,
            "fingerprint": x.fingerprint or "",
            "ua": x.ua or "",
            "proxy": x.proxy or "",
            "browser_profile": x.browser_profile or "",
            "note": x.note,
            "enabled": bool(x.enabled),
        })

    out = a.out or str(Path("outputs") / f"mpexport_{_time.strftime('%Y%m%d_%H%M%S')}.json")
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  ✓ 已导出 {len(rows)} 个号 → {p}")
    print("  ⚠ 文件包含完整 cookie/token，等同账号控制权；仅本机保存，勿发群、勿提交 git。")
    for x in rows:
        print(f"     {x['name']} / {x['nickname'] or '-'} / bizuin={x['bizuin']} "
              f"/ enabled={int(x['enabled'])}")
    return 0


def cmd_login_sync(a: argparse.Namespace) -> int:
    """把桌面安装版库的登录态镜像到本环境。

    真正的续期(switchacct)在 desktop 版跑；它每次 switch 后本库旧 cookie
    就作废 —— 跑一次本命令即可拿到 desktop 最新的活 cookie(解密→重加密镜像)。
    """
    from publishers import mp_login_guard

    r = mp_login_guard.sync_from_desktop()
    print(f"  {r.message}")
    if r.dead:
        print(f"  ✗ 仍有失效: {'、'.join(r.dead)}")
        print("  → desktop 版那边也需要处理(重扫/看它的续期流水 mprenew-report)")
        return 1
    return 0 if r.ok else 1


def cmd_login_watch(a: argparse.Namespace) -> int:
    """登录态看门狗: 逐号 probe, 新增失效写告警 —— 续期断了必须立刻知道。"""
    from publishers import mp_login_guard

    alive, total, dead = mp_login_guard.watchdog()
    print(f"  存活 {alive}/{total}")
    if dead:
        print(f"  ✗ 失效: {'、'.join(dead)}")
        print("  → 已写告警(alerts)。desktop 版续期归它管；本环境先: python main.py login-sync")
        return 1
    return 0


def cmd_mpkeepalive(a: argparse.Namespace) -> int:
    """续期保活: 有切换权限的号走 switchacct 续期，其余号滚动保活并提前告警。"""
    from publishers import mp_renew, mp_session, mp_store
    accts = mp_store.list_enabled()
    if not accts:
        print("  还没有登录/导入任何号")
        return 1
    only = getattr(a, "account", None)
    if only:
        accts = [x for x in accts if x.id == int(only)]
        if not accts:
            print(f"  没有 id={only} 的号")
            return 1
    bad = 0
    readonly: list[str] = []
    failed: list[str] = []
    pending: list[str] = []
    long_login: list[str] = []
    stale: list[str] = []
    stale_labels: list[str] = []
    # ★ 号续负责续期的号：本项目只同步凭证、不 switch，否则两边会互相顶号。
    external = [x for x in accts if getattr(x, "renew_owner", "self") == "haoxu"]
    if external:
        print(f"  ℹ {len(external)} 个号由号续续期，本项目跳过 switch: "
              f"{', '.join(x.label for x in external)}")
        print("    如需本项目接管：mpimport-haoxu --account N --renew，"
              "并在号续里关掉该号自动续期。")
    accts = [x for x in accts if getattr(x, "renew_owner", "self") != "haoxu"]
    if not accts:
        print("  本轮没有需要本项目续期的号（全部由号续负责或已停用）。")
        return 0
    warn_h = float(settings.mp_renew_warn_hours)
    stale_h = float(settings.mp_renew_stale_hours)
    state = mp_renew.load_state()
    print(f"== 续期保活（{len(accts)} 个号）==")
    qr_used = 0
    for x in accts:
        prev_age = mp_renew.last_ok_age_h(x, state)
        res = mp_renew.renew(x, force_switch=bool(getattr(a, "force_switch", False)))
        print(f"  {'✓' if res.ok else '✗'} {x.label}: {res.text}")
        if prev_age is None:
            print("     上次续期成功: 无记录（本次是第一次）")
        else:
            print(f"     上次续期成功: {prev_age:.1f}h 前")
        perm = "切换续期可用" if res.permit else "无切换权限"
        age = (f"服务端登录 {res.last_login_age_h:.1f}h 前"
               if res.last_login_age_h is not None else "服务端登录时间未知")
        print(f"     {perm} · {age}" + (" · 本次已 switch" if res.switched else ""))
        for n in res.notes:
            print(f"     · {n}")
        # ★ 真续期判定（2026-10-27）：permit=0 时 keepalive 只证明"还能读"，
        #   不会延长服务端会话。按 last_login_time+4d 算剩余天数，到期前主动弹码。
        qr_enabled = (not getattr(a, "no_qr", False)) and settings.mp_renew_qr_enabled
        qr_needed = bool(getattr(a, "qr", False)) or mp_renew.needs_qr_renew(res)
        if qr_needed and qr_enabled and qr_used >= settings.mp_renew_qr_max_per_run:
            print(f"     → 本轮扫码名额已用完({settings.mp_renew_qr_max_per_run})，"
                  f"下轮继续；也可以单独跑 --account {x.id} --qr")
            qr_needed = False
        if qr_needed and qr_enabled:
            # --qr 是“我现在就在电脑前，立刻弹”，绕过 6h 冷却
            if getattr(a, "qr", False) or mp_renew.qr_due(x):
                qr_used += 1
                left = res.login_days_left
                print(("     → 按保守寿命估算剩余 %.1f 天，触发扫码续期..." % max(left, 0.0))
                      if left is not None else
                      "     → 服务端会话已失效/临近失效，触发扫码续期...")
                qres = mp_renew.qr_renew(
                    x, timeout=getattr(a, "qr_timeout", 0) or None,
                    popup=not getattr(a, "no_popup", False),
                    headless=not getattr(a, "qr_visible", False))
                print(f"       {'✓' if qres.ok else '✗'} {qres.text}")
                for n in qres.notes:
                    print(f"       · {n}")
                if qres.ok:
                    # qr_renew 已经把新 cookie 落库了，换成新对象并避免再次覆盖
                    res = qres
                    res.changed = False
                    x = mp_store.get(x.id) or x
            else:
                print("     → 距上次弹码不足冷却时间，本轮跳过扫码")
        # 只有"真正续上"才写 last_ok；keepalive 通但会话将死不能当成续期成功，
        # 否则看门狗会被假成功喂饱，永远不会告警。
        was_ok = res.ok
        if res.ok and mp_renew.needs_qr_renew(res):
            res.ok = False
            res.text = f"{res.text}（服务端会话未真正续期）"
        # ★ 不管最终 ok 与否都要落库：switch 成功后服务端已经作废旧 cookie，
        #   若因为紧接着的 home 请求超时就不保存，下轮会拿着已作废的会话去探测。
        if mp_renew.save_if_changed(x, res):
            print("     已更新存库的 cookie/token")
        if res.ok:
            mp_renew.mark_renew_ok(x, res.write_ok, res.text)
            state = mp_renew.load_state()
            if not res.write_ok:
                readonly.append(x.label)
            elif res.last_login_age_h is not None and res.last_login_age_h >= warn_h:
                # 服务端会话按登录时间 +4 天到期：登录时间久 = 真的快到期了。
                long_login.append(f"{x.label}({res.last_login_age_h / 24:.1f}天)")
        elif was_ok:
            # 还能读，但服务端会话没续上（permit=0 且本轮没扫码/扫码失败）
            pending.append(x.label)
            print("     → 会话仍可读，但未完成扫码续期；下轮会继续弹码")
        else:
            bad += 1
            failed.append(x.label)
            print(f"     → {mp_session.relogin_hint(x)}")
    if bad:
        print(f"\n  ⚠ {bad} 个号登录态失效，需重新扫码/导入(cookie 导入: mpimport)。")
        print("     其余号不受影响，已续期的号继续可用。")
    if pending:
        print(f"\n  ⚠ {len(pending)} 个号待扫码续期（会话仍可读，但服务端即将到期）: "
              f"{', '.join(pending)}")
        print("     可手动执行: python main.py mpkeepalive --account <id> --qr")
    if readonly:
        print(f"\n  ⚠ {len(readonly)} 个号只能读不能写: {', '.join(readonly)}")
        print("     这些号需要重新扫码(mplogin)或导入可写 cookie。")
    if long_login:
        print(f"\n  ℹ {len(long_login)} 个号已接近 4 天到期（登录时间较久）: "
              f"{', '.join(long_login)}")
        print("     到期前会自动弹二维码；扫码时勾选「免扫码切换」可转为全自动续期。")
    # ★ 看门狗：不管本次成功与否，只要“距上次成功续期”超过阈值就暴露出来。
    #   这样即使计划任务某天静默失败、没人看日志，也能在 4 天窗口耗尽前收到飞书。
    for x in accts:
        age = mp_renew.last_ok_age_h(x, state)
        if age is None or age >= stale_h:
            stale.append(f"{x.label}({(age if age is not None else -1):.0f}h)")
            stale_labels.append(x.label)
    if stale:
        print(f"\n  ⚠ 续期看门狗: {len(stale)} 个号超过 {stale_h:.0f}h 没有成功续期: "
              f"{', '.join(stale)}")

    # ★ 只读/失效/临期不是"跑完就算了": 通过飞书告警, 否则没人值守时一直静默。
    #   同一批号 12 小时内只提醒一次, 避免每 4 小时刷屏。
    labels = ([x.label for x in accts if not x.configured] + failed + readonly
              + pending + stale_labels)
    labels = sorted(set(labels))
    if labels:
        try:
            import json
            from pathlib import Path as _P

            p = _P(settings.db_path).parent / "mp_health_alert.json"
            now = time.time()
            try:
                prev = json.loads(p.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                prev = {}
            if not (prev.get("labels") == labels
                    and now - float(prev.get("ts") or 0) < 12 * 3600):
                from pipeline import burst

                text = ("【账号告警】以下公众号只能读/已失效/待扫码续期，需要处理：\n"
                        + "\n".join(f"- {x}" for x in labels)
                        + "\n命令: python main.py mpkeepalive")
                if stale:
                    text += (f"\n\n【续期看门狗】以下号超过 {stale_h:.0f}h 没有成功续期：\n"
                             + "\n".join(f"- {x}" for x in stale))
                burst._post_webhook(text)
                p.write_text(json.dumps({"labels": labels, "ts": now},
                                        ensure_ascii=False), encoding="utf-8")
        except Exception as e:  # noqa: BLE001 - 告警失败不影响保活
            print(f"  ! 账号告警发送失败: {e}")
    print("\n  机制: 服务端会话 = 登录时间 + 寿命（实测 54h~97h，keepalive 不延长）。")
    print("        策略按观测下限（MP_SESSION_FLOOR_DAYS）估算到期，宁可早提醒。")
    print("        ① permit=1：每 20h switchacct 一次，服务端重签会话；")
    print("        ② permit=0：到期前弹二维码，扫码后重新落库。")
    print("        扫码时在手机确认页勾选「免扫码切换」即可拿到 permit=1。")
    # ★ 退出码口径：只要不是“所有号都失败”，本轮就算跑成功（个别号失效已单独告警）。
    #   否则 Task Scheduler 会整轮标记失败，看门狗也分不清“任务没跑”还是“某个号掉了”。
    return 0 if bad < len(accts) else 1


def cmd_mprenew_report(a: argparse.Namespace) -> int:
    """续期流水复盘：成功率 / 观测寿命 / 每个号的下一步。

    这张表是"用数据调策略"的入口：有了它，`MP_SESSION_DAYS=4` 到底是保守还是
    乐观、switch 成功率高不高、扫码为什么失败，都能看到，而不是靠猜。
    """
    import datetime as _dt

    from publishers import mp_renew, mp_store

    days = int(getattr(a, "days", 14) or 14)
    only = int(getattr(a, "account", 0) or 0) or None
    stats = mp_renew.renew_stats(days=days, account_id=only)
    print(f"== 续期流水（最近 {days} 天）==")
    if not stats["total"]:
        print("  还没有流水。先跑一次: python main.py mpkeepalive")
        return 0
    print(f"  总尝试 {stats['total']} · 成功 {stats['ok']} · "
          f"死亡事件 {stats['deaths']}")
    lifes = stats["lifetimes_h"]
    if lifes:
        s = sorted(lifes)
        med = s[len(s) // 2]
        print(f"  观测寿命 {min(s):.1f}h ~ {max(s):.1f}h "
              f"（中位 {med:.1f}h，样本 {len(s)}）")
    print(f"  策略采用 {mp_renew.learned_session_days():.2f} 天"
          f"（MP_SESSION_FLOOR_DAYS 起，实测更短继续下调）")

    labels = {int(x.id or 0): x.label for x in mp_store.list_enabled()}
    for aid, st in stats["accounts"].items():
        label = st["label"] or labels.get(aid, f"#{aid}")
        print(f"\n  [{aid}] {label}")
        print(f"      尝试 {st['attempts']} · 成功 {st['ok']} · "
              f"switch {st['switched']} · 扫码 {st['qr_ok']}/{st['qr_attempts']} · "
              f"连续失败 {st['consecutive_fail']}")
        last = st["last"]
        ts = _dt.datetime.fromtimestamp(float(last["created_at"] or 0)).strftime("%m-%d %H:%M")
        flags = []
        try:
            if last["reason"]:
                flags.append(str(last["reason"]))
        except Exception:  # noqa: BLE001 - 老流水没有 reason 列
            pass
        if last["permit"]:
            flags.append("permit=1")
        if last["switched"]:
            flags.append("已switch")
        if last["ret"]:
            flags.append(f"ret={int(last['ret'])}")
        print(f"      最近 {ts} {last['action']} "
              f"{'✓' if last['ok'] else '✗'}"
              + (f" {' · '.join(flags)}" if flags else ""))
        # 退避行没有探测结果，把上一次真实结果单独打出来，避免误读成"号好好的"
        probe = st.get("last_probe")
        if str(last["reason"] or "") == "backoff" and probe is not None:
            pts = _dt.datetime.fromtimestamp(
                float(probe["created_at"] or 0)).strftime("%m-%d %H:%M")
            print(f"      上次真实探测 {pts} {probe['reason'] or 'ok'}"
                  f"（{str(probe['note'] or '')[:60]}）")
        # 退避行没探测过，days_left/age_h 为空；沿用上次真实探测的值，
        # 否则退避期间报告里"保守剩余"直接消失，看起来像号失联了
        src = (probe if str(last["reason"] or "") == "backoff"
               and probe is not None else last)
        left = src["days_left"]
        if left is not None:
            print(f"      保守剩余 {left:.1f} 天 · 登录 "
                  f"{(src['age_h'] or 0):.1f}h 前")
        if last["note"]:
            print(f"      说明: {str(last['note'])[:90]}")
        print(f"      → {mp_renew.next_action(st)}")

    missing = [f"  [{aid}] {lab}: 无流水" for aid, lab in labels.items()
               if aid not in stats["accounts"]]
    if missing:
        print("\n  未见流水:")
        print("\n".join(missing))
    return 0


def cmd_mpadopt(a: argparse.Namespace) -> int:
    """一次 permit=1 登录后，接管该登录上下文可见的所有公众号。

    用于"只允许扫一次/只给一次 cookie"的场景：如果扫码微信确实绑了多个公众号，
    `get_acct_list` 会列出多个；这里逐个 switch 并把每个号的 cookie 单独落库，
    之后每个号都能独立自动续期。只绑 1 个号时最多接管 1 个，代码无法变出第二个。
    """
    from publishers import mp_renew, mp_store

    acct = mp_store.get(int(getattr(a, "account", 0) or 0))
    if acct is None:
        print("  ✗ 请用 --account <id> 指定一个已登录、且 permit=1 的入口号")
        print("    先用 python main.py mpls --probe 查看 permit 与绑定数量")
        return 1
    print(f"== 接管可见公众号：{acct.label} (id={acct.id}, bizuin={acct.bizuin}) ==")
    ok, rows, err = mp_renew.adopt_visible_accounts(
        acct, dry_run=not getattr(a, "apply", False))
    if not ok:
        print(f"  ✗ {err}")
        print("  → 本次没有接管任何号。只允许扫一次时，请换绑定≥2个账号的微信重扫，")
        print("    并在手机确认页勾选「免扫码切换」。")
        return 2
    for r in rows:
        mark = "✓" if r.ok else "✗"
        print(f"  {mark} {r.nickname or r.username or r.bizuin} "
              f"(bizuin={r.bizuin or '-'}, id={r.saved_id or '-'}) · {r.verify}")
    if not getattr(a, "apply", False):
        print("\n  以上只是可见列表（dry-run，未写库）。确认后加 --apply 执行 switch+落库。")
        return 0
    good = sum(1 for r in rows if r.ok)
    print(f"\n  已接管 {good}/{len(rows)} 个号。建议下一步: python main.py mprenew-report")
    if good < len(rows):
        print("  ⚠ 未通过的号未被接管；跨号 switch 后旧会话可能失效，这是实验性限制。")
    return 0 if good == len(rows) else 1


def cmd_mprefresh_profile(a: argparse.Namespace) -> int:
    """给账号重新生成一套浏览器身份（UA/屏幕/噪声/代理）。

    ★ 指纹刷新后旧登录会话的 fingerprint 不再匹配，必须重新扫码（mplogin）
      才能拿到新指纹；这里会清空 fingerprint，避免 renew 用旧值硬 switch。
    """
    import json as _json
    import time as _time

    from publishers import mp_session, mp_store

    acct = mp_store.get(int(getattr(a, "account", 0) or 0))
    if acct is None:
        print("  ✗ 请用 --account <id> 指定账号")
        return 1
    seed = f"{acct.bizuin or acct.name}-{int(_time.time())}"
    group = getattr(a, "group", "") or acct.proxy_group
    prof = mp_session.browser_profile(seed, group)
    if getattr(a, "ua", ""):
        prof["ua"] = a.ua
    if getattr(a, "proxy", ""):
        prof["proxy"] = a.proxy
    print(f"== 刷新身份：{acct.label} (id={acct.id}) ==")
    print(f"  旧 UA: {(acct.ua or '(全局)')[:80]}")
    print(f"  新 UA: {prof['ua'][:80]}")
    print(f"  新屏幕: {prof['viewport']['width']}x{prof['viewport']['height']} "
          f"DPR={prof['device_scale_factor']:g} · 代理={'有' if prof.get('proxy') else '本机'}")
    print(f"  硬件: CPU={prof['hardware_concurrency']}核 / 内存={prof['device_memory']}GB "
          f"/ GPU={prof['webgl_renderer'][:48]}")
    if not getattr(a, "apply", False):
        print("  （dry-run，未写库；确认后加 --apply）")
        return 0
    acct.ua = prof["ua"]
    acct.proxy = prof.get("proxy", "")
    acct.proxy_group = group
    acct.browser_profile = _json.dumps(prof, ensure_ascii=False)
    acct.fingerprint = ""   # 强制重登捕获新指纹
    acct.note = "profile-refreshed"
    mp_store.save(acct)
    print("  ✓ 已保存新身份；旧的登录指纹已清空。")
    print(f"  → 现在必须重新扫码：python main.py mplogin --account {acct.id} --require-permit")
    return 0


def _mask_proxy(url: str) -> str:
    """日志/CLI 里脱敏代理 URL（不打印账号密码）。"""
    if not url:
        return ""
    try:
        from urllib.parse import urlparse
        u = urlparse(url)
        host = u.hostname or ""
        port = f":{u.port}" if u.port else ""
        if u.username:
            return f"{u.scheme}://{u.username[:4]}***@{host}{port}"
        return f"{u.scheme}://{host}{port}" if u.scheme else host
    except Exception:  # noqa: BLE001
        return url[:32] + "…"


def cmd_mpproxy(a: argparse.Namespace) -> int:
    """代理池：list/add/check/assign/delete（每号固定出口，带健康/延迟/exit IP）。"""
    from core import db

    action = getattr(a, "action", "list") or "list"
    if action == "import":
        from core import proxy_pool

        path = (getattr(a, "file", "") or "").strip()
        if not path:
            print("  ✗ 缺 --file（每行 url 或 标签,url,分组[,到期日]）")
            return 1
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"  ✗ 读取失败: {exc}")
            return 1
        res = proxy_pool.import_text(text, getattr(a, "group", "") or "")
        print(f"  ✓ 新增 {res.created} · 更新 {res.updated} · 跳过 {res.skipped}")
        for err in res.errors[:10]:
            print(f"  ✗ {err}")
        return 0 if (res.created + res.updated) or not res.errors else 1

    if action == "add":
        url = (getattr(a, "url", "") or "").strip()
        label = (getattr(a, "label", "") or "").strip()
        if not url or "://" not in url:
            print("  ✗ --url 需要 socks5://user:pass@host:port 或 http://...")
            return 1
        pid = db.add_proxy(label or _mask_proxy(url), url,
                           getattr(a, "note", "") or "",
                           getattr(a, "group", "") or "",
                           getattr(a, "expires", "") or "")
        print(f"  ✓ 代理已保存 id={pid} · {label or '-'} · "
              f"组={getattr(a, 'group', '') or '-'} · {_mask_proxy(url)}"
              + (f" · 到期 {a.expires}" if getattr(a, "expires", "") else ""))
        return 0
    if action == "delete":
        pid = int(getattr(a, "id", 0) or 0)
        if not pid:
            print("  ✗ 缺 --id")
            return 1
        print(f"  {'✓ 已删除' if db.delete_proxy(pid) else '✗ 不存在'} id={pid}")
        return 0
    if action == "assign":
        from publishers import mp_store
        acct = mp_store.get(int(getattr(a, "account", 0) or 0))
        if acct is None:
            print("  ✗ 缺 --account <id>")
            return 1
        pid = int(getattr(a, "proxy_id", 0) or 0)
        if pid == 0:
            acct.proxy = ""
            mp_store.save(acct)
            print(f"  ✓ {acct.label}: 已清空代理（本机 IP）")
            return 0
        row = next((r for r in db.list_proxies() if int(r["id"]) == pid), None)
        if row is None:
            print(f"  ✗ 代理 id={pid} 不存在")
            return 1
        acct.proxy = str(row["url"])
        acct.proxy_group = str(row["group_name"] or "")
        mp_store.save(acct)
        print(f"  ✓ {acct.label}: 绑定代理 id={pid} {_mask_proxy(acct.proxy)} "
              f"组={acct.proxy_group or '-'}")
        print("  ⚠ 当前已登录会话的 IP/指纹不会变；建议重新扫码登录后生效。")
        return 0
    if action == "check":
        import time as _time

        import requests as _rq
        rows = [r for r in db.list_proxies()
                if not getattr(a, "id", 0) or int(r["id"]) == int(a.id)]
        if not rows:
            print("  没有代理；先 mpproxy add --label 上海 --url socks5://...")
            return 0
        bad = 0
        for r in rows:
            url = str(r["url"])
            t0 = _time.time()
            status, ip, err = "failed", "", ""
            try:
                _rq.get("https://mp.weixin.qq.com/",
                        proxies={"http": url, "https": url}, timeout=12)
                lat = int((_time.time() - t0) * 1000)
                status = "healthy" if lat <= 500 else "slow"
                for iu in ("https://api.ipify.org?format=json",
                           "https://ifconfig.me/ip"):
                    try:
                        resp = _rq.get(iu, proxies={"http": url, "https": url},
                                       timeout=10)
                        txt = resp.text.strip()
                        ip = (resp.json().get("ip", "") if "json" in iu
                              else txt)[:64]
                        if ip:
                            break
                    except Exception:  # noqa: BLE001
                        continue
            except Exception as e:  # noqa: BLE001
                lat, err = 0, f"{type(e).__name__}: {e}"
            db.update_proxy_check(int(r["id"]), status, lat, ip)
            mark = {"healthy": "✓", "slow": "⚠", "failed": "✗"}.get(status, "?")
            print(f"  {mark} id={r['id']} {r['label'] or '-':12} "
                  f"组={r['group_name'] or '-':8} "
                  f"{_mask_proxy(url):40} {status:8} {lat:5}ms exit={ip or '-'}"
                  + (f"  {err[:60]}" if err else ""))
            if status == "failed":
                bad += 1
        print(f"\n  共 {len(rows)} 个，失败 {bad} 个。healthy 优先被分配。")
        return 0

    # list
    rows = db.list_proxies()
    if not rows:
        print("  代理池为空。示例: python main.py mpproxy add --label 上海 --url socks5://u:p@host:port")
        return 0
    print(f"== 代理池（{len(rows)} 个）==")
    for r in rows:
        mark = {"healthy": "✓", "slow": "⚠", "failed": "✗"}.get(
            r["status"] or "", "?")
        print(f"  {mark} id={r['id']} {r['label'] or '-':12} "
              f"组={r['group_name'] or '-':8} "
              f"{_mask_proxy(str(r['url'])):40} {r['status'] or 'unknown':8} "
              f"{int(r['latency_ms'] or 0):5}ms exit={r['exit_ip'] or '-'} "
              f"enabled={int(r['enabled'])}")
    return 0


def cmd_mpidentity(a: argparse.Namespace) -> int:
    """账号身份体检：指纹/UA/代理/屏幕是否齐全，代理是否失败。"""
    import json as _json

    from core import db
    from publishers import mp_store

    proxies = {str(r["url"]): r for r in db.list_proxies()}
    accts = mp_store.list_enabled()
    bad = 0
    print(f"== 账号身份体检（{len(accts)} 个号）==")
    for x in accts:
        prof = {}
        try:
            prof = _json.loads(x.browser_profile or "{}")
        except Exception:  # noqa: BLE001
            prof = {}
        issues = []
        if not x.fingerprint:
            issues.append("无指纹")
        if not x.ua:
            issues.append("无UA")
        if not x.proxy:
            issues.append("无代理(本机IP)")
        else:
            pr = proxies.get(str(x.proxy))
            if pr is not None and (pr["status"] or "") in ("failed", "slow"):
                issues.append(f"代理{pr['status']}")
        vp = prof.get("viewport") or {}
        ua_short = ("Chrome/" + x.ua.split("Chrome/")[-1].split(" ")[0]
                    if x.ua and "Chrome/" in x.ua else (x.ua[:40] or "全局"))
        print(f"  [{x.id}] {x.label}: UA={ua_short} "
              f"指纹={'有' if x.fingerprint else '无'} "
              f"代理={_mask_proxy(x.proxy) or '本机'} "
              f"组={x.proxy_group or '-'} "
              f"屏幕={vp.get('width', '?')}x{vp.get('height', '?')} "
              f"DPR={prof.get('device_scale_factor', '?')}")
        if issues:
            bad += 1
            print(f"      ⚠ {' / '.join(issues)}")

    # 出口隔离体检：把"哪些号在使用本机 IP"集中列一次，并说明当前闸门档位。
    from pipeline import egress
    locals_ = egress.local_ip_accounts(accts)
    mode = getattr(settings, "egress_guard", "warn")
    print(f"\n== 出口隔离（EGRESS_GUARD={mode}）==")
    if len(locals_) >= 2:
        print(f"  ⚠ {len(locals_)} 个在用号共用本机 IP: "
              f"{'/'.join(str(i) for i in locals_)}")
        if mode == "block":
            print("  → 当前为 block，这些号会被拒绝出稿；给它们分配代理后解除。")
        else:
            print("  → 想强制隔离: 设 EGRESS_GUARD=block，或给这些号分配代理。")
    elif locals_:
        print(f"  1 个在用号使用本机 IP（号{locals_[0]}），单号不触发隔离。")
    else:
        print("  所有在用号都已绑定独立代理。")
    return 0 if bad == 0 else 1


def _title_from_db(html_path) -> dict:
    """从 rewrite_tasks 按 html_path 反查真标题/摘要/作者。

    ★ 为什么必须查库: outputs/ 里的成稿 HTML 是**片段**(从 <section> 开始),
      既没有 <title> 也没有 <h1>。早期版本从 HTML 里抠标题, 抠不到就退到文件名,
      结果建草稿的标题变成 `v1_2542_1792544803`。真标题只在库里。
    """
    out = {"title": "", "digest": "", "author": ""}
    # ★ 查询收敛到 `db.task_by_html_path`: 这里原来是第三份"按路径找行 + 文件名兜底",
    #   而且兜底用的是 Path.name —— 传字符串进来会直接抛异常被 except 吞掉,
    #   结果是标题凭空变空(表现为草稿标题退化成 v1_xxx)。统一走 db 那份, 两种入参都认。
    row = db.task_by_html_path(html_path)
    if row is not None:
        out["title"] = row["new_title"] or ""
        out["digest"] = row["digest"] or ""
        out["author"] = row["src_author"] or ""
    return out


def _draft_row(html_path):
    """按 html_path 找到对应的 rewrite_tasks 行 (id, draft_media_id, pushed_accounts)。

    路径存的是绝对路径, 但用户可能用相对路径或不同盘符/分隔符, 所以再按文件名兜底匹配。
    入参既可能是 Path 也可能是 str(不能直接 .name)。

    ★ 查询已收敛到 `db.task_by_html_path` —— 原先这里自己开 sqlite 连接、
      自己写 LIKE 兜底, 和 db 里那份是两份一模一样的逻辑, 改一处必漏另一处。
    """
    row = db.task_by_html_path(html_path)
    if row is None:
        return None
    return (row["id"], row["draft_media_id"], row["pushed_accounts"])


def _parse_pushed(raw: str) -> dict[int, str]:
    """把 pushed_accounts 解析成 {号id: 草稿id}。

    实现已收敛到 `core.db.parse_pushed` —— 这里保留同名壳子是为了调用点不用改。
    ★ 库里同时存在 "1" 和 "1:100000051" 两种写法(历史遗留), 解析必须都认,
      否则带冒号的那条等于"没投过", 防重复会漏。
    """
    return db.parse_pushed(raw)


def _prior_draft(html_path, account_id: int = 0) -> str:
    """**这个号**是否已经建过这篇的草稿(有则返回草稿 id)。

    ★ 必须按号判断: 早期只按 html 判断, 结果同一篇投给第二个号会被
      "已建过草稿"误拦 —— 而做号矩阵时"一篇多号"恰恰是正常需求。
    """
    row = _draft_row(html_path)
    if row is None:
        return ""
    pushed = _parse_pushed(row[2])
    if account_id:
        return pushed.get(int(account_id), "")
    # 没指定号时退回旧行为(任一号建过就算建过)
    return row[1] or ""


def _record_draft_id(html_path, media_id: str, acct) -> None:
    """把刚建好的草稿 id 回写到 rewrite_tasks, 并记下投给了哪个号。

    为什么要记: ① 同一篇重复投会占满草稿箱, 有了 id 可以先查再投;
              ② 多号矩阵里同一个 html 会投到多个号, pushed_accounts 是去重的唯一依据
                 (draft_media_id 只留最后一次, 一格放不下多个号)。

    ★ 写入已收敛到 `db.mark_pushed` —— 原先这里自己拼 pushed_accounts,
      和 CLI/Web/mpscan 各一套, 结果库里同时存在 "1" 与 "1:100000051" 两种写法
      (见 core/db.parse_pushed)。这里只负责"按路径找到是哪一行", 拼接只留一处。
      顺带由 mark_pushed 置 status='drafted' 且写回真实 account_id。
    """
    row = _draft_row(html_path)
    if row is None:
        return
    try:
        db.mark_pushed(int(row[0]), int(getattr(acct, "id", 0) or 0), str(media_id))
    except Exception:
        pass


def cmd_mpdraft(a: argparse.Namespace) -> int:
    """把一篇 HTML 存进草稿箱。**只建草稿，绝不群发。**"""
    from pathlib import Path

    from publishers import mp_store
    html_path = Path(a.html)
    if not html_path.exists():
        print(f"  ✗ 文件不存在: {html_path}")
        return 1
    html = html_path.read_text(encoding="utf-8")

    # ★ 别把局部变量叫 `db` —— 那会遮蔽 `core.db` 模块, 后面任何 db.xxx
    #   (task_by_html_path / my_links_of / mark_pushed) 都会炸在 dict 上。
    meta = _title_from_db(html_path)
    title = a.title or meta["title"]
    digest = a.digest or meta["digest"]
    author = a.author or meta["author"]
    if not title:
        # HTML 里偶尔带 <title>/<h1>(手工稿会有), 再退到目录名, 最后才是文件名
        import re
        m = (re.search(r"<title>(.*?)</title>", html, re.S)
             or re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S))
        if m:
            title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
    if not title:
        # outputs/<标题>/v1_xxx.html —— 目录名就是标题
        parent = html_path.parent.name
        title = parent if parent and parent != "outputs" else html_path.stem
    if not digest:
        import re
        txt = re.sub(r"<[^>]+>", " ", html)
        txt = re.sub(r"\s+", " ", txt).strip()
        digest = txt[:110]

    acct = mp_store.get(a.account) if a.account else mp_store.default()
    if acct is None:
        print("  ✗ 还没登录任何号。先执行: python main.py mplogin --name 号A")
        return 1

    # 防重复投: 只看"这个号"建过没有 —— 多号矩阵里一篇投多号是正常需求, 不能全局拦
    prev = _prior_draft(html_path, acct.id)
    if prev and not getattr(a, "force", False):
        row = _draft_row(html_path)
        others = [a_ for a_ in _parse_pushed(row[2] if row else "") if a_ != acct.id]
        print(f"  这篇已经投过号「{acct.label}」了: appmsgid={prev}")
        if others:
            print(f"  （另外还投过号 id: {','.join(map(str, sorted(others)))}）")
        print("  确需再建一份: 加 --force")
        return 0

    print("== 建草稿（只建草稿，不群发）==")
    print(f"  目标号: {acct.label}")
    print(f"  标题  : {title}" + ("" if meta["title"] else "   (库里没查到, 用目录名)"))
    print(f"  摘要  : {digest[:40]}{'…' if len(digest) > 40 else ''} ({len(digest)} 字)")
    print(f"  作者  : {author or '(空)'}")
    print(f"  正文  : {len(html)} 字符")
    if len(title) > 64:
        print(f"  ✗ 标题 {len(title)} 字超过微信 64 字上限, 先改标题再投")
        return 1

    # ★ 必须走 dispatch, 不能直连 mp_draft.create_draft —— 直连会绕过三样东西:
    #   ① **链接审计**(最要命: 稿里混进别人的网盘链也照样投进草稿箱, 而链接是
    #      唯一变现入口, 四道闸门里这一道绝不能被绕过);
    #   ② 账号归一(account_id=0 → 默认号真实 id); ③ 防重复投的单一口径。
    #   手工投单篇是最容易漏闸的场景, 所以它必须和其他入口同一条路。
    from pipeline import cover_pick
    from publishers import dispatch

    trow = db.task_by_html_path(html_path)
    try:
        res = dispatch.push_draft(
            title=title, html=html, digest=digest, author=author,
            # ★ 有库记录就用出稿时定下的封面；没有就按标题现生成（必对得上）。
            cover=(cover_pick.cover_for_task(trow).url if trow
                   else cover_pick.make_cover_file(title, digest)),
            my_links=db.my_links_of(trow) if trow else None,
            account_id=a.account or 0,
            source=str(html_path),
            force=bool(getattr(a, "force", False)),
        )
    except Exception as e:  # noqa: BLE001 - 链接审计/无可用路线都靠这里挡住
        print(f"\n  ✗ 拒绝投放: {e}")
        return 1
    if res.media_id:
        print(f"\n  ✓ 草稿已创建: appmsgid={res.media_id}  [{res.account_name}]")
        # 回写草稿 id, 免得同一篇重复投; 也方便以后按 id 精确定位/删除。
        # ★ 用**真实投放号**登记(account_id=0 已被 dispatch 归一, 这里拿到的是真号)
        _record_draft_id(html_path, res.media_id,
                         mp_store.get(res.account_id) or acct)
        print("    去公众号后台草稿箱看一眼确认, 然后再决定发不发。")
        return 0
    print("\n  ✗ 失败(未拿到草稿 id)")
    return 1


def cmd_trend(a: argparse.Namespace) -> int:
    """趋势观测: 登记预测 → 隔一段时间采样 → 验证分数是否真的预测热度。

    ★ 观测的是**扩散**(同资源又被多少号、多少篇文章发), 不是阅读数 ——
      阅读数拿不到(三条路都断, 见 pipeline/trend.py 顶部)。
    """
    from pipeline import trend

    act = getattr(a, "trend_action", "report")
    if act == "reg":
        ids = trend.register(limit=a.limit, min_score=a.min_score,
                             account_id=getattr(a, "account", 0) or 0)
        print(f"已登记 {len(ids)} 条预测（基线是当前扩散状态）")
        if ids and len(ids) > 12:
            print("  前 12 条: " + ", ".join(f"#{i}" for i in ids[:12]))
        return 0
    if act == "ours":
        ids = trend.register_ours(limit=a.limit, days=getattr(a, "days", 30) or 30)
        print(f"已从 rewrite_tasks 登记自有稿 {len(ids)} 条（基线是当前扩散状态）")
        return 0
    if act == "sample":
        n = trend.sample()
        print(f"采样完成 {n} 条。攒够 1 天再跑 trend report 才有意义。")
        return 0
    if act == "list":
        rows = trend.listing(limit=a.limit)
        if not rows:
            print("台账是空的。先跑: python main.py trend reg --limit 20")
            return 0
        print(f"== 趋势观测台账（{len(rows)} 条）==")
        print(f"  {'ID':<6} {'档':<3} {'分数':>5} {'样本':>4} {'累计文章':>7} "
              f"{'号数':>4} {'闲鱼':>4}  标题")
        for r in rows:
            print(f"  {r['article_id']:<6} {r['band'] or '-':<3} "
                  f"{r['score']:>5.1f} {r['samples']:>4} {r['base_posts']:>7} "
                  f"{r['base_authors']:>4} {r['base_xianyu']:>4}  "
                  f"{(r['title'] or '')[:30]}")
        return 0
    # report
    rep = trend.report(min_hours=getattr(a, "min_hours", 6.0))
    print(rep.text())
    return 0


def _vw(s: str, w: int) -> str:
    """按视觉宽度补空格(中文算 2)。控制台表格对齐用, 别拿 ljust 直接怼中文。"""
    n = sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)
    return s + " " * max(0, w - n)


def cmd_douyin(a: argparse.Namespace) -> int:
    """抖音热转素材 —— 转发多的可以直接写成公众号草稿。

    ★ 为什么接这个源: 公众号侧阅读数拿不到(三条路全断), 而抖音的 share_count
      是**真实、可直接比较**的热度。实测 748 条线索里 693 条有转发数(最高 9.4 万),
      439 条带我方盘链, 且和公众号候选池是同一批资源在传。
    ★ 这类素材**没有原文**, 只能写资源导购, 不许编视频内容(提示词里已声明)。
    """
    from sources import douyin_source as dy

    st = dy.stats()
    if not st.get("ok"):
        print(f"  ✗ 读不到抖音素材: {st.get('error')}")
        return 1
    print("== 抖音素材源 ==")
    print(f"  线索 {st['total']} 条 · 有转发数 {st['with_shares']} · "
          f"带我方链 {st['with_our_url']} · 最新 {st['latest']}")

    if a.run:
        from pipeline import runner

        ts = runner.batch_douyin(min_shares=a.min_shares, days=a.days, limit=a.run,
                                 variants=a.variants, style=a.style,
                                 push=a.push, account_id=a.account or 0)
        arts = len({t.article_id for t in ts})
        print(f"\n== 出稿 {arts} 篇 / {len(ts)} 版 ==")
        for t in ts:
            print(f"  #{t.article_id} v{t.variant_no} 原创{t.orig_score}/{t.orig_level} "
                  f"{t.word_count}字 {t.image_count}图  {t.new_title or t.src_title}")
        return 0 if ts else 1

    from core import db

    done = db.processed_ids()
    cds = dy.list_candidates(min_shares=a.min_shares, days=a.days,
                             limit=a.limit, exclude_ids=done)
    if not cds:
        print("\n  没有符合条件的候选(转发不达标 / 没我方链 / 都写过了)")
        return 0
    print(f"\n  {'转发':>7} {'状态':4} 标题")
    for c in cds:
        flag = "已写" if c.article_id in done else "新"
        print(f"  {c.repost:7d} {flag:4} {c.title[:52]}")
    print(f"\n共 {len(cds)} 条。出稿: python main.py douyin --run 3")
    print("★ 这类素材没有原文, 走扩写模式; 提示词已禁止编造视频内容。")
    return 0


def cmd_heat(a: argparse.Namespace) -> int:
    """热度窗口: 现在发还能不能吃到起势期。

    ★ 观测的是**扩散节奏**(首发多久了 / 已被多少篇发过 / 近48h还在涨吗),
      不是阅读数 —— 阅读数拿不到(见 pipeline/heat.py 顶部)。
    """
    from pipeline import heat
    from sources import demand
    from sources.redian_source import list_candidates

    cds = list_candidates(days=getattr(a, "days", 7), only_swapped=True,
                          limit=getattr(a, "limit", 30), dedupe_title=True)
    if not cds:
        print("没有候选。先跑 python main.py source 看数据源接通情况。")
        return 0

    xm: dict[str, int] = {}
    for c in cds:
        if c.res_key and c.res_key not in xm:
            try:
                xm[c.res_key] = demand.demand_score(c.title, days=14).paid_n
            except Exception:  # noqa: BLE001
                xm[c.res_key] = 0

    hs = heat.rank([c.res_key for c in cds if c.res_key], xianyu_map=xm)
    tmap = {c.res_key: c for c in cds}
    if not hs:
        print("候选里没有可用资源键, 算不出热度窗口。")
        return 0

    ok = hs[0].data_ok
    deg = hs[0].conf > 0
    print(f"== 热度窗口（{len(hs)} 条候选）==")
    if not ok and deg:
        print("  ⚠ 采集塌方(降级参考): 近 48h 全库新文章不到常规的两成。")
        print("    带 * 的结论方向可信(哪个资源在被密集发), 但绝对值不可信;")
        print("    采集恢复后需复核。见 `python main.py trend` 的闭环验证。\n")
    elif not ok:
        print("  ⚠ 采集不足: 近 48h 全库样本太少, 这项暂时不参与决策。")
        print("    先把 redian 采集恢复正常, 这个口径才有意义。\n")
    print(f"  {'分':>5} {'结论':<10} {'阶段':6} {'天':>5} {'篇':>3} {'号':>3} "
          f"{'48h':>3} {'加速':>5} {'余窗':>5} {'闲鱼':>4}  标题")
    for h in hs:
        c = tmap.get(h.res_key)
        vd = heat.verdict(h.score, h.data_ok, h.conf)
        print(f"  {h.score:5.1f} {_vw(vd, 10)} {h.stage:6} "
              f"{h.age_days:5.1f} {h.posts:3d} {h.authors:3d} {h.recent48:3d} "
              f"{h.accel:5.2f} {h.remaining:5.0%} {h.xianyu:4d}  "
              f"{(c.title if c else '')[:30]}")
    print("\n口径: 窗口分 = 剩余窗口 × 加速分档 × 拥挤度折扣 × 需求系数（见 pipeline/heat.py）")
    return 0


def _norm_title(s: str) -> str:
    """标题归一化, 只用于"这条草稿是不是我们出的那篇"的比对。

    去掉: 首尾空白、测试标记、全角空格、各种引号差异。
    ★ 不做模糊匹配 —— 宁可漏登记, 不能把不相干的稿子标成"已投过",
      那会凭空让一篇还没投的稿子被永久挡住。
    """
    t = (s or "").strip()
    t = t.replace("【测试勿发】", "").replace("\u3000", " ").strip()
    for ch in "“”‘’\"'":
        t = t.replace(ch, "")
    return " ".join(t.split())


def cmd_mpscan(a: argparse.Namespace) -> int:
    """扫草稿箱, 把**后台已有但我们库里没记**的稿子登记回 pushed_accounts。

    ★ 为什么需要: 只有走本项目代码建的草稿才会写 `pushed_accounts`。
      你在公众号后台手工建的草稿, 系统里查不到 —— 于是"这篇已经投过 2 号"
      这个事实不存在, 防重复对它们完全失效, 同一篇会被再投一遍。
      号B 后台实测 132 篇, 绝大多数是历史手工稿。

    默认只**报告**, 加 --apply 才写库。比对用标题精确归一匹配, 不做模糊匹配。
    """
    import json as _json

    from publishers import mp_draft, mp_store

    if a.account:
        accts = [mp_store.get(a.account)]
    else:
        accts = [m for m in mp_store.list_enabled() if m.configured]
    accts = [x for x in accts if x is not None]
    if not accts:
        print("  ✗ 没有可用的号, 先 python main.py mplogin")
        return 1

    # 库里所有"还没投过任何号"的成稿 —— 只有它们才可能被回填
    with db.session() as c:
        rows = c.execute(
            "SELECT id, article_id, variant_no, new_title, src_title, "
            "pushed_accounts, draft_media_id, html_path, status "
            "FROM rewrite_tasks WHERE html_path IS NOT NULL AND html_path<>''"
        ).fetchall()
    by_title: dict[str, list] = {}
    for r in rows:
        for t in (r["new_title"], r["src_title"]):
            k = _norm_title(t)
            if k:
                by_title.setdefault(k, []).append(r)

    total_new = total_seen = 0
    for acct in accts:
        r = mp_draft.list_all_drafts(acct)
        if not r.ok and not r.media_id:
            print(f"  ✗ {acct.label}: {r.step} {r.error}")
            continue
        drafts = _json.loads(r.media_id or "[]")
        print(f"== {acct.label}：后台 {len(drafts)} 篇草稿"
              + ("" if r.ok else f"（读取中断: {r.step} {r.error}）") + " ==")

        hit_rows: dict[int, str] = {}
        for d in drafts:
            k = _norm_title(d["title"])
            for row in by_title.get(k, []):
                # 同名多版时取第一条(同标题的版本本来就该视为"这篇投过了")
                hit_rows.setdefault(int(row["id"]), d["appmsgid"])
        total_seen += len(drafts)

        new_rows = []
        for rid, amsid in hit_rows.items():
            row = next(x for x in rows if int(x["id"]) == rid)
            got = db.parse_pushed(row["pushed_accounts"])
            if int(acct.id) in got:
                continue
            new_rows.append((row, amsid, got))
        total_new += len(new_rows)

        print(f"  命中我方成稿 {len(hit_rows)} 篇，其中 {len(new_rows)} 篇没登记到本号")
        for row, amsid, got in new_rows[:a.limit]:
            print(f"    + #{row['article_id']}v{row['variant_no']} "
                  f"草稿 {amsid}  {_vw(_norm_title(row['new_title'] or row['src_title']), 30)}"
                  f"  原有登记: {row['pushed_accounts'] or '(空)'}")
        if len(new_rows) > a.limit:
            print(f"    ... 另有 {len(new_rows) - a.limit} 篇(用 --limit 看更多)")

        if a.apply and new_rows:
            for row, amsid, got in new_rows:
                # 回填走统一入口: 拼接格式只留一份, 不会再出现两种写法并存。
                # status 由 mark_pushed 置 drafted(后台确实有这篇);
                # 唯一要保的是 failed —— 失败原因可能另有其事, 不该被顺手洗白。
                was_failed = (row["status"] or "") == "failed"
                db.mark_pushed(row["id"], int(acct.id), amsid)
                if was_failed:
                    with db.session() as c:
                        c.execute("UPDATE rewrite_tasks SET status='failed' WHERE id=?",
                                  (int(row["id"]),))
            print(f"  ✓ 已写库 {len(new_rows)} 条")

    print(f"\n共扫 {total_seen} 篇后台草稿，需回填 {total_new} 条")
    if not a.apply and total_new:
        print("  这次只报告没写库。确认无误后加 --apply 真正登记")
    return 0


def cmd_acctbackfill(a: argparse.Namespace) -> int:
    """把 account_id=0(影子号)的历史任务回填成默认 mp 号的真实 id。

    ★ 为什么需要: `cron`/`decide --apply` 的 `--account` 默认值是 0, 而 0 不是
      任何真实号的 id —— 于是 2026-10-22 上 5 号矩阵之前产出的任务全部记在
      account_id=0 上。这些稿子一篇都没投过(pushed_accounts 为空), 但按号统计
      口径(进度/配额/养号节奏/自有标题)下, 号 1-5 看不到它们, 等于每个号都少了
      一本账。回填 = 把"没指定号"的历史形态归到默认号名下。

    ★ 不动已投记录: pushed_accounts 非空的任务号 id 本来就是对的(1/2),
      它们不参与回填。默认只报告, 加 --apply 才写库。
    """
    from publishers import mp_store

    d = mp_store.default()
    if d is None or not d.configured:
        print("  ✗ 没有可用的默认 mp 号, 先 python main.py mplogin")
        return 1
    with db.session() as c:
        rows = c.execute(
            "SELECT id, article_id, variant_no, status, pushed_accounts, "
            "new_title, src_title FROM rewrite_tasks "
            "WHERE COALESCE(account_id,0)=0"
        ).fetchall()
    fillable = [r for r in rows if not (r["pushed_accounts"] or "").strip()]
    skipped = len(rows) - len(fillable)
    print(f"== account_id=0 的任务: {len(rows)} 条 ==")
    print(f"  可回填(未投过任何号): {len(fillable)} 条 → 默认号 id={d.id}({d.name})")
    if skipped:
        print(f"  跳过 {skipped} 条(已有 pushed_accounts, 号 id 本来就对, 不动)")
    for r in fillable[:a.limit]:
        print(f"    #{r['article_id']}v{r['variant_no']} [{r['status']}] "
              f"{_vw(r['new_title'] or r['src_title'] or '', 40)}")
    if len(fillable) > a.limit:
        print(f"    ... 另有 {len(fillable) - a.limit} 条(用 --limit 看更多)")
    if a.apply and fillable:
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET account_id=? "
                      "WHERE COALESCE(account_id,0)=0 "
                      "AND (pushed_accounts IS NULL OR pushed_accounts='')",
                      (int(d.id),))
            c.commit()
        print(f"  ✓ 已写库 {len(fillable)} 条 → account_id={d.id}")
    elif fillable:
        print("  这次只报告没写库。确认无误后加 --apply 真正回填")
    return 0


def cmd_mplist(a: argparse.Namespace) -> int:
    """列出草稿箱前几条, 确认稿子真进去了。"""
    import json as _json

    from publishers import mp_draft, mp_store
    acct = mp_store.get(a.account) if a.account else mp_store.default()
    if acct is None:
        print("  ✗ 还没登录任何号")
        return 1
    r = mp_draft.list_drafts(acct, count=getattr(a, "count", 10))
    if not r.ok:
        print(f"  ✗ {r.step}: {r.error}")
        if r.hint:
            print(f"    → {r.hint}")
        return 1
    items = _json.loads(r.media_id)
    print(f"== 草稿箱（{acct.label}，前 {len(items)} 条）==")
    for it in items:
        print(f"  {it['appmsgid']:>12}  {it['title'][:44]}")
    return 0


def cmd_mpdel(a: argparse.Namespace) -> int:
    from publishers import mp_draft, mp_store
    acct = mp_store.get(a.account) if a.account else mp_store.default()
    if acct is None:
        print("  ✗ 还没登录任何号")
        return 1
    if not a.media_id:
        print("  ✗ 需要 --media-id")
        return 1
    r = mp_draft.delete_draft(acct, a.media_id)
    print(f"  {'✓' if r.ok else '✗'} 删除 {a.media_id}: {r.error or '成功'}")
    return 0 if r.ok else 1


def build_parser() -> argparse.ArgumentParser:
    """构建命令行解析器。

    ★ 从 main() 里抽出来, 是为了让测试能直接检查"命令有没有挂上 handler、
      参数有没有丢" —— 29 个命令全挤在一个函数里, 漏一行 set_defaults
      就会在运行时炸 AttributeError, 而以前没有任何测试能提前发现。
    """
    ap = argparse.ArgumentParser(description="公众号选题二创流水线")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="列出候选")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--keyword", default="")
    p.add_argument("--all", action="store_true", help="包含未换链的")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("run", help="洗稿出稿")
    p.add_argument("--id", type=int, help="只处理指定 article_id")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--limit", type=int, default=3)
    p.add_argument("--keyword", default="")
    p.add_argument("--all", action="store_true")
    p.add_argument("--variants", type=int, default=1,
                   help="同一篇出几版供挑选(默认1; 建议3)")
    p.add_argument("--style", default="auto",
                   choices=["auto", "practical", "hype", "deep"], help="单版本时的风格")
    p.add_argument("--theme", default="auto", choices=["auto", "green", "blue", "warm"],
                   help="排版主题(auto=多版轮换)")
    p.add_argument("--mode", default="auto", choices=["auto", "rewrite", "expand"],
                   help="强制洗稿模式(默认按字数自动选: ≥800字改写/短稿扩写)")
    p.add_argument("--push", action="store_true", help="出稿后直接投草稿箱")
    p.add_argument("--instruction", default="", help="附加洗稿要求")
    p.add_argument("--account", type=int, default=0,
                   help="目标公众号 id(默认 0 = 默认号: .env 官方号优先, 否则 mp 后台默认号)")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("pick", help="选定某一版")
    p.add_argument("id", type=int)
    p.add_argument("variant", type=int)
    p.set_defaults(fn=cmd_pick)

    p = sub.add_parser("push", help="投放稿到草稿箱")
    p.add_argument("id", type=int)
    p.add_argument("--variant", type=int, default=0, help="指定版本(默认投选定版/最优版)")
    p.add_argument("--account", type=int, default=None, help="投到哪个号(默认按记录里的目标号)")
    p.add_argument("--test", action="store_true",
                   help="测试投放: 标题加【测试勿发】, 成功后不写库")
    p.add_argument("--force", action="store_true",
                   help="允许同一篇重复投同一个号, 或投到第二个号(同源风险)")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_push)

    p = sub.add_parser("push-pending",
                       help="批量投递: 所有已出稿、还没投进草稿箱的安全版本")
    p.add_argument("--account", type=int, default=None,
                   help="只补这个号名下的稿, 并投到这个号(默认按每条记录的目标号)")
    p.add_argument("--limit", type=int, default=0, help="最多投几篇(0 = 全部)")
    p.add_argument("--allow-review", action="store_true",
                   help="连原创度 review 的版本也投(默认只投 safe)")
    p.add_argument("--today", action="store_true", help="只补今天出稿的")
    p.add_argument("--days", type=float, default=0,
                   help="只补最近 N 天出稿的(0 = 不限)")
    p.add_argument("--dry-run", action="store_true", help="只列出待投清单, 不建草稿")
    p.set_defaults(fn=cmd_push_pending)

    p = sub.add_parser("nurture", help="养号稿: 纯原创正能量, 不带任何链接")
    p.add_argument("--status", action="store_true", help="只看状态和倒计时, 不出稿")
    p.add_argument("--push-backlog", action="store_true",
                   help="不出稿, 只把积压的养号稿按每日额度慢慢推进草稿箱")
    p.add_argument("--limit", type=int, default=0,
                   help="配合 --push-backlog: 本次最多投几篇(默认 = 今日剩余额度)")
    p.add_argument("--direction", default="", help="自定义立意(留空 = 从方向池挑)")
    p.add_argument("--variants", type=int, default=1, help="出几版(1-3)")
    p.add_argument("--push", action="store_true", help="出稿后直接投草稿箱")
    p.add_argument("--publish", action="store_true",
                   help="立刻跑一轮养号稿每日单发(正常由服务端 09:00 自动跑)")
    p.add_argument("--publish-status", action="store_true",
                   help="只看养号稿每日单发的状态, 不发表")
    p.add_argument("--force", action="store_true",
                   help="忽略间隔立刻出; 配合 --push-backlog = 无视每日额度; "
                        "配合 --publish = 忽略时间点")
    p.add_argument("--account", type=int, default=0,
                   help="目标公众号 id(默认 0 = 默认号: .env 官方号优先, 否则 mp 后台默认号)")
    p.set_defaults(fn=cmd_nurture)

    p = sub.add_parser("account", help="多账号管理(默认列出)")
    p.add_argument("--add", default="", metavar="名字", help="新增账号")
    p.add_argument("--import", dest="import_file", default="", metavar="文件",
                   help="批量导入, 每行 名字,appid,secret[,作者]")
    p.add_argument("--appid", default="")
    p.add_argument("--secret", default="")
    p.add_argument("--author", default="")
    p.add_argument("--note", default="")
    p.add_argument("--default", type=int, default=None, metavar="ID", help="设为默认账号")
    p.add_argument("--rm", type=int, default=None, metavar="ID", help="删除账号")
    p.set_defaults(fn=cmd_account)

    p = sub.add_parser("status", help="处理记录")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("report", help="样本报告: 近 N 天的成稿/决策/质量分布")
    p.add_argument("--days", type=int, default=2)
    p.add_argument("--account", type=int, default=None)
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("memory", help="数据记忆: 学习高阅读模式/解释/导入本号阅读数据")
    p.add_argument("--rebuild", action="store_true", help="从 redian 重建记忆")
    p.add_argument("--days", type=int, default=180, help="重建使用的天数窗口")
    p.add_argument("--explain", type=int, default=0, help="解释某篇 redian 文章的命中模式")
    p.add_argument("--import-outcomes", default="", help="导入本号阅读数据 CSV")
    p.add_argument("--top", type=int, default=10)
    p.set_defaults(fn=cmd_memory)

    p = sub.add_parser("stats", help="已发表文章阅读数据: 渠道/类目分析, 可导入记忆")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--account", type=int, default=0)
    p.add_argument("--top", type=int, default=10)
    p.add_argument("--no-analyze", dest="analyze", action="store_false",
                   help="只看文章列表, 不做类目聚合")
    p.add_argument("--trend", action="store_true",
                   help="看每日新增阅读（需要至少两天的快照）")
    p.add_argument("--import", dest="import_stats", action="store_true",
                   help="把阅读数匹配到本项目草稿并写入记忆")
    p.add_argument("--interactions", action="store_true",
                   help="采集互动数据（点赞/在看/分享/留言）+ 单篇每日阅读序列")
    p.add_argument("--report", action="store_true",
                   help="只读库出互动报表（不登录/不请求接口）")
    p.add_argument("--limit", type=int, default=0,
                   help="互动采集最多拉多少篇（默认 10，详情页有频控）")
    p.add_argument("--interval", type=float, default=2.0,
                   help="互动采集每篇之间的间隔秒数（默认 2.0）")
    p.add_argument("--probe", action="store_true",
                   help="把 detailpage 原始 HTML 存到 outputs/ 便于校准解析器")
    p.set_defaults(fn=cmd_stats, analyze=True, import_stats=False, trend=False,
                   interactions=False, probe=False, report=False)

    p = sub.add_parser("rm", help="删除某篇的版本记录(便于重跑)")
    p.add_argument("id", type=int)
    p.set_defaults(fn=cmd_rm)

    p = sub.add_parser("cron", help="定时自动洗稿(常驻)")
    p.add_argument("--interval", type=int, default=0, help="间隔分钟(默认取 AUTO_INTERVAL_MIN)")
    p.add_argument("--limit", type=int, default=0, help="每轮篇数(默认取 AUTO_LIMIT)")
    p.add_argument("--variants", type=int, default=0, help="每篇几版(默认取 AUTO_VARIANTS)")
    p.add_argument("--days", type=int, default=2)
    p.add_argument("--push", action="store_true", help="自动投草稿(只投原创度 safe 的版本)")
    p.add_argument("--once", action="store_true", help="只跑一轮(适合系统计划任务)")
    p.add_argument("--no-agent", dest="agent", action="store_false",
                   help="关掉智能决策, 退回按 redian 时间排序取前 N 篇")
    p.add_argument("--account", type=int, default=0,
                   help="目标公众号 id(默认 0 = 默认号: .env 官方号优先, 否则 mp 后台默认号)")
    p.add_argument("--all-accounts", dest="all_accounts", action="store_true",
                   help="一个进程轮转所有已启用账号(各自配额、各自养号节奏)")
    p.set_defaults(fn=cmd_cron, agent=True)

    p = sub.add_parser("publish", help="定时发表/群发草稿(默认关闭, 需 WX_ALLOW_FREEPUBLISH=1)")
    p.add_argument("--list", action="store_true", help="列出所有定时任务")
    p.add_argument("--status", action="store_true", help="只看开关与调度器状态")
    p.add_argument("--run", action="store_true", help="跑一轮(给系统计划任务用)")
    p.add_argument("--add", action="store_true", help="新建一条定时")
    p.add_argument("--account", type=int, default=0, help="目标公众号 id(0=默认 mp 号)")
    p.add_argument("--appmsgid", default="", help="草稿箱里的 appmsgid")
    p.add_argument("--mode", choices=("publish", "mass"), default="publish",
                   help="publish=发表(默认) / mass=群发")
    p.add_argument("--at", default="", help='YYYY-MM-DD HH:MM（空 = 1 分钟后）')
    p.add_argument("--task", type=int, default=0, help="rewrite_tasks.id(补标题/白名单)")
    p.add_argument("--confirm-mass", dest="confirm_mass", action="store_true",
                   help="群发必须显式加这个")
    p.add_argument("--now", type=int, default=0, help="立即执行任务 ID")
    p.add_argument("--resend", type=int, default=0,
                   help="补发：给已点过提交但结果未知的群发任务再建一条同稿任务")
    p.add_argument("--cancel", type=int, default=0, help="取消任务 ID")
    p.add_argument("--limit", type=int, default=5, help="--run 时一轮最多几条")
    p.add_argument("--notify", action="store_true",
                   help="发表时在确认窗勾「群发通知」(仅 --add --mode publish)")
    p.add_argument("--merge", action="store_true",
                   help="立即把今天各号待合并的草稿合成多图文并排定时")
    p.add_argument("--merge-status", dest="merge_status", action="store_true",
                   help="看今天的合并批次与开关")
    p.add_argument("--merge-backfill", dest="merge_backfill", action="store_true",
                   help="只读对账：把历史上停在 scheduled 的合并批次按排程终态补正")
    p.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="配合 --merge：只列出将合并哪些篇，不建草稿不删原稿")
    p.set_defaults(fn=cmd_publish)

    p = sub.add_parser("clean", help="清理 outputs/ 旧成稿(默认只报告)")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--apply", action="store_true", help="真的删除")
    p.set_defaults(fn=cmd_clean)

    p = sub.add_parser("rescan", help="用当前规则重扫已出稿的合规/文风/原创度")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--no-orig", dest="orig", action="store_false",
                   help="不重算原创度(默认会重算空缺/为 0 的记录)")
    p.set_defaults(fn=cmd_rescan)

    p = sub.add_parser("decide", help="智能决策: 该发什么/发几版/什么风格(默认只看)")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--pool", type=int, default=0, help="评估池大小(默认取配置 DECIDE_POOL)")
    p.add_argument("--limit", type=int, default=0, help="--apply 时最多出几篇; 报告时最多列几行")
    p.add_argument("--variants", type=int, default=0, help="强制版数(默认听决策)")
    p.add_argument("--apply", action="store_true", help="按决策真去洗稿")
    p.add_argument("--push", action="store_true", help="洗稿后投草稿箱(需 --apply)")
    p.add_argument("--force", action="store_true", help="忽略每日配额")
    p.add_argument("--verbose", "-v", action="store_true", help="打印每条的完整因子明细")
    p.add_argument("--show-hold", action="store_true", help="连「先存着」的一起列出")
    p.add_argument("--account", type=int, default=0,
                   help="目标公众号 id(默认 0 = 默认号: .env 官方号优先, 否则 mp 后台默认号)")
    p.set_defaults(fn=cmd_decide)

    p = sub.add_parser("ref", help="预览跨平台同行参考(抖音/B站/微博/小红书)")
    p.add_argument("title")
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--limit", type=int, default=12)
    p.set_defaults(fn=cmd_ref)

    p = sub.add_parser("cover", help="研究一篇成稿可借的同行封面(默认只看候选)")
    p.add_argument("id", type=int)
    p.add_argument("--days", type=int, default=60)
    p.add_argument("--limit", type=int, default=6)
    p.add_argument("--min-read", type=int, default=100,
                   help="优先选阅读数 >= 该值的同类封面")
    p.add_argument("--fetch", action="store_true", help="实际抓取封面并选一张")
    p.set_defaults(fn=cmd_cover)

    p = sub.add_parser("cover-audit",
                       help="封面体检+补正: 比例非 2.35:1 或缺失的, 重挑合格封面(只改本地库)")
    p.add_argument("--account", type=int, default=0, help="只处理这个号的成稿")
    p.add_argument("--status", default="", help="只处理某种状态(drafted/rewritten)")
    p.add_argument("--days", type=int, default=0, help="只处理最近 N 天出稿的记录(0=全部)")
    p.add_argument("--limit", type=int, default=0, help="最多处理几行")
    p.add_argument("--dry-run", action="store_true", help="只检查, 不写库")
    p.set_defaults(fn=cmd_cover_audit)

    p = sub.add_parser("cover-fix", help="给已投草稿补封面(只改草稿, 不发布)")
    p.add_argument("--account", type=int, default=0, help="只处理这个号的草稿")
    p.add_argument("--days", type=int, default=0, help="只处理最近 N 天出稿的记录(0=全部)")
    p.add_argument("--limit", type=int, default=0, help="最多处理几篇")
    p.add_argument("--dry-run", action="store_true", help="只检查, 不实际更新")
    p.set_defaults(fn=cmd_cover_fix)

    p = sub.add_parser("image-fix", help="给正文无图的已投草稿补图(只改草稿, 不发布)")
    p.add_argument("--account", type=int, default=0, help="只处理这个号的草稿")
    p.add_argument("--limit", type=int, default=30, help="最多处理几篇(0=全部)")
    p.add_argument("--sleep", type=float, default=1.5, help="每篇之间停几秒(防风控)")
    p.add_argument("--dry-run", action="store_true", help="只检查, 不实际更新")
    p.set_defaults(fn=cmd_image_fix)

    p = sub.add_parser("burst", help="爆款扫描/加急出稿(只建草稿)")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--limit", type=int, default=3)
    p.add_argument("--account", type=int, default=0)
    p.add_argument("--all-accounts", dest="all_accounts", action="store_true",
                   help="遍历所有启用号（按 BURST_PRIORITY_ACCOUNTS 优先）")
    p.add_argument("--id", type=int, default=0,
                   help="只处理指定 article_id 的爆款候选")
    p.add_argument("--force", action="store_true",
                   help="人工放行：忽略今日加急名额/普通配额（需配合 --id）")
    p.add_argument("--generate", action="store_true",
                   help="立即出稿并写提醒(默认只扫描)")
    p.add_argument("--test-alert", dest="test_alert", action="store_true",
                   help="发一条测试提醒, 验证飞书/ServerChan webhook")
    p.add_argument("--hotspot", action="store_true",
                   help="跑一次热点桥扫描: 热榜爆发 → 已带链文章(可加急)/待转存清单")
    p.add_argument("--notify", action="store_true",
                   help="配合 --hotspot: 结果写提醒(webhook/jsonl), 默认只打印")
    p.set_defaults(fn=cmd_burst)

    p = sub.add_parser("cache", help="查看/清理抓取缓存")
    p.add_argument("--clear", action="store_true")
    p.set_defaults(fn=cmd_cache)

    p = sub.add_parser("check", help="自检配置")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("ip", help="查本机出口 IP(配公众号 IP 白名单用)")
    p.set_defaults(fn=cmd_ip)

    p = sub.add_parser("onboard", help="接号体检: 逐号验证 token / 草稿箱权限")
    p.add_argument("--account", type=int, default=None, help="只体检指定号")
    p.add_argument("--no-net", action="store_true", help="只看本地配置, 不联网")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_onboard)

    p = sub.add_parser("source", help="数据源体检: redian 接入状态与新鲜度")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_source)

    p = sub.add_parser("links", help="链接自检: 所有成稿的网盘链接是不是都是我们的")
    p.set_defaults(fn=cmd_links)

    # ---- 自研 mp 后台投放层(扫码登录 → 建草稿, 不需要 AppSecret) ----
    p = sub.add_parser("mplogin", help="扫码登录公众号(管理员或运营者均可, 不需 AppSecret)")
    p.add_argument("--name", default="", help="给这个号起个名字, 如 号A")
    p.add_argument("--account", type=int, default=0,
                   help="覆盖库里已有的号(按 id 取名字, 扫码成功按 bizuin 覆盖)")
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--qr", default="", help="二维码图片输出路径")
    p.add_argument("--ua", default="",
                   help="覆盖这个号的 UA（默认按账号生成独立的 Chrome 身份）")
    p.add_argument("--proxy", default="",
                   help="覆盖这个号的出口代理（如 socks5://u:p@host:port）")
    p.add_argument("--no-proxy", action="store_true",
                   help="本次登录强制走本机 IP（不自动分配代理池）")
    p.add_argument("--group", default="",
                   help="代理分组（按项目/账号组隔离，池里同组的代理才会被选）")
    p.add_argument("--fast", action="store_true",
                   help="用纯 HTTP 流程(轻量, 但微信已改用非 XHR 轮询, 多数情况会失败)")
    p.add_argument("--require-permit", action="store_true",
                   help="这次接入必须拿到 permit=1，否则返回码 2（用于只允许扫一次的场景）")
    p.set_defaults(fn=cmd_mplogin)

    p = sub.add_parser("mpadopt",
                       help="一次 permit=1 登录后接管该上下文可见的所有公众号（实验）")
    p.add_argument("--account", type=int, default=0,
                   help="用哪个已登录号作为入口（需 permit=1）")
    p.add_argument("--apply", action="store_true",
                   help="真的 switch 并写库（默认只列出可见账号）")
    p.set_defaults(fn=cmd_mpadopt)

    p = sub.add_parser("mpls", help="列出已登录的号(默认不带探测)")
    p.add_argument("--probe", action="store_true", help="逐个探测登录态是否还有效")
    p.set_defaults(fn=cmd_mpls)

    p = sub.add_parser("mpimport", help="导入浏览器里已登录的 mp 后台 cookie(免扫码)")
    p.add_argument("--cookie", default="", help="直接给 cookie 字符串")
    p.add_argument("--file", default="", help="从文本文件读 cookie")
    p.add_argument("--name", default="", help="给这个号起个名字")
    p.add_argument("--ua", default="", help="这个号的 UA（默认用全局 MP_UA）")
    p.add_argument("--proxy", default="", help="这个号的出口代理")
    p.add_argument("--batch", default="",
                   help="批量导入 JSON（[{name,cookie,nickname?,bizuin?}] 或 {name: cookie}）")
    p.add_argument("--renew", action="store_true", help="导入后立即验证 switch 续期")
    p.add_argument("--dry-run", action="store_true",
                   help="只验证 cookie 与 permit，不写库（单条/批量都支持）")
    p.add_argument("--require-permit", action="store_true",
                   help="必须是 permit=1 的 cookie，否则返回码 2（只允许给一次 cookie 时用）")
    p.set_defaults(fn=cmd_mpimport)

    p = sub.add_parser("mpimport-haoxu",
                       help="从号续本地库导入 cookie（permit=1 时可 cookie-only 自动续期）")
    p.add_argument("--account", type=int, default=0, help="只导入这个 id 的号")
    p.add_argument("--haoxu", default="",
                   help="只导入号续里的一个号（名称/id/bizuin）；已存在则同步")
    p.add_argument("--no-proxy", action="store_true",
                   help="不导入号续绑定的出口代理（默认导入，避免 IP 不一致）")
    p.add_argument("--add-all", action="store_true",
                   help="把号续里所有在用号作为新账号导入（已存在的跳过）")
    p.add_argument("--list", action="store_true", help="只列出号续里的账号")
    p.add_argument("--sync", action="store_true",
                   help="只同步号续的最新凭证（号续负责续期，本项目不 switch）")
    p.add_argument("--dry-run", action="store_true", help="只匹配，不写库")
    p.add_argument("--renew", action="store_true", help="导入后立即验证 switch 续期")
    p.set_defaults(fn=cmd_mpimport_haoxu)

    p = sub.add_parser("mpexport",
                       help="导出 mp 登录态到本地 JSON（含 cookie/token，仅本机使用）")
    p.add_argument("--account", type=int, default=0, help="只导出这个 id 的号")
    p.add_argument("--out", default="", help="输出文件（默认 outputs/mpexport_时间.json）")
    p.set_defaults(fn=cmd_mpexport)

    p = sub.add_parser("login-sync",
                       help="登录态保护: 把 desktop 安装版库的活 cookie 镜像到本环境")
    p.set_defaults(fn=cmd_login_sync)

    p = sub.add_parser("login-watch",
                       help="登录态看门狗: 逐号探测, 新增失效立刻写告警")
    p.set_defaults(fn=cmd_login_watch)

    p = sub.add_parser("mpkeepalive",
                       help="续期保活: 有切换权限的号自动 switchacct 续期, 其余滚动保活并告警")
    p.add_argument("--account", type=int, default=0,
                   help="只处理这个 id 的号(默认全部)")
    p.add_argument("--force-switch", action="store_true",
                   help="忽略 20h 间隔, 立即尝试 switchacct 续期")
    p.add_argument("--qr", action="store_true",
                   help="强制扫码续期(即使按登录时间算还没到期)")
    p.add_argument("--no-qr", action="store_true",
                   help="只检测, 不自动弹二维码")
    p.add_argument("--qr-timeout", type=int, default=0,
                   help="等待扫码的秒数(默认取 MP_RENEW_QR_TIMEOUT=300)")
    p.add_argument("--no-popup", action="store_true",
                   help="生成二维码但不自动打开图片")
    p.add_argument("--qr-visible", action="store_true",
                   help="扫码续期时弹真实浏览器窗口（多账号微信需要在窗口里点选目标号）")
    p.set_defaults(fn=cmd_mpkeepalive)

    p = sub.add_parser("cloud-license",
                       help="云端卡密: status/activate/heartbeat/deactivate")
    p.add_argument("action", nargs="?", default="status",
                   choices=["status", "activate", "heartbeat", "deactivate"])
    p.add_argument("--key", default="", help="activate 时填卡密")
    p.set_defaults(fn=cmd_cloud_license)

    p = sub.add_parser("mprenew-report",
                       help="续期流水复盘: 成功率/观测寿命/每个号下一步")
    p.add_argument("--days", type=int, default=14, help="回看天数(默认14)")
    p.add_argument("--account", type=int, default=0, help="只看这个 id 的号")
    p.set_defaults(fn=cmd_mprenew_report)

    p = sub.add_parser("mprefresh-profile",
                       help="给账号重新生成一套浏览器身份（需重登捕获新指纹）")
    p.add_argument("--account", type=int, default=0, help="账号 id")
    p.add_argument("--ua", default="", help="覆盖 UA")
    p.add_argument("--proxy", default="", help="覆盖代理")
    p.add_argument("--group", default="", help="代理分组")
    p.add_argument("--apply", action="store_true", help="真的写库（默认 dry-run）")
    p.set_defaults(fn=cmd_mprefresh_profile)

    p = sub.add_parser("mpproxy", help="代理池: list/add/import/check/assign/delete")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "add", "import", "check", "assign", "delete"])
    p.add_argument("--label", default="", help="代理标签, 如 上海·电信")
    p.add_argument("--url", default="", help="socks5://user:pass@host:port")
    p.add_argument("--note", default="")
    p.add_argument("--group", default="", help="代理分组（按项目/账号组隔离）")
    p.add_argument("--expires", default="", help="到期日 YYYY-MM-DD（add）")
    p.add_argument("--file", default="", help="批量导入文件（import）")
    p.add_argument("--id", type=int, default=0, help="代理 id（check/delete）")
    p.add_argument("--account", type=int, default=0, help="账号 id（assign）")
    p.add_argument("--proxy-id", type=int, default=0, help="代理 id（assign；0=清空）")
    p.set_defaults(fn=cmd_mpproxy)

    p = sub.add_parser("mpidentity", help="账号身份体检: 指纹/UA/代理/屏幕")
    p.set_defaults(fn=cmd_mpidentity)

    p = sub.add_parser("mpprobe", help="探测所有号的登录态(只读)")
    p.set_defaults(fn=cmd_mpprobe)

    p = sub.add_parser("mpdraft", help="把一篇 HTML 存成草稿(只建草稿, 绝不群发)")
    p.add_argument("html", help="outputs/ 下的 HTML 文件")
    p.add_argument("--title", default="")
    p.add_argument("--digest", default="")
    p.add_argument("--author", default="")
    p.add_argument("--account", type=int, default=0, help="目标号 id(0=默认号)")
    p.add_argument("--force", action="store_true", help="已经建过草稿也再建一份")
    p.set_defaults(fn=cmd_mpdraft)

    p = sub.add_parser("mpdel", help="删除某个草稿")
    p.add_argument("--media-id", dest="media_id", default="")
    p.add_argument("--account", type=int, default=0)
    p.set_defaults(fn=cmd_mpdel)

    p = sub.add_parser("mpscan", help="扫草稿箱, 把后台已有但库里没记的稿子登记回库")
    p.add_argument("--account", type=int, default=0, help="只扫某个号(0=全部可用号)")
    p.add_argument("--apply", action="store_true", help="真的写库(默认只报告)")
    p.add_argument("--limit", type=int, default=30, help="每个号最多列出多少条待回填")
    p.set_defaults(fn=cmd_mpscan)

    p = sub.add_parser("acctbackfill",
                       help="把 account_id=0(影子号)的历史任务回填成默认号的真实 id")
    p.add_argument("--apply", action="store_true", help="真的写库(默认只报告)")
    p.add_argument("--limit", type=int, default=30, help="最多列出多少条")
    p.set_defaults(fn=cmd_acctbackfill)

    p = sub.add_parser("mplist", help="列出草稿箱前几条(确认稿子真进去了)")
    p.add_argument("--count", type=int, default=10)
    p.add_argument("--account", type=int, default=0)
    p.set_defaults(fn=cmd_mplist)

    p = sub.add_parser("douyin", help="抖音热转素材: 转发多的写成公众号草稿")
    p.add_argument("--min-shares", type=int, default=500, help="最低转发数(默认 500)")
    p.add_argument("--days", type=int, default=14, help="取多少天内的线索")
    p.add_argument("--limit", type=int, default=15, help="列多少条候选")
    p.add_argument("--run", type=int, default=0, metavar="N",
                   help="真的出稿 N 篇(不给就只列候选)")
    p.add_argument("--variants", type=int, default=1, help="每篇出几版(抖音素材建议先 1 版)")
    p.add_argument("--style", default="auto")
    p.add_argument("--push", action="store_true", help="出稿后直接投草稿箱")
    p.add_argument("--account", type=int, default=None)
    p.set_defaults(fn=cmd_douyin)

    p = sub.add_parser("heat", help="热度窗口: 现在发还能不能吃到起势期")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(fn=cmd_heat)

    p = sub.add_parser("trend", help="趋势观测: 登记预测→定期采样→验证分数准不准")
    p.add_argument("trend_action", nargs="?", default="report",
                   choices=["reg", "ours", "sample", "report", "list"],
                   help="reg=登记预测 ours=登记自有稿 sample=采一次 "
                        "report=看验证结果 list=台账")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--min-score", type=float, default=0.0,
                   help="登记时只收分数 >= 它的(0=不限)")
    p.add_argument("--account", type=int, default=0)
    p.add_argument("--days", type=int, default=30, help="ours 子命令回看多少天的自有稿")
    p.add_argument("--min-hours", type=float, default=6.0,
                   help="算增速要求的最短观察窗(小时), 太短分母趋零会把噪声放大")
    p.set_defaults(fn=cmd_trend)

    return ap


def _setup_console() -> None:
    """让控制台编码装不下的字符自动替换，而不是抛 UnicodeEncodeError。

    ★ 实测: Windows GBK 控制台执行 `mplogin`，扫码成功后打印 `✓` 直接崩溃，
      而崩溃点在 `mp_store.save()` **之前** —— 登录其实成功了，但 cookie 没落库。
      core.log 里已有单点保护，但 cmd_* 直接 print，必须在这里统一兜住。
    """
    for s in (sys.stdout, sys.stderr):
        if s is None:
            continue
        try:
            s.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001 - 非 TextIOWrapper 时忽略
            pass


def _warn_stale_home() -> None:
    """库太久没新任务时提醒"该看的不是这个库"。

    ★ 2026-11-23 踩坑：手工在仓库里跑 mpprobe，看到 16 个号全 200003，
      以为线上全掉线、准备重新扫码。当时线上是安装版的数据目录。
    ★ 2026-11-30 反转：本机计划任务与 `server.main` 服务统一改用仓库库
      `data/gzhzdfw.db`，安装版目录不再是自动运行的线上数据。于是现在：
      - 跑在仓库库且很旧 → 说明定时任务没在跑（看 logs/ 与任务计划程序）；
      - 用了别的 GZH_HOME 且很旧 → 提示线上在这套仓库库，去掉 GZH_HOME 再查。
    """
    from config.settings import HOME, ROOT

    try:
        Path(settings.db_path).stat()
    except OSError:
        return
    # 不能只看 mtime: WAL 库常被后续写入顶到"今天"(比如刚手工跑过 cover-audit),
    # 真正能说明问题的是任务行本身有多久没新增。
    age_days = (time.time() - _latest_task_ts()) / 86400.0
    if age_days < 3:
        return
    if Path(HOME).resolve() == Path(ROOT).resolve():
        print(f"  ! 仓库库最近一条任务已是 {age_days:.0f} 天前: {settings.db_path}")
        print("    定时出稿(gzhzdfw-sampling / gzhzdfw-burst)可能没在跑 ——")
        print("    查 logs/ 与任务计划程序的 LastTaskResult，或手工跑一次:")
        print("      python main.py cron --once --all-accounts --push")
    else:
        print(f"  ! 当前 GZH_HOME={HOME} 的库最近一条任务已是 {age_days:.0f} 天前")
        print("    2026-11-30 起本机续期/出稿统一在仓库库，那里才是线上数据。")
        print("    去掉 GZH_HOME 再查:")
        print("      python main.py mpprobe")
    print()


def _latest_task_ts() -> float:
    """库里最新一条 rewrite_tasks 的创建时间；读不到就当今天（不告警）。"""
    import sqlite3

    try:
        uri = Path(settings.db_path).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as c:
            row = c.execute("SELECT MAX(created_at) FROM rewrite_tasks").fetchone()
        return float(row[0] or time.time())
    except Exception:  # noqa: BLE001 - 空库/表还没建/被锁都不该拦住命令
        return time.time()


def main() -> int:
    _setup_console()
    ap = build_parser()
    _log.setup()
    a = ap.parse_args()
    _warn_stale_home()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
