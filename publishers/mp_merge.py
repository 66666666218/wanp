"""把当天（及未合并的历史）单篇草稿合并成**一条多图文**，并排上定时发表。

## 一次合并做四件事

  1. 选稿：该号「已进草稿箱、未合并过、非重复稿、在窗口期内」的稿件，按稿分排序；
  2. 建一条多图文草稿（`mp_draft_multi`）；
  3. **删掉被合并的原单篇草稿**（避免后台出现两份、也省草稿箱 100 条上限）；
  4. 为这条多图文建一条定时发表（默认今天 08:00，首条带「群发通知」）。

## 幂等

`merge_batches` 的 `UNIQUE(account_id, merge_date)` 是硬保险：同号同日只能合并
一次。没有它，5 分钟一轮的调度器会把同一批稿子反复合进不同草稿，而原稿已经
被删掉了 —— 这是不可恢复的事故。

## 选稿为什么不用「今天」

用户要求「超出 N 篇的留到次日」。如果用 `updated_at >= 今天0点` 选稿，次日的
窗口里就再也看不到昨天的稿，那些被留下的稿会永久漏发。所以选稿口径是
**最近 `PUBLISH_MERGE_WINDOW_DAYS` 天内、还没被任何批次合并过**的稿件，
按 `updated_at` 升序（老的先发，避免积压）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config.settings import settings
from core import db
from core.log import log as _log
from publishers import mp_draft, mp_draft_multi
from publishers.mp_draft_multi import MultiItem
from publishers.mp_session import MPAccount

#: 单篇取草稿原文时，编辑接口返回的字段大小写历史上两种都出现过
#: （`main.cmd_cover` 用 `Title/Content`，`mp_publish.verify_draft` 用 `title`），
#: 这里统一归一化，别赌某一种。
_FIELD_ALIASES = {
    "title": ("title", "Title"),
    "content": ("content", "Content"),
    "digest": ("digest", "Digest"),
    "author": ("author", "Author"),
}


@dataclass
class MergeResult:
    ok: bool = False
    status: str = ""            # merged / skipped / failed / dry_run
    account_id: int = 0
    account_name: str = ""
    item_count: int = 0
    merged_appmsgid: str = ""
    schedule_id: int = 0
    deleted: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "status": self.status,
            "account_id": self.account_id, "account_name": self.account_name,
            "item_count": self.item_count,
            "merged_appmsgid": self.merged_appmsgid,
            "schedule_id": self.schedule_id,
            "deleted": list(self.deleted), "errors": list(self.errors),
            "titles": list(self.titles), "message": self.message,
        }

    def __bool__(self) -> bool:
        return self.ok


def local_today() -> str:
    """本地日期 `YYYY-MM-DD`。批次按本地日期分组，跨零点不会误判成同一天。"""
    return time.strftime("%Y-%m-%d")


def _pick(item: dict, key: str) -> str:
    for alias in _FIELD_ALIASES.get(key, (key,)):
        v = item.get(alias)
        if v:
            return str(v)
    return ""


def collect_candidates(acct: MPAccount, *, limit: int,
                       window_days: int = 3) -> list[dict]:
    """该号可合并的稿件（已排序、已截断），每项含 appmsgid / task_id / 标题。

    排序：稿分高的在前（第 0 篇决定多图文的头条与封面）；
    截断：只取前 `limit` 篇，**不修改**剩下的那些，它们下一轮/次日还会被选中。
    """
    acct_id = int(acct.id or 0)
    done = db.merged_task_ids(days=max(7, int(window_days) + 2))
    rows = db.drafted_for_merge(window_days=window_days)
    out: list[dict] = []
    for r in rows:
        tid = int(r["id"])
        if tid in done:
            continue
        appmsgid = db.parse_pushed(r["pushed_accounts"]).get(acct_id, "")
        if not appmsgid:
            # 历史裸 id 写法（只有号、没有草稿 id）→ 定位不到那一篇，跳过
            continue
        title = str(r["new_title"] or r["src_title"] or "")
        if not title.strip():
            continue
        out.append({
            "task_id": tid,
            "appmsgid": str(appmsgid),
            "title": title,
            "digest": str(r["digest"] or ""),
            "html_path": str(r["html_path"] or ""),
            "article_id": int(r["article_id"] or 0),
        })
        if len(out) >= max(1, int(limit)):
            break
    return out


def _load_item(acct: MPAccount, cand: dict) -> tuple[MultiItem | None, str]:
    """取一篇的内容（草稿箱优先，其次库里的 html）。返回 (item, 错误)。"""
    item = mp_draft.get_draft_item(acct, cand["appmsgid"])
    if item:
        title = _pick(item, "title") or cand["title"]
        content = _pick(item, "content")
        if title.strip() and content.strip():
            return MultiItem(
                title=title, content=content,
                digest=_pick(item, "digest") or cand["digest"],
                author=_pick(item, "author"),
                source_appmsgid=cand["appmsgid"], task_id=int(cand["task_id"]),
            ), ""
    # 草稿箱读不到原文 → 用库里的成稿文件兜底
    if cand["html_path"]:
        try:
            html = Path(cand["html_path"]).read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            html = ""
        if html.strip():
            return MultiItem(
                title=cand["title"], content=html, digest=cand["digest"],
                source_appmsgid=cand["appmsgid"], task_id=int(cand["task_id"]),
            ), ""
    return None, f"草稿 {cand['appmsgid']} 取不到标题/正文"


def _attach_covers(acct: MPAccount, items: list[MultiItem]) -> None:
    """按草稿 id 回填封面；第 0 篇没有封面时按标题生成一张。"""
    covers: dict[str, str] = {}
    try:
        covers = mp_draft.list_draft_covers(acct)
    except Exception as e:  # noqa: BLE001 - 没封面不阻断
        _log(f"  ! 读草稿封面失败: {type(e).__name__}: {e}")
    for it in items:
        it.cover_url = covers.get(it.source_appmsgid, "") or ""
    if items and not items[0].cover_url:
        try:
            from publishers import dispatch

            items[0].cover_url = dispatch._fallback_cover(
                acct, items[0].title, items[0].digest) or ""
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 头条封面生成失败(将无封面): {type(e).__name__}: {e}")


def ori_today(bizuin: str, today: str | None = None) -> bool:
    """今天是不是本号的「原创声明日」（用户指令 2026-11-27：每周随机两天发原创）。

    哪两天用「号 bizuin + 年 + 周号」做稳定种子随机 —— 同一周内每次跑结果一致
    （不会上午声明下午又变），不同号、不同周互不相同。天数取
    `PUBLISH_ORI_PER_WEEK`（默认 2），夹在 0..7。
    """
    import random as _random

    d = _parse_day(today or local_today())
    iso = d.isocalendar()
    n = max(0, min(7, int(settings.publish_ori_per_week)))
    if n == 0:
        return False
    rnd = _random.Random(f"ori:{bizuin}:{iso[0]}:w{iso[1]}")
    days = set(rnd.sample(range(7), n))
    return d.weekday() in days


def _parse_day(s: str):
    """'YYYY-MM-DD' → date（merge_today 内部日期口径统一走这里）。"""
    import datetime as _dt

    return _dt.date.fromisoformat(s)


def merge_today(acct: MPAccount, *, limit: int, due_at: float,
                notify: bool = True, window_days: int = 3,
                dry_run: bool = False) -> MergeResult:
    """把一个号今天该合的多图文建好、删原稿、排定时。"""
    r = MergeResult(account_id=int(acct.id or 0), account_name=acct.name or "")
    today = local_today()

    if db.get_merge_batch(int(acct.id or 0), today) is not None:
        r.status, r.message = "skipped", f"{acct.label} 今天已合并过"
        return r

    cands = collect_candidates(acct, limit=limit, window_days=window_days)
    if not cands:
        r.status, r.message = "skipped", f"{acct.label} 没有可合并的稿件"
        return r

    items: list[MultiItem] = []
    for cand in cands:
        it, err = _load_item(acct, cand)
        if it is None:
            r.errors.append(err)
            continue
        items.append(it)
    if not items:
        r.status = "failed"
        r.message = "所有候选稿件都取不到正文"
        return r

    _attach_covers(acct, items)
    # 原创声明周配额（用户指令：每周随机两天发原创）—— 命中才给首篇置 applyori=1。
    # extra 会覆盖每篇模板字段（applyori0 → applyori{i}）。
    ori_applied = ori_today(str(acct.bizuin or acct.name or ""), today)
    if ori_applied:
        items[0].extra = {**(items[0].extra or {}), "applyori": "1"}
    r.item_count = len(items)
    r.titles = [it.title for it in items]

    if dry_run:
        r.ok = True
        r.status = "dry_run"
        r.message = (f"{acct.label} 将合并 {len(items)} 篇："
                     + " / ".join(t[:20] for t in r.titles))
        return r

    res = mp_draft_multi.create_multi_draft(acct, items)
    if not res.ok:
        r.status = "failed"
        r.message = f"建多图文草稿失败: {res.step}: {res.error}"
        try:
            db.create_merge_batch(
                account_id=int(acct.id or 0), merge_date=today,
                item_count=len(items), source_task_ids=",".join(str(i.task_id) for i in items),
                source_appmsgids=",".join(i.source_appmsgid for i in items),
                status="failed")
        except Exception:  # noqa: BLE001
            pass
        return r

    r.merged_appmsgid = str(res.media_id or "")
    batch_id = db.create_merge_batch(
        account_id=int(acct.id or 0), merge_date=today, item_count=len(items),
        source_task_ids=",".join(str(i.task_id) for i in items),
        source_appmsgids=",".join(i.source_appmsgid for i in items),
        merged_appmsgid=r.merged_appmsgid, status="merged")

    # 排定时：发表在先，删原稿在后 —— 万一发表任务建不出来，原稿还在，明天还能重来
    first = items[0]
    sid = db.create_schedule(
        account_id=int(acct.id or 0), appmsgid=r.merged_appmsgid, due_at=due_at,
        task_id=int(first.task_id), article_id=0, html_path="",
        title=first.title, mode="publish", notify=notify,
        source_task_ids=",".join(str(i.task_id) for i in items),
        created_by="merge_scheduler")
    r.schedule_id = sid
    if batch_id:
        db.mark_merge_batch(batch_id, status="scheduled" if sid else "merged",
                            schedule_id=sid)
    if not sid:
        r.errors.append("定时发表没建起来（同一草稿已有在途任务或库冲突）")

    # 原单篇：多图文已经建成才删，一篇失败不影响其它篇
    for it in items:
        if not it.source_appmsgid or it.source_appmsgid == r.merged_appmsgid:
            continue
        try:
            d = mp_draft.delete_draft(acct, it.source_appmsgid)
        except Exception as e:  # noqa: BLE001
            r.errors.append(f"删 {it.source_appmsgid} 异常: {type(e).__name__}: {e}")
            continue
        if d.ok:
            r.deleted.append(it.source_appmsgid)
        else:
            r.errors.append(f"删 {it.source_appmsgid} 失败: {d.error}")

    r.ok = True
    r.status = "merged"
    r.message = (f"{acct.label} 已合并 {len(items)} 篇 → 草稿 {r.merged_appmsgid}"
                 f"，删原稿 {len(r.deleted)} 篇"
                 + (f"，定时 {r.schedule_id}" if sid else "")
                 + ("，今日原创" if ori_applied else ""))
    _log(f"  · 多图文合并: {r.message}")
    return r


def merge_all(*, limit: int, due_at: float, notify: bool = True,
              window_days: int = 3, account_id: int = 0,
              dry_run: bool = False) -> list[MergeResult]:
    """给启用号（或指定号）各合并一条。单号失败不影响其它号。

    ★ 自动流程只碰「全自动发表」组（2026-11-27 逐号真发表实测圈出）：
      `PUBLISH_AUTO_TAG`（默认 `全自动发表`）非空时，只合并带该标签的号 ——
      需扫码组（号1/2/4/8）发表会被平台扫码墙拦，不能进自动流程。
      显式指定 account_id 时不过滤（人工操作不设限）。
    """
    from publishers import mp_store

    if account_id:
        acct = mp_store.get(int(account_id))
        if acct is None:
            r = MergeResult(account_id=int(account_id), status="failed",
                            message=f"账号 id={account_id} 不存在")
            return [r]
        accts = [acct]
    else:
        accts = list(mp_store.list_enabled())
        auto_tag = str(getattr(settings, "publish_auto_tag", "") or "").strip()
        if auto_tag:
            tagged = [a for a in accts if auto_tag in (a.tags or "")]
            skipped = len(accts) - len(tagged)
            accts = tagged
            if skipped and not dry_run:
                _log(f"  · 自动合并: 跳过 {skipped} 个非「{auto_tag}」标签的号"
                     "（未逐号实测免扫码前不进自动流程）")

    out: list[MergeResult] = []
    for acct in accts:
        try:
            out.append(merge_today(
                acct, limit=limit, due_at=due_at, notify=notify,
                window_days=window_days, dry_run=dry_run))
        except Exception as e:  # noqa: BLE001 - 单号炸了不能拖垮其它号
            out.append(MergeResult(
                account_id=int(acct.id or 0), account_name=acct.name or "",
                status="failed", message=f"{type(e).__name__}: {e}"))
    return out


def send_due_of_today() -> float:
    """今天的发表时间点（`PUBLISH_SEND_AT`）；已经过了就顺延 5 分钟。"""
    text = str(getattr(settings, "publish_send_at", "08:00") or "08:00")
    try:
        hh, mm = (int(x) for x in text.strip().split(":", 1))
    except (TypeError, ValueError):
        hh, mm = 8, 0
    now = time.localtime()
    due = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hh, mm, 0, 0, 0, -1))
    return due if due > time.time() else time.time() + 300
