"""把当天（及未合并的历史）单篇草稿合并成**一条多图文**，并排上定时发表。

## 一次合并做四件事

  1. 选稿：该号「已进草稿箱、未合并过、非重复稿、非养号稿、在窗口期内」的稿件，
     按稿分排序；养号稿永不进合并 —— 它是零链接的独立单篇，等带链接的发完再单独发；
  2. 读实际单篇草稿并逐篇审查，建一条多图文草稿；
  3. 回读并按篇序核实新稿，将绑定与定时发表一起落库；
  4. 核实并登记成功后才删原单篇草稿。

## 幂等

`merge_batches` 的 `UNIQUE(account_id, merge_date)` 是硬保险：同号同日只能合并
一次。没有它，5 分钟一轮的调度器会把同一批稿子反复合进不同草稿，而原稿已经
被删掉了 —— 这是不可恢复的事故。

## 选稿为什么不用「今天」

用户要求「超出 N 篇的留到次日」。如果用 `updated_at >= 今天0点` 选稿，次日的
窗口里就再也看不到昨天的稿，那些被留下的稿会永久漏发。所以选稿口径是
**最近 `PUBLISH_MERGE_WINDOW_DAYS` 天内、还没被任何批次合并过**的稿件，
按稿分降序选取。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from config.settings import settings
from core import db
from core.db import DraftSource
from core.log import log as _log
from publishers import mp_draft, mp_draft_multi
from publishers.mp_draft_multi import MultiItem
from publishers.mp_editor_snapshot import (
    EditorSnapshot,
    SnapshotError,
    read_draft_snapshot,
    valid_draft_id,
)
from publishers.mp_link_targets import LinkError
from publishers.mp_publish_links import audit_item, item_binding, task_source
from publishers.mp_session import MPAccount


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
    # 平台侧已删除、本地仍记 drafted 的候选草稿 id（只读筛出，不改本地状态）
    stale_drafts: list[str] = field(default_factory=list)
    message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "status": self.status,
            "account_id": self.account_id, "account_name": self.account_name,
            "item_count": self.item_count,
            "merged_appmsgid": self.merged_appmsgid,
            "schedule_id": self.schedule_id,
            "deleted": list(self.deleted), "errors": list(self.errors),
            "titles": list(self.titles), "stale_drafts": list(self.stale_drafts),
            "message": self.message,
        }

    def __bool__(self) -> bool:
        return self.ok


def local_today() -> str:
    """本地日期 `YYYY-MM-DD`。批次按本地日期分组，跨零点不会误判成同一天。"""
    return time.strftime("%Y-%m-%d")


def merge_mode() -> str:
    """自动合并稿的发送方式：mass=群发（推全部粉丝），其余一律按发表。"""
    mode = str(getattr(settings, "publish_merge_mode", "publish") or "").strip().lower()
    return "mass" if mode == "mass" else "publish"


@dataclass(frozen=True)
class MergeCandidate:
    task_id: int
    appmsgid: str


def collect_candidates(acct: MPAccount, *, limit: int,
                       window_days: int = 3) -> list[MergeCandidate]:
    """从该号的投递记录定位候选稿，按稿分排序，截断后其余稿留待次日。"""
    acct_id = int(acct.id or 0)
    done = db.merged_task_ids(days=max(7, int(window_days) + 2))
    out: list[MergeCandidate] = []
    for row in db.drafted_for_merge(window_days=window_days):
        tid = int(row["id"])
        if tid in done:
            continue
        appmsgid = db.parse_pushed(row["pushed_accounts"]).get(acct_id, "")
        if not appmsgid or not str(row["new_title"] or row["src_title"] or "").strip():
            continue  # 历史裸号 ID 无法定位到实际稿件
        out.append(MergeCandidate(tid, appmsgid))
        if len(out) >= max(1, int(limit)):
            break
    return out


def _read_candidates(acct: MPAccount, cands: list[MergeCandidate]
                     ) -> tuple[list[EditorSnapshot], list[DraftSource]]:
    account_id = int(acct.id or 0)
    snapshots, sources = [], []
    if len({cand.appmsgid for cand in cands}) != len(cands):
        raise SnapshotError("同一原稿关联了多个候选篇目")
    for i, cand in enumerate(cands, 1):
        try:
            source = task_source(account_id, cand.appmsgid, cand.task_id)
            snapshot = read_draft_snapshot(acct, cand.appmsgid)
            if (snapshot.account_id != account_id or snapshot.appmsgid != cand.appmsgid
                    or len(snapshot.items) != 1 or snapshot.active_index != 0):
                raise SnapshotError("无法核实原稿是该账号的指定单篇")
            item = snapshot.items[0]
            audit_item(item, source, active=snapshot)
            if item.source_url:
                raise SnapshotError("尚不能确认合并时能保留阅读原文")
        except (SnapshotError, LinkError) as exc:
            raise SnapshotError(f"候选第 {i} 篇：{exc}") from None
        snapshots.append(snapshot)
        sources.append(source)
    return snapshots, sources


def _verify_merged(acct: MPAccount, appmsgid: str, originals: list[EditorSnapshot],
                   sources: list[DraftSource]) -> EditorSnapshot:
    live = read_draft_snapshot(acct, appmsgid)
    if (live.account_id != int(acct.id or 0) or live.appmsgid != appmsgid
            or len(live.items) != len(originals)):
        raise SnapshotError("合并稿的账号、草稿或篇数与候选不一致")
    for i, (item, original, source) in enumerate(zip(live.items, originals, sources, strict=True)):
        try:
            if item.comparison() != original.items[0].comparison():
                raise SnapshotError("回读内容与原稿不一致或顺序有变")
            audit_item(item, source, active=live if i == live.active_index else None)
        except (SnapshotError, LinkError) as exc:
            raise SnapshotError(f"第 {i + 1} 篇：{exc}") from None
    return live


def _attach_covers(acct: MPAccount, items: list[MultiItem]) -> None:
    """按草稿 id 回填封面；第 0 篇没有封面时按标题生成一张。"""
    covers: dict[str, str] = {}
    try:
        covers = mp_draft.list_draft_covers(acct)
    except Exception:  # noqa: BLE001 - 没封面不阻断，不记录原始请求
        _log("  ! 无法读取草稿封面")
    for it in items:
        it.cover_url = covers.get(it.source_appmsgid, "") or ""
    if items and not items[0].cover_url:
        try:
            from publishers import dispatch

            items[0].cover_url = dispatch._fallback_cover(
                acct, items[0].title, items[0].digest) or ""
        except Exception:  # noqa: BLE001
            _log("  ! 头条封面生成失败（将无封面）")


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


def _record_failed_merge(result: MergeResult, day: str, sources: list[DraftSource]) -> None:
    """已尝试建稿的失败占住今日批次，避免下轮重复创建。"""
    result.status = "failed"
    try:
        db.create_merge_batch(
            account_id=result.account_id, merge_date=day, item_count=len(sources),
            source_task_ids=",".join(str(src.task_id) for src in sources),
            source_appmsgids=",".join(src.appmsgid for src in sources),
            merged_appmsgid=result.merged_appmsgid, status="failed")
    except Exception:  # noqa: BLE001 - 原稿仍保留
        result.errors.append("无法登记失败批次，请人工核对")


def _create_and_schedule(acct: MPAccount, result: MergeResult, day: str, items: list[MultiItem],
                         originals: list[EditorSnapshot], sources: list[DraftSource], *,
                         due_at: float, notify: bool,
                         mode: str = "publish") -> tuple[str, EditorSnapshot]:
    try:
        created = mp_draft_multi.create_multi_draft(acct, items)
    except Exception:  # noqa: BLE001 - 可能已经建稿，不自动再建
        raise SnapshotError("建多图文草稿异常，结果请人工核对") from None
    if not created.ok:
        raise SnapshotError("建多图文草稿未成功")
    draft = str(created.media_id or "")
    if not valid_draft_id(draft) or any(draft == src.appmsgid for src in sources):
        raise SnapshotError("无法核实新建草稿 ID 与原稿不同")
    result.merged_appmsgid = draft
    live = _verify_merged(acct, draft, originals, sources)
    try:
        binding = item_binding(live, sources)
        result.schedule_id = db.create_bound_merge_schedule(
            account_id=result.account_id, merge_date=day, appmsgid=draft,
            due_at=due_at, title=live.items[0].title, notify=notify,
            sources=sources, item_binding=binding,
            mode=mode, confirm_mass=(mode == "mass"))
    except db.DraftSourceChanged as exc:
        raise SnapshotError(str(exc)) from None
    except Exception:  # noqa: BLE001 - 不暴露快照或数据库细节
        raise SnapshotError("无法登记合并稿的逐篇绑定和定时任务") from None
    if not result.schedule_id:
        raise SnapshotError("登记合并稿及定时任务冲突")
    return binding, live


def _original_unchanged(acct: MPAccount, original: EditorSnapshot, result: MergeResult) -> bool:
    draft = original.appmsgid
    try:
        if read_draft_snapshot(acct, draft) == original:
            return True
    except SnapshotError:
        pass
    result.errors.append(f"原草稿 {draft} 已变化或无法核实，已保留")
    return False


def _check_cleanup_binding(result: MergeResult, sources: list[DraftSource], binding: str) -> None:
    try:
        ready = db.merge_cleanup_ready(
            result.account_id, result.merged_appmsgid, result.schedule_id,
            sources=sources, item_binding=binding)
    except Exception:  # noqa: BLE001 - 读不到绑定就不删
        raise SnapshotError("无法核对合并排程和原稿归属") from None
    # pending=排程还没被领取；posted=已点击/已发出。两种都允许删原稿：
    # 已发出的稿删原稿只是清理，不能因为排程先一步被同步发表线程领取就中止。
    if ready not in ("pending", "posted"):
        raise SnapshotError("原稿归属或合并排程已变化")


def _merged_unchanged(acct: MPAccount, merged: EditorSnapshot) -> bool:
    try:
        return read_draft_snapshot(acct, merged.appmsgid) == merged
    except SnapshotError:
        return False


def _delete_originals(acct: MPAccount, originals: list[EditorSnapshot], merged: EditorSnapshot,
                      result: MergeResult, sources: list[DraftSource], binding: str) -> None:
    # 先读完再查整批归属，避免读到次篇时才发现不应清理首篇。
    candidates = [original for original in originals if _original_unchanged(acct, original, result)]
    _check_cleanup_binding(result, sources, binding)
    for original in candidates:
        if len(originals) > 1:
            # 多篇检查或前次删除可能耗时，紧邻删除时再查本篇。
            unchanged = _original_unchanged(acct, original, result)
            _check_cleanup_binding(result, sources, binding)
            if not unchanged:
                continue
        # 回读后的合并稿也可能被改；临删前还没改才允许删原稿。
        if not _merged_unchanged(acct, merged):
            raise SnapshotError("合并稿在核实后已变化或无法核实")
        draft = original.appmsgid
        try:
            deleted = mp_draft.delete_draft(acct, draft)
            if deleted.ok:
                result.deleted.append(draft)
                continue
        except Exception:  # noqa: BLE001 - 不记录请求或响应详情
            pass
        result.errors.append(f"原草稿 {draft} 删除未确认")


def _live_candidates(acct: MPAccount, cands: list[MergeCandidate]
                     ) -> tuple[list[MergeCandidate], list[MergeCandidate]]:
    """按草稿列表接口把候选分成「还在箱里」和「平台已删」两堆。

    2026-11-30 事故：本地 `rewrite_tasks` 仍记 `status='drafted'`，可平台侧
    草稿已被删除（11 号 `100000145`、15 号 `100000128`、6 号 `100000809`）。
    这类草稿打开编辑页只会得到 `系统错误(320003)` 空白页，读快照必然超时；
    如果把它当普通候选，该号每天合并都会 failed 并推飞书，而且坏稿要等
    `PUBLISH_MERGE_WINDOW_DAYS` 天滑出窗口才停 —— 典型的「毒丸候选」。

    列表接口读不到、或没能翻到底时**不筛**：证明不了「已删除」就不能丢稿。
    被筛掉的候选本地状态不动，留给人看；只在日志里记草稿 id，不记标题。
    """
    try:
        box, complete = mp_draft.list_draft_ids(acct)
    except Exception:  # noqa: BLE001 - 读不到列表就按原样全试
        _log("  · 无法读取草稿箱列表，候选不做过期过滤")
        return cands, []
    if not complete:
        _log("  · 草稿箱列表未翻到底，候选不做过期过滤")
        return cands, []
    live = [c for c in cands if c.appmsgid in box]
    gone = [c for c in cands if c.appmsgid not in box]
    for c in gone:
        _log(f"  · 候选草稿 {c.appmsgid} 已不在草稿箱，本次跳过（task={c.task_id}）")
    return live, gone


def merge_today(acct: MPAccount, *, limit: int, due_at: float,
                notify: bool = True, window_days: int = 3,
                dry_run: bool = False) -> MergeResult:
    """逐篇读审原稿，回读多图文并登记定时成功后才允许删原稿。"""
    r = MergeResult(account_id=int(acct.id or 0), account_name=acct.name or "")
    today = local_today()
    mode = merge_mode()
    if not dry_run and mode == "mass":
        if not bool(getattr(settings, "publish_allow_mass", False)):
            r.status, r.message = "failed", "群发开关 PUBLISH_ALLOW_MASS 未开启，已停止合并"
            return r
        try:
            if db.mass_on_day(r.account_id, due_at):
                r.status, r.message = "skipped", f"{acct.label} 今天已有群发任务"
                return r
        except Exception:  # noqa: BLE001 - 读不到就不合并，避免重复群发
            r.status, r.message = "failed", "无法确认今天是否已有群发任务"
            return r
    try:
        if db.get_merge_batch(r.account_id, today) is not None:
            r.status, r.message = "skipped", f"{acct.label} 今天已合并过"
            return r
        cands = collect_candidates(acct, limit=limit, window_days=window_days)
    except Exception:  # noqa: BLE001
        r.status, r.message = "failed", "无法读取合并批次或候选稿件"
        return r
    if not cands:
        r.status, r.message = "skipped", f"{acct.label} 没有可合并的稿件"
        return r

    cands, gone = _live_candidates(acct, cands)
    r.stale_drafts = [c.appmsgid for c in gone]
    if not cands:
        r.status = "skipped"
        r.message = (f"{acct.label} 的候选草稿已不在草稿箱"
                     f"（{len(gone)} 篇），本次不合并")
        return r

    try:
        originals, sources = _read_candidates(acct, cands)
    except SnapshotError as exc:
        r.status, r.message = "failed", str(exc)
        return r
    r.item_count = len(originals)
    r.titles = [snap.items[0].title for snap in originals]
    if dry_run:
        r.ok, r.status = True, "dry_run"
        r.message = f"{acct.label} 有 {r.item_count} 篇通过只读预检"
        return r

    items = [MultiItem(title=item.title, content=item.content, digest=item.digest,
                       author=item.author, source_appmsgid=src.appmsgid, task_id=src.task_id)
             for item, src in zip((snap.items[0] for snap in originals), sources, strict=True)]
    _attach_covers(acct, items)
    ori_day = bool(ori_today(str(acct.bizuin or acct.name or ""), today))
    ori_applied = False
    if ori_day and db.claim_original(
            sources[0].task_id, article_id=sources[0].article_id,
            account_id=r.account_id, merge_date=today):
        items[0].extra["applyori"] = "1"
        ori_applied = True
    try:
        binding, live = _create_and_schedule(acct, r, today, items, originals, sources,
                                             due_at=due_at, notify=notify, mode=mode)
    except SnapshotError as exc:
        r.message = f"{exc}；原单篇草稿已保留"
        _record_failed_merge(r, today, sources)
        return r

    try:
        _delete_originals(acct, originals, live, r, sources, binding)
    except SnapshotError as exc:
        r.status, r.message = "failed", f"{exc}；已停止清理剩余原稿，请核对合并任务"
        return r
    r.ok, r.status = True, "merged"
    ori_note = ("，今日原创" if ori_applied else
                "，今日原创跳过（该成稿已声明过）" if ori_day else "")
    r.message = (f"{acct.label} 已合并 {len(items)} 篇 → 草稿 {r.merged_appmsgid}"
                 f"，删原稿 {len(r.deleted)} 篇，定时 {r.schedule_id}"
                 + ("，群发" if mode == "mass" else "") + ori_note)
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
