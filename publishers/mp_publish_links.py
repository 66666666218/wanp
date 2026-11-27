"""按实际账号、稿件和篇序绑定可信来源；只审查，不改写待发表内容。"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from sqlite3 import Row

from core import db
from publishers.mp_editor_snapshot import EditorItem, EditorSnapshot, valid_draft_id
from publishers.mp_link_targets import LinkAudit, LinkError


@dataclass(frozen=True)
class ItemSource:
    task_id: int
    appmsgid: str
    article_id: int
    links: tuple[str, ...]


def task_source(account_id: int, appmsgid: str, task_id: int) -> ItemSource:
    """历史裸号 ID、通用 draft_media_id 和调用方传来的白名单均不是证据。"""
    try:
        row = db.task_by_id(task_id)
        if row is None or account_id <= 0 or not valid_draft_id(appmsgid):
            raise LinkError("找不到本篇可核实的来源任务")
        raw = row["pushed_accounts"]
        # parse_pushed 保留最后一次同号记录；异常的重复记录不作为可信绑定。
        matches = [p for p in (raw or "").split(",") if account_id in db.parse_pushed(p)]
        if len(matches) != 1 or db.parse_pushed(raw).get(account_id) != appmsgid:
            raise LinkError("来源任务未绑定到此账号的草稿")
        return ItemSource(task_id, appmsgid, int(row["article_id"] or 0),
                          tuple(db.my_links_of(row) or ()))
    except LinkError:
        raise
    except Exception:  # noqa: BLE001 - 不暴露 DB 或 redian 异常中的原始地址
        raise LinkError("无法读取本篇可信来源") from None


def audit_item(item: EditorItem, source: ItemSource | None, *,
               active: EditorSnapshot | None = None) -> None:
    audit = LinkAudit(source.links if source else ())
    audit.text(item.title, "标题")
    audit.text(item.digest, "摘要")
    audit.text(item.author, "作者")
    audit.body(item.content)
    if item.source_url:
        audit.destination(item.source_url, "阅读原文")
    if active is not None:
        audit.body(active.active_content)
        audit.body(active.active_title, field="标题")


def item_binding(snapshot: EditorSnapshot, sources: Sequence[ItemSource]) -> str:
    """只在已审且创建后读回相符时持久化；发表时重新从实际内容计算。"""
    def digest(item: EditorItem) -> str:
        body = json.dumps(item.comparison(), ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    return json.dumps({
        "version": 1,
        "account": snapshot.account_id,
        "draft": snapshot.appmsgid,
        "items": [[src.task_id, src.appmsgid, src.article_id, digest(item)]
                  for src, item in zip(sources, snapshot.items, strict=True)],
    }, ensure_ascii=True, separators=(",", ":"))


def _merge_sources(snapshot: EditorSnapshot, batch: Row, schedule: Row | None) -> list[ItemSource]:
    drafts = str(batch["source_appmsgids"] or "").split(",")
    tasks = str(batch["source_task_ids"] or "").split(",")
    count = len(snapshot.items)
    if not batch["item_binding"]:
        raise LinkError("合并批次缺少已验证的逐篇绑定")
    if (schedule is None or int(batch["schedule_id"] or 0) != int(schedule["id"])
            or batch["status"] != "scheduled" or schedule["created_by"] != "merge_scheduler"
            or schedule["source_task_ids"] != batch["source_task_ids"]):
        raise LinkError("合并稿与定时任务的来源不一致")
    if (not (count == int(batch["item_count"]) == len(drafts) == len(tasks))
            or len(set(drafts)) != count or len(set(tasks)) != count
            or not all(valid_draft_id(t) for t in (*tasks, *drafts))
            or snapshot.appmsgid in drafts or int(schedule["task_id"] or 0) != int(tasks[0])):
        raise LinkError("合并稿的篇数、顺序或来源不一致")
    sources = []
    for i, (task, draft) in enumerate(zip(tasks, drafts, strict=True), 1):
        try:
            sources.append(task_source(snapshot.account_id, draft, int(task)))
        except LinkError as exc:
            raise LinkError(f"第 {i} 篇：{exc}") from None
    return sources


def _sources(snapshot: EditorSnapshot, task_id: int, schedule_id: int
             ) -> tuple[Sequence[ItemSource | None], Row | None]:
    schedule = db.get_schedule(schedule_id) if schedule_id else None
    if schedule_id:
        if (schedule is None or schedule["account_id"] != snapshot.account_id
                or schedule["appmsgid"] != snapshot.appmsgid
                or (task_id and task_id != schedule["task_id"])):
            raise LinkError("定时任务的账号或草稿关联不符")
        task_id = int(schedule["task_id"] or 0)
    batches = db.merge_batches_for_draft(snapshot.account_id, snapshot.appmsgid)
    if len(batches) > 1:
        raise LinkError("无法唯一确认该稿对应的合并批次")
    batch = batches[0] if batches else None
    if batch is not None:
        return _merge_sources(snapshot, batch, schedule), batch
    if (len(snapshot.items) != 1 or
            (schedule is not None and (schedule["source_task_ids"] or
                                       schedule["created_by"] == "merge_scheduler"))):
        raise LinkError("找不到该合并稿的可信逐篇来源")
    if not task_id:
        return (None,), None  # 独立单篇；只允许快照中没有任何外链
    try:
        return (task_source(snapshot.account_id, snapshot.appmsgid, task_id),), None
    except LinkError as exc:
        raise LinkError(f"第 1 篇：{exc}") from None


def audit_snapshot(snapshot: EditorSnapshot, *, task_id: int = 0,
                   schedule_id: int = 0) -> tuple[int, ...]:
    """全批通过才返回逐篇文章 ID，供已验证的实际内容授权使用。"""
    try:
        sources, batch = _sources(snapshot, task_id, schedule_id)
        for i, (item, source) in enumerate(zip(snapshot.items, sources, strict=True)):
            try:
                audit_item(item, source, active=snapshot if i == snapshot.active_index else None)
            except LinkError as exc:
                raise LinkError(f"第 {i + 1} 篇：{exc}") from None
        bound = tuple(source for source in sources if source is not None)
        if batch is not None and batch["item_binding"] != item_binding(snapshot, bound):
            raise LinkError("合并稿已改动或顺序有变，与已验证的逐篇绑定不符")
        return tuple(source.article_id if source else 0 for source in sources)
    except LinkError:
        raise
    except Exception:  # noqa: BLE001 - 库、回源或解析异常不能放行
        raise LinkError("无法完成可信来源与逐篇内容的核对") from None
