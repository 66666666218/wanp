"""成稿路由: 列表 / 挑版 / 投草稿 / 预览 / 下载 / 重扫"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse

from config.settings import settings
from core import accounts, db
from core.file_safety import UnsafePath, safe_file
from core.log import log as _log
from pipeline import filters
from server import jobs
from server.schemas import PickIn, PushAllIn, PushIn

router = APIRouter(tags=["tasks"])


def _acct_names() -> dict[int, str]:
    """账号 id → 名字。只用于展示, 取不到就退回 `账号N`。"""
    try:
        return {a.id: a.name for a in accounts.list_accounts()}
    except Exception:  # noqa: BLE001
        return {}


def _acct_label(aid: int, names: dict[int, str]) -> str:
    """账号显示名。id=0 且没有对应记录时叫「默认账号」，别显示成"账号0"。"""
    if aid in names:
        return names[aid]
    return "默认账号(.env)" if aid == 0 else f"账号{aid}"


_LINK_CACHE: dict[tuple[str, float, str], dict] = {}


def _link_state(r, p: Path | None) -> dict:
    """这一版的链接归属: 我方几条 / 有没有别人的。

    ★ 这是**唯一变现入口**, 值得在界面上单独显示, 而不是等点了投递才报错。
    ★ 必须缓存: 每行要读一次几十 KB 的 HTML, 一页 300 条就是几十 MB 的磁盘读 +
      正则扫描, 会让任务页明显变卡。按 (路径, mtime, 白名单) 缓存, 文件不变就不重算。
    """
    if not p or not p.exists():
        return {"mine": 0, "foreign": 0, "ok": False, "note": "无 HTML 文件"}
    try:
        mine = db.my_links_of(r) or []
    except Exception:  # noqa: BLE001
        mine = []
    try:
        mtime = p.stat().st_mtime
    except OSError:
        mtime = 0.0
    key = (str(p), mtime, "|".join(mine))
    hit = _LINK_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        from pipeline import link_swap

        html = p.read_text(encoding="utf-8")
        foreign = link_swap.audit(html, mine)
        # ★ pan_identity: 我方链接常带 "(提取码 8888) [百度]", 整串归一化对不上裸 URL
        got = {link_swap.pan_identity(u) for u in mine}
        mine_hit = sum(
            1 for u in link_swap.find_pan_links(html)
            if link_swap.pan_identity(u) in got
        )
    except Exception as e:  # noqa: BLE001
        return {"mine": 0, "foreign": 0, "ok": False, "note": f"审计失败: {e}"}
    if foreign:
        state = {"mine": mine_hit, "foreign": len(foreign), "ok": False,
                 "note": f"正文里有 {len(foreign)} 个不是你的网盘链接, 已禁止投放"}
    elif mine_hit == 0:
        state = {"mine": 0, "foreign": 0, "ok": False,
                 "note": "正文里没有我方网盘链接(投出去等于白写)"}
    else:
        state = {"mine": mine_hit, "foreign": 0, "ok": True,
                 "note": f"我方链接 {mine_hit} 处, 无他人的"}
    if len(_LINK_CACHE) > 2000:      # 防止长跑进程无限增长
        _LINK_CACHE.clear()
    _LINK_CACHE[key] = state
    return state


def _task(r) -> dict:
    p = Path(r["html_path"]) if r["html_path"] else None
    md = Path(r["md_path"]) if r["md_path"] else None
    aid, v = r["article_id"], r["variant_no"]
    return {
        "id": r["id"],
        "article_id": aid,
        "variant_no": v,
        "account_id": int(r["account_id"] or 0),
        "kind": r["kind"] or "resource",
        "style": r["style"],
        "theme": r["theme"],
        "src_title": r["src_title"],
        "new_title": r["new_title"],
        "digest": r["digest"],
        "mode": r["mode"],
        "swap_count": r["swap_count"],
        "image_count": r["image_count"],
        "word_count": r["word_count"],
        # 原文基准: 选稿时一眼看出"这篇是拿全文还是拿摘要洗的"
        "src_chars": r["src_chars"] or 0,
        "src_kind": r["src_kind"] or "",
        "facts": [x for x in (r["facts"] or "").split(",") if x],
        "facts_missing": [x for x in (r["facts_missing"] or "").split(",") if x],
        "orig_score": r["orig_score"],
        "orig_level": r["orig_level"],
        "flavor_score": r["flavor_score"],
        "tokens": r["tokens"],
        "compliance": r["compliance"],
        "dup": r["dup"],
        "status": r["status"],
        "picked": bool(r["picked"]),
        "draft_media_id": r["draft_media_id"],
        # 这一版投过哪些号 —— 前端据此提示"别把同一篇再投给别的号"
        "pushed_accounts": [x for x in (r["pushed_accounts"] or "").split(",") if x.strip()],
        "link": _link_state(r, p),
        "error": r["error"],
        "updated_at": r["updated_at"],
        "has_html": bool(p and p.exists()),
        "has_md": bool(md and md.exists()),
        "preview_url": f"/api/preview/{aid}/{v}",
        "html_url": f"/api/files/{aid}/{v}/html" if p and p.exists() else "",
        "md_url": f"/api/files/{aid}/{v}/md" if md and md.exists() else "",
    }


def _groups(limit: int = 300, kind: str = "resource",
            account_id: int | None = None) -> list[dict]:
    names = _acct_names()
    out: dict[int, dict] = {}
    for r in db.list_tasks(limit, kind=kind, account_id=account_id):
        g = out.setdefault(r["article_id"], {
            "article_id": r["article_id"],
            "src_title": r["src_title"],
            "variants": [],
        })
        g["variants"].append(_task(r))
    for g in out.values():
        g["variants"].sort(key=lambda x: x["variant_no"])
        picked = [v for v in g["variants"] if v["picked"]]
        scored = sorted(g["variants"],
                        key=lambda v: (v["orig_score"] or 0, v["image_count"] or 0),
                        reverse=True)
        g["best_variant"] = picked[0]["variant_no"] if picked else (
            scored[0]["variant_no"] if scored else 0)
        g["drafted"] = any(v["status"] == "drafted" for v in g["variants"])
        g["dup"] = any(v["status"] == "dup" for v in g["variants"])
        g["count"] = len(g["variants"])
        # 同一篇的多版通常同账号; 有跨账号投放时以选定版/最新版为准
        ref = (picked[0] if picked else g["variants"][-1])
        g["account_id"] = ref["account_id"]
        g["account_name"] = _acct_label(ref["account_id"], names)
    return sorted(out.values(), key=lambda g: -g["article_id"])


@router.get("/tasks")
def tasks(limit: int = Query(300, ge=1, le=2000),
          kind: str = Query("resource", pattern="^(resource|nurture|all)$"),
          account_id: int | None = Query(None, ge=0)) -> dict:
    groups = _groups(limit, kind="" if kind == "all" else kind, account_id=account_id)
    return {
        "items": groups,
        "total_articles": len(groups),
        "total_versions": sum(g["count"] for g in groups),
        "kind": kind,
        "account_id": account_id,
    }


@router.get("/tasks/{aid}")
def task_detail(aid: int) -> dict:
    rows = db.list_tasks(500, article_id=aid)
    if not rows:
        raise HTTPException(404, detail=f"没有 article_id={aid} 的成稿记录")
    return {"article_id": aid, "variants": [_task(r) for r in rows]}


@router.post("/tasks/{aid}/pick")
def pick(aid: int, body: PickIn) -> dict:
    row = db.get_task(aid, body.variant)
    if row is None:
        raise HTTPException(404, detail=f"找不到 v{body.variant}")
    db.pick(aid, body.variant, account_id=row["account_id"])
    return {"ok": True, "article_id": aid, "variant": body.variant}


def _push_one(row, variant: int, account_id: int | None = None) -> dict:
    """把某一版投进草稿箱。同步执行 —— 单篇 1~3 秒, 没必要排队。

    account_id: None = 投到这条任务记录的目标账号(出稿时就定好的);
                给了值 = 临时改投到那个号(并把记录改绑, 免得下次又投回旧号)。
    ★ 草稿箱额度是**账号级**(100 条/号), 素材 media_id 也是账号级(跨号用会 40007),
      所以投放前必须明确是哪个号, 不能"用当前登录的那个"含糊过去。
    """
    from pipeline import cover_pick
    from publishers import dispatch as draft_sink
    from publishers import wechat_draft

    r = db.get_task(row, variant)
    if r is None:
        raise HTTPException(404, detail="找不到该版本")
    if not r["html_path"] or not Path(r["html_path"]).exists():
        raise HTTPException(400, detail="这一版没有 HTML 文件, 无法投放")
    target = int(account_id if account_id is not None else (r["account_id"] or 0))
    try:
        res = draft_sink.push_draft(
            title=r["new_title"] or r["src_title"],
            html=Path(r["html_path"]).read_text(encoding="utf-8"),
            digest=r["digest"] or "",
            cover=cover_pick.cover_for_task(r).url,
            my_links=db.my_links_of(r),
            account_id=target,
            source=r["html_path"],
            article_id=int(r["article_id"] or 0),
        )
    except Exception as e:  # noqa: BLE001
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET error=? WHERE id=?", (str(e)[:400], r["id"]))
        raise HTTPException(400, detail=str(e)[:500]) from e

    db.pick(row, variant, account_id=res.account_id or target)
    # ★ 记下"这一版投过哪些号": 只更新 account_id 的话, 投第二号时第一个号的
    #   投放事实就被覆盖掉了, 之后再判断"这篇是不是已经投过这个号"就无从查起。
    #   拼接已收敛到 db.mark_pushed —— 原先 CLI / Web / mpscan 各拼一套,
    #   结果库里同时存在 "1" 和 "1:100000051" 两种写法(见 core/db.parse_pushed)。
    raw = db.mark_pushed(r["id"], res.account_id, res.media_id)
    return {"ok": True, "media_id": res.media_id, "verified": res.verified,
            "message": res.message, "img_replaced": res.img_replaced,
            "account_id": res.account_id, "account_name": res.account_name,
            "pushed_accounts": [x for x in raw.split(",") if x.strip()]}


@router.post("/tasks/{aid}/push")
def push(aid: int, body: PushIn) -> dict:
    return _push_one(aid, body.variant, body.account_id)


def _choose_variant(rows: list[dict]) -> dict:
    """批量投放时选哪一版。

    ★ 优先用户/调度器**已选定**的版本(picked)。以前这里只按
      "合规 clean → 原创度 → 图数"重算一遍, 会绕过 auto_pick_best 的选定结果,
      导致界面上推荐 v2、批量投放却投了 v1。
    没有选定版时回退到 `scheduler.rank_key` —— **同一套排序**, 不再自己写一份,
    否则又会出现"调度器看文风分、批量投放不看"的偏差。
    """
    from pipeline import scheduler

    picked = [v for v in rows if v.get("picked")]
    if picked:
        return picked[0]
    return max(rows, key=scheduler.rank_key)


@router.post("/tasks/push-all")
def push_all(body: PushAllIn) -> dict:
    # 指定了账号就只投那个号名下的稿; 没指定就各投各的(按出稿时记录的号)
    groups = _groups(kind="resource", account_id=body.account_id)
    excluded: list[dict] = []
    todo = []
    # ★ 与调度器 auto_pick_best 同一道 AI 味闸: 批量投放以前没有这道闸,
    #   会把"原创分高但一眼 AI"的版本投出去。阈值 0 = 关闭。取不到文风分
    #   (老数据为 0)按未达标处理, 与调度器一致(宁可不投, 不留 AI 味稿)。
    min_flavor = int(settings.auto_push_min_flavor or 0)
    for g in groups:
        rows = [v for v in g["variants"] if v["status"] == "rewritten" and v["has_html"]]
        if body.only_safe:
            rows = [v for v in rows if (v["orig_level"] or "") == "safe"
                    and (v["compliance"] or "clean") != "block"]
        # 成稿标题也可能踩红线(源标题放行 ≠ 新标题放行), 批量投放必须再筛一道
        rows = [v for v in rows if not filters.blocked_reason(v["new_title"] or "")]
        if not rows:
            continue
        if min_flavor:
            natural = [v for v in rows if int(v["flavor_score"] or 0) >= min_flavor]
            if not natural:
                excluded.append({"article_id": g["article_id"],
                                 "src_title": g["src_title"],
                                 "reason": f"全部版本 AI 味偏重(文风分 < {min_flavor})"})
                continue
            rows = natural
        best = _choose_variant(rows)
        todo.append((g["article_id"], best["variant_no"], g["src_title"],
                     body.account_id, g.get("account_name") or ""))
    if not todo:
        detail = "没有可投放的版本(需已出稿、原创度 safe、未命中合规红线"
        detail += f"、文风分 ≥ {min_flavor})" if min_flavor else ")"
        raise HTTPException(400, detail=detail)

    def work(job: jobs.Job) -> dict:
        job.update(total=len(todo), done=0)
        ok, failed = 0, []
        for i, (aid, v, title, acct, aname) in enumerate(todo, 1):
            job.update(message=f"[{i}/{len(todo)}] {aname + ' · ' if aname else ''}{title[:30]}")
            try:
                r = _push_one(aid, v, acct)
                ok += 1
                _log(f"  ✓ 已投 #{aid} v{v} → {r.get('account_name') or '默认账号'}")
            except Exception as e:  # noqa: BLE001
                failed.append({"article_id": aid, "variant_no": v, "error": str(e)[:160]})
                _log(f"  ! #{aid} v{v} 投放失败: {e}")
            job.update(inc=1)
        return {"pushed": ok, "failed": failed, "total": len(todo),
                "excluded": excluded}

    job = jobs.runner.submit("push_all", work, total=len(todo), message="准备投放")
    return {"job_id": job.id, "total": len(todo), "excluded": excluded}


@router.delete("/tasks/{aid}")
def remove(aid: int) -> dict:
    with db.session() as c:
        n = c.execute("DELETE FROM rewrite_tasks WHERE article_id=?", (aid,)).rowcount
    return {"ok": True, "deleted": n,
            "note": "只删记录, outputs/ 里的文件保留"}


@router.post("/tasks/rescan")
def rescan(limit: int = Query(300, ge=1, le=2000)) -> dict:
    """用当前规则重扫已出稿(合规 / 文风 / 回填我方链接)。"""
    from pipeline import aiflavor, compliance
    from sources import redian_source

    rows = db.list_tasks(limit, kind="resource")   # 养号稿无源文, 不回填网盘链接
    fixed, filled, skipped = 0, 0, 0
    for r in rows:
        if not r["md_path"] or not Path(r["md_path"]).exists():
            skipped += 1
            continue
        txt = Path(r["md_path"]).read_text(encoding="utf-8")
        c = compliance.check(txt)
        f = aiflavor.check(txt)
        sets: dict[str, object] = {}
        if (r["compliance"] or "") != c.level:
            sets["compliance"] = c.level
        if (r["flavor_score"] or 0) != f.score:
            sets["flavor_score"] = f.score
        if not (r["my_links"] or ""):
            ml = redian_source.my_pan_links(r["article_id"])
            if ml:
                sets["my_links"] = "\n".join(ml)
                filled += 1
        if sets:
            cols = ", ".join(f"{k}=?" for k in sets)
            with db.session() as cc:
                cc.execute(f"UPDATE rewrite_tasks SET {cols} WHERE id=?",
                           (*sets.values(), r["id"]))
            fixed += 1
    _log(f"复核 {len(rows)} 条, 修正 {fixed} 条(回填我方链接 {filled})")
    return {"checked": len(rows), "fixed": fixed, "filled_links": filled,
            "skipped_no_md": skipped}


@router.get("/preview/{aid}/{variant}")
def preview(aid: int, variant: int) -> HTMLResponse:
    row = db.get_task(aid, variant)
    if row is None or not row["html_path"]:
        raise HTTPException(404, detail="没有这一版的 HTML")
    try:
        p = safe_file(row["html_path"], settings.output_dir)
    except UnsafePath as exc:
        raise HTTPException(403, detail="成稿文件路径非法") from exc
    pv = p.parent / f"{p.stem}_preview.html"
    target = p
    if pv.exists():
        try:
            target = safe_file(pv, settings.output_dir)
        except UnsafePath:
            target = p
    html = target.read_text(encoding="utf-8")
    # ★ 预览页是**第三方/LLM 生成的 HTML**：必须禁用脚本，否则同源 iframe
    #   里的 <script> 能读 localStorage 里的登录令牌（存储型 XSS）。
    #   sandbox 指令不给 allow-scripts；frame-ancestors 'self' 允许本站 iframe。
    return HTMLResponse(html, headers={
        "Content-Security-Policy": (
            "sandbox; default-src 'none'; "
            "img-src http: https: data:; "
            "style-src 'unsafe-inline' http: https:; "
            "font-src http: https: data:; media-src http: https:; "
            "frame-ancestors 'self'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    })


@router.get("/files/{aid}/{variant}/{kind}")
def download(aid: int, variant: int, kind: str) -> FileResponse:
    if kind not in ("html", "md"):
        raise HTTPException(400, detail="kind 只能是 html / md")
    row = db.get_task(aid, variant)
    if row is None:
        raise HTTPException(404, detail="找不到该版本")
    raw = row["html_path"] if kind == "html" else row["md_path"]
    if not raw:
        raise HTTPException(404, detail="文件不存在")
    try:
        p = safe_file(raw, settings.output_dir)
    except UnsafePath as exc:
        raise HTTPException(403, detail="成稿文件路径非法") from exc
    return FileResponse(p, filename=p.name,
                        media_type="text/html; charset=utf-8" if kind == "html"
                        else "text/markdown; charset=utf-8")
