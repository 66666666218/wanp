"""每日合并多图文测试（全离线：不建真草稿、不发表、不删后台任何东西）。

覆盖四类最要紧的事：
  1. 多图文表单拼装（`count/articlenum`、字段名+序号、`req.idx_infos`）；
  2. 选稿口径（多号各取各的、超窗口不捞、已合并的排除、limit 截断）；
  3. 幂等与"失败不删原稿"（删原稿不可逆，这是最贵的一条）；
  4. 调度器与开关闸门（默认关、未到点不动手）。
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from config.settings import settings
from core import db
from core.db import DraftSource
from publishers import mp_draft_multi
from publishers.mp_draft import DraftResult
from publishers.mp_draft_multi import MultiItem
from publishers.mp_editor_snapshot import EditorItem, EditorSnapshot, SnapshotError
from publishers.mp_merge import MergeResult
from publishers.mp_session import MPAccount

DAY = 86400


# ---------------------------------------------------------------- fixtures
@pytest.fixture()
def merge_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    # 本机 .env 可能已切到群发；合并用例默认按发表跑，群发用例自己覆盖。
    monkeypatch.setattr(settings, "publish_merge_mode", "publish")
    return tmp_path


@pytest.fixture()
def acct():
    return MPAccount(id=1, name="号A", token="tk", bizuin="111")


def _add_task(*, task_id: int, account_id: int, appmsgid: str,
              title: str = "标题", pushed_bare: bool = False,
              dup: str = "", status: str = "drafted", my_links: str = "",
              age_days: float = 0.0, orig_score: float = 10.0,
              kind: str = "resource") -> int:
    """插一条已投草稿的成稿行。`pushed_bare` = 老库里只有号没有草稿 id 的写法。"""
    pushed = str(account_id) if pushed_bare else f"{account_id}:{appmsgid}"
    ts = time.time() - age_days * DAY
    with db.session() as c:
        c.execute(
            "INSERT INTO rewrite_tasks (id, article_id, variant_no, new_title, "
            "src_title, html_path, status, dup, pushed_accounts, draft_media_id, "
            "orig_score, flavor_score, created_at, updated_at, my_links, kind) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(task_id), -int(task_id), 1, title, title,
             f"outputs/{task_id}/v1.html", status, dup, pushed,
             ("" if pushed_bare else appmsgid),
             float(orig_score), 5.0, ts, ts, my_links, kind),
        )
    return int(task_id)


NEW_DRAFT = "9900"


def _fake_draft(monkeypatch, *, ok: bool = True, change=None):
    """建、读、删全部用本地快照，并在模拟删除时核实绑定已落库。"""
    from publishers import mp_merge

    created: list[list[dict]] = []
    deleted: list[str] = []
    written: dict[int, tuple[EditorItem, ...]] = {}
    calls: dict[str, int] = {}

    def create(acct: MPAccount, items: list[MultiItem], timeout: int = 120) -> DraftResult:
        created.append([it.as_dict() for it in items])
        written[acct.id] = tuple(EditorItem(it.title, it.digest, it.content, it.author)
                                 for it in items)
        return DraftResult(ok=ok, error="" if ok else "模拟失败", media_id=NEW_DRAFT if ok else "")

    def delete(acct: MPAccount, appmsgid: str) -> DraftResult:
        batch = db.get_merge_batch(acct.id, mp_merge.local_today())
        # 排程可能已被群发线程领取并发出，批次随 `finish_schedule` 变 sent。
        assert batch["status"] in ("scheduled", "sent") and batch["item_binding"]
        assert db.get_schedule(batch["schedule_id"])["appmsgid"] == NEW_DRAFT
        deleted.append(appmsgid)
        return DraftResult(ok=True, media_id=appmsgid)

    def read(acct: MPAccount, appmsgid: str) -> EditorSnapshot:
        calls[appmsgid] = calls.get(appmsgid, 0) + 1
        items = (written[acct.id] if appmsgid == NEW_DRAFT else
                 (EditorItem(f"标题{appmsgid}", "", f"<p>正文{appmsgid}</p>"),))
        snap = EditorSnapshot(acct.id, appmsgid, "rev1", items, 0, items[0].content, items[0].title)
        return change(snap, calls[appmsgid]) if change else snap

    monkeypatch.setattr(mp_draft_multi, "create_multi_draft", create)
    monkeypatch.setattr(mp_merge, "read_draft_snapshot", read)
    monkeypatch.setattr(mp_merge.mp_draft, "delete_draft", delete)
    monkeypatch.setattr(mp_merge.mp_draft, "list_draft_covers", lambda a: {
        row["draft_media_id"]: "https://img.example.test/cover.png"
        for row in db.drafted_for_merge()})
    # 默认：本地记 drafted 的稿都还在草稿箱，等价于没有过期候选。
    monkeypatch.setattr(mp_merge.mp_draft, "list_draft_ids",
                        lambda a, limit=500: ({row["draft_media_id"]
                                               for row in db.drafted_for_merge()}, True))
    return created, deleted


# ---------------------------------------------------------------- 1. 表单拼装
def test_build_multi_form_expands_per_item(acct):
    items = [MultiItem(title=f"标{i}", content=f"<p>正文{i}</p>",
                       source_appmsgid=str(1000 + i), task_id=i + 1)
             for i in range(3)]
    form = mp_draft_multi.build_multi_form(acct, items)
    keys = [k for k, _ in form]
    val = dict(form)

    assert val["count"] == val["articlenum"] == "3"
    for i in range(3):
        assert val[f"title{i}"] == f"标{i}"
        assert val[f"content{i}"] == f"<p>正文{i}</p>"
    assert "title3" not in val and "content3" not in val, "不能多出一篇"

    # 全局字段只出现一次
    for k in ("token", "lang", "AppMsgId", "req", "fingerprint", "random"):
        assert keys.count(k) == 1, f"{k} 应该只出现一次"

    import json

    req = json.loads(val["req"])
    assert len(req["idx_infos"]) == 3
    assert req["appmsg_id"] == 0


def test_build_multi_form_update_carries_appmsgid(acct):
    items = [MultiItem(title="A", content="<p>a</p>"),
             MultiItem(title="B", content="<p>b</p>")]
    val = dict(mp_draft_multi.build_multi_form(acct, items, appmsgid="999"))
    import json

    assert val["AppMsgId"] == "999"
    assert json.loads(val["req"])["appmsg_id"] == 999


def test_create_multi_draft_single_item_degrades(monkeypatch, acct):
    seen = {}

    def single(a, title, content, **kw):
        seen.update({"title": title, "content": content, **kw})
        return DraftResult(ok=True, media_id="S1")

    monkeypatch.setattr(mp_draft_multi.mp_draft, "create_draft_http", single)
    r = mp_draft_multi.create_multi_draft(
        acct, [MultiItem(title="唯一", content="<p>x</p>")])
    assert r.ok and r.media_id == "S1"
    assert seen["title"] == "唯一"


@pytest.mark.parametrize("items,frag", [
    ([], "至少要有一篇"),
    ([MultiItem(title="  ", content="<p>x</p>")], "标题为空"),
    ([MultiItem(title="x", content="")], "正文为空"),
    ([MultiItem(title="长" * 65, content="<p>x</p>")], "上限 64"),
])
def test_create_multi_draft_arg_checks(acct, items, frag):
    r = mp_draft_multi.create_multi_draft(acct, items)
    assert not r.ok and frag in r.error


# ---------------------------------------------------------------- 2. 选稿口径
def test_collect_only_own_account(merge_db, acct):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=2, appmsgid="2001")
    cands = mp_merge.collect_candidates(acct, limit=10)
    assert [c.appmsgid for c in cands] == ["1001"]


def test_collect_skips_dup_and_bare_and_stale(merge_db, acct):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")          # 正常
    _add_task(task_id=2, account_id=1, appmsgid="1002", dup="x")  # 重复稿
    _add_task(task_id=3, account_id=1, appmsgid="1003", pushed_bare=True)  # 无草稿id
    _add_task(task_id=4, account_id=1, appmsgid="1004", age_days=10)       # 超窗口
    cands = mp_merge.collect_candidates(acct, limit=10, window_days=3)
    assert [c.appmsgid for c in cands] == ["1001"]


def test_collect_excludes_nurture(merge_db, acct):
    """养号稿不进合并：先发带链接的，养号稿单独一篇再发（用户 2026-11-30 口径）。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002", kind="nurture")
    cands = mp_merge.collect_candidates(acct, limit=10)
    assert [c.appmsgid for c in cands] == ["1001"], "养号稿不能被并进带链接的多图文"


def test_collect_excludes_already_merged(merge_db, acct):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")
    db.create_merge_batch(account_id=1, merge_date="2020-01-01",
                          source_task_ids="1", status="merged")
    cands = mp_merge.collect_candidates(acct, limit=10)
    assert [c.task_id for c in cands] == [2]


def test_collect_orders_by_score_and_truncates(merge_db, acct):
    from publishers import mp_merge

    for i, score in enumerate([1.0, 9.0, 5.0], start=1):
        _add_task(task_id=i, account_id=1, appmsgid=f"100{i}", orig_score=score)
    cands = mp_merge.collect_candidates(acct, limit=2)
    assert [c.task_id for c in cands] == [2, 3], "稿分高的先合"
    # 被截掉的那篇 updated_at 不变，下一轮还能被选中
    row = db.task_by_id(1)
    assert int(row["id"]) == 1


# ---------------------------------------------------------------- 3. 幂等 / 删稿
def test_merge_today_builds_batch_and_schedule(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    _add_task(task_id=2, account_id=1, appmsgid="1002", title="乙")
    created, deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(settings, "publish_notify_first", True)

    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok and r.status == "merged" and r.item_count == 2
    assert created and len(created[0]) == 2
    assert sorted(deleted) == ["1001", "1002"], "成功才删原稿"

    batch = db.get_merge_batch(1, mp_merge.local_today())
    assert batch is not None and batch["status"] == "scheduled"
    assert batch["source_task_ids"] == "1,2"
    assert batch["source_appmsgids"] == "1001,1002"

    sch = db.get_schedule(int(r.schedule_id))
    assert sch is not None
    assert sch["mode"] == "publish" and bool(sch["notify"]) is True
    assert sch["source_task_ids"] == "1,2"
    assert sch["appmsgid"] == NEW_DRAFT
    binding = json.loads(batch["item_binding"])
    assert binding["version"] == 1
    assert (binding["account"], binding["draft"]) == (acct.id, NEW_DRAFT)
    assert [item[:2] for item in binding["items"]] == [[1, "1001"], [2, "1002"]]


def test_merge_skips_candidate_deleted_on_platform(merge_db, acct, monkeypatch):
    """平台上已删、本地仍记 drafted 的稿不能当候选 —— 否则该号每天必失败。

    2026-11-30 实测：这类草稿编辑页返回 `系统错误(320003)`，读快照只会超时。
    """
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    _add_task(task_id=2, account_id=1, appmsgid="1002", title="乙")
    created, deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge.mp_draft, "list_draft_ids",
                        lambda a, limit=500: ({"1001"}, True))  # 1002 已被平台删

    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok and r.item_count == 1
    assert [it["title"] for it in created[0]] == ["标题1001"], "只合还在箱里的那篇"
    assert deleted == ["1001"]
    assert r.stale_drafts == ["1002"]


def test_merge_all_candidates_stale_is_skipped_not_failed(merge_db, acct, monkeypatch):
    """全部候选都已过期 → skipped，不建批次、不排定时、不删稿。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    created, deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge.mp_draft, "list_draft_ids",
                        lambda a, limit=500: (set(), True))

    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "skipped" and "已不在草稿箱" in r.message
    assert not created and not deleted and db.list_schedules() == []
    assert db.get_merge_batch(1, mp_merge.local_today()) is None, "跳过不该占住今天"


@pytest.mark.parametrize(("result", "label"), [
    (lambda: ({"1001"}, False), "未翻到底"),
])
def test_merge_incomplete_box_list_keeps_all_candidates(
        merge_db, acct, monkeypatch, result, label):
    """列表没翻到底就证明不了「已删除」：一个候选都不能丢。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    _add_task(task_id=2, account_id=1, appmsgid="1002", title="乙")
    created, deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge.mp_draft, "list_draft_ids", lambda a, limit=500: result())

    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok and r.item_count == 2, label
    assert r.stale_drafts == []


def test_merge_box_list_failure_keeps_all_candidates(merge_db, acct, monkeypatch):
    """列表接口读不到时保守回退，不能让整个号因一次读失败就不合并。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")

    def boom(a, limit=500):
        raise RuntimeError("网络错误")

    created, deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge.mp_draft, "list_draft_ids", boom)

    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok and r.item_count == 1 and deleted == ["1001"]


def test_merge_twice_same_day_is_skipped(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    created, deleted = _fake_draft(monkeypatch)
    mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    again = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert again.status == "skipped" and "已合并过" in again.message
    assert len(created) == 1, "第二次不能再建草稿"


def test_merge_failure_does_not_delete(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    created, deleted = _fake_draft(monkeypatch, ok=False)

    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and not r.ok
    assert deleted == [], "★ 建草稿失败一篇原稿都不能删"
    batch = db.get_merge_batch(1, mp_merge.local_today())
    assert batch is not None and batch["status"] == "failed"
    assert db.list_schedules(limit=10) == [], "失败不该排定时"


def test_merge_no_candidates_is_skipped(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _fake_draft(monkeypatch)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "skipped"
    assert db.get_merge_batch(1, mp_merge.local_today()) is None


def test_merge_dry_run_touches_nothing(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    created, deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge, "_attach_covers", lambda *a: pytest.fail("预演不能补封面"))
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600, dry_run=True)
    assert r.ok and r.status == "dry_run"
    assert created == [] and deleted == []
    assert db.get_merge_batch(1, mp_merge.local_today()) is None


def test_merge_multi_accounts_each_one_batch(merge_db, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=2, appmsgid="2001")
    created, deleted = _fake_draft(monkeypatch)
    accts = [MPAccount(id=1, name="号A"), MPAccount(id=2, name="号B")]
    monkeypatch.setattr("publishers.mp_store.list_enabled", lambda: accts)
    monkeypatch.setattr(settings, "publish_auto_tag", "")   # 本测关注点与标签过滤无关

    results = mp_merge.merge_all(limit=8, due_at=time.time() + 3600)
    assert len(results) == 2 and all(r.ok for r in results)
    assert len(db.list_merge_batches(limit=10)) == 2
    sids = {int(r.schedule_id) for r in results}
    assert len(sids) == 2 and all(sids)


def test_merge_one_account_failure_does_not_block_others(merge_db, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=2, appmsgid="2001")
    created, deleted = _fake_draft(monkeypatch)
    real = mp_merge.merge_today

    def boom_if_a(a, **kw):
        if int(a.id) == 1:
            raise RuntimeError("号 A 炸了")
        return real(a, **kw)

    monkeypatch.setattr(mp_merge, "merge_today", boom_if_a)
    accts = [MPAccount(id=1, name="号A"), MPAccount(id=2, name="号B")]
    monkeypatch.setattr("publishers.mp_store.list_enabled", lambda: accts)
    monkeypatch.setattr(settings, "publish_auto_tag", "")   # 本测关注点与标签过滤无关

    results = mp_merge.merge_all(limit=8, due_at=time.time() + 3600)
    by_id = {r.account_id: r for r in results}
    assert by_id[1].status == "failed"
    assert by_id[2].ok, "单号炸了不能拖垮别的号"


def test_merge_missing_draft_never_uses_local_html(merge_db, acct, monkeypatch, tmp_path):
    from publishers import mp_merge

    html = tmp_path / "x.html"
    html.write_text("<p>库里正文</p>", encoding="utf-8")
    tid = _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET html_path=? WHERE id=?", (str(html), tid))

    def unavailable(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        raise SnapshotError("无法读取实际原稿")

    created, deleted = _fake_draft(monkeypatch, change=unavailable)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert not r.ok and "候选第 1 篇" in r.message
    assert not created and not deleted and not db.list_schedules()


def test_merge_blocks_foreign_second_item_before_creation(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    share = "https://pan.quark.cn/s/SampleA"
    _add_task(task_id=1, account_id=1, appmsgid="1001", my_links=share)
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def insert_link(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        body = f'<p><a href="{share}">示例</a></p>'
        return replace(snap, items=(replace(snap.items[0], content=body),), active_content=body)

    created, deleted = _fake_draft(monkeypatch, change=insert_link)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert not r.ok and "候选第 2 篇：正文：跳转地址" in r.message
    assert share not in r.message
    assert not created and not deleted and not db.list_schedules()


def test_merge_blocks_claim_by_task_outside_candidate_window(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1001", age_days=7)
    created, deleted = _fake_draft(monkeypatch)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "候选第 1 篇" in r.message and "草稿归属不唯一" in r.message
    assert created == [] and deleted == [] and db.list_schedules() == []


@pytest.mark.parametrize("mismatch", ["unreadable", "count", "order", "body", "identity"])
def test_merge_readback_mismatch_preserves_all_originals(merge_db, acct, monkeypatch, mismatch: str):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def change_new(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        if snap.appmsgid != NEW_DRAFT:
            return snap
        if mismatch == "unreadable":
            raise SnapshotError("无法回读合并稿")
        if mismatch == "count":
            return replace(snap, items=snap.items[:1])
        if mismatch == "order":
            return replace(snap, items=snap.items[::-1])
        if mismatch == "identity":
            return replace(snap, account_id=2)
        return replace(snap, items=(snap.items[0], replace(snap.items[1], content="<p>改动</p>")))

    created, deleted = _fake_draft(monkeypatch, change=change_new)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "原单篇草稿已保留" in r.message
    batch = db.get_merge_batch(acct.id, mp_merge.local_today())
    assert batch["status"] == "failed" and not batch["item_binding"]
    assert created and not deleted and not db.list_schedules()
    again = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert again.status == "skipped" and len(created) == 1


def test_merge_schedule_conflict_preserves_originals(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    created, deleted = _fake_draft(monkeypatch)
    existing = db.create_schedule(account_id=1, appmsgid=NEW_DRAFT, due_at=time.time() + 3600)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "冲突" in r.message
    assert created and not deleted
    assert [row["id"] for row in db.list_schedules()] == [existing]


@pytest.mark.parametrize(("column", "changed"), [
    ("pushed_accounts", "1:1003"),
    ("my_links", "https://pan.quark.cn/s/Changed"),
    ("article_id", -9),
])
def test_merge_source_change_during_readback_never_schedules_or_deletes(
    merge_db, acct, monkeypatch, column, changed,
):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def changed_source(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        if snap.appmsgid == NEW_DRAFT:
            with db.session() as c:
                c.execute(f"UPDATE rewrite_tasks SET {column}=? WHERE id=2", (changed,))
        return snap

    created, deleted = _fake_draft(monkeypatch, change=changed_source)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "原稿的归属或白名单已变化" in r.message
    assert len(created) == 1 and deleted == [] and db.list_schedules() == []
    batch = db.get_merge_batch(acct.id, mp_merge.local_today())
    assert batch["status"] == "failed" and not batch["schedule_id"] and not batch["item_binding"]


@pytest.mark.parametrize("claimed", [False, True])
def test_merge_checks_entire_source_set_before_deleting_any_original(merge_db, acct, monkeypatch, claimed):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def rebind_during_cleanup(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        if snap.appmsgid == "1002" and calls == 2:
            # 模拟只读核对到次篇时才发现另一个任务占用了原稿。
            _add_task(task_id=3, account_id=1, appmsgid="1002")
            if claimed:
                (row,) = db.list_schedules()
                owner = db.claim_schedule_now(row["id"])
                assert owner is not None and db.record_schedule_click(owner)
        return snap

    created, deleted = _fake_draft(monkeypatch, change=rebind_during_cleanup)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "已停止清理" in r.message
    assert len(created) == 1 and deleted == [] and r.schedule_id
    row = db.get_schedule(r.schedule_id)
    batch = db.get_merge_batch(acct.id, mp_merge.local_today())
    if claimed:
        assert row["status"] == "running" and row["clicked_at"] > 0
        assert batch["status"] == "scheduled"
    else:
        assert row["status"] == "canceled" and row["clicked_at"] == 0
        assert batch["status"] == "failed" and "归属" in row["last_error"]
    assert db.claim_due() == [] and db.claim_schedule_now(r.schedule_id) is None


def test_merge_preserves_original_edited_after_readback(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def edited(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        return replace(snap, data_seq="rev2") if snap.appmsgid == "1002" and calls > 1 else snap

    _, deleted = _fake_draft(monkeypatch, change=edited)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok and deleted == ["1001"]
    assert r.errors == ["原草稿 1002 已变化或无法核实，已保留"]


def test_merge_cleans_originals_when_schedule_already_sent(merge_db, acct, monkeypatch):
    """2026-12-02 实测：清理原稿要逐篇回读，群发线程可能在清理途中就领取排程。
    排程已发出时逐篇绑定仍一致 —— 删原稿只是清理，不能中止或把批次改判失败。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def posted_midway(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        # 第 1 次读是选稿阶段；清理原稿前的逐篇复核（第 2 次）排在排程建好之后，
        # 在这里模拟群发线程已经把排程点掉。
        if snap.appmsgid == "1001" and calls == 2:
            (row,) = db.list_schedules()
            owner = db.claim_schedule_now(row["id"])
            assert owner is not None and db.record_schedule_click(owner)
            assert db.finish_schedule(owner, verdict="sent", clicked=True)
        return snap

    _, deleted = _fake_draft(monkeypatch, change=posted_midway)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok and r.status == "merged" and deleted == ["1001", "1002"]
    row = db.get_schedule(r.schedule_id)
    assert row["status"] == "sent"
    batch = db.get_merge_batch(acct.id, mp_merge.local_today())
    # 同步发表线程收尾时把批次跟随成 sent；之后清理只碰原稿，不改批次。
    assert batch["status"] == "sent" and not batch["error"]


def test_merge_aborts_cleanup_and_reports_when_binding_changed_after_send(
    merge_db, acct, monkeypatch,
):
    """排程已发出但原稿归属变了：整批不删，但不能再改判已发出的任务。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def rebind_after_send(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        if snap.appmsgid == "1001" and calls == 2:
            (row,) = db.list_schedules()
            owner = db.claim_schedule_now(row["id"])
            assert owner is not None and db.record_schedule_click(owner)
            assert db.finish_schedule(owner, verdict="sent", clicked=True)
            _add_task(task_id=3, account_id=1, appmsgid="1002")
        return snap

    _, deleted = _fake_draft(monkeypatch, change=rebind_after_send)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "已停止清理" in r.message and deleted == []
    row = db.get_schedule(r.schedule_id)
    assert row["status"] == "sent"
    batch = db.get_merge_batch(acct.id, mp_merge.local_today())
    # 已发出：批次保持 sent（不能被改判失败），挂上清理中止说明。
    assert batch["status"] == "sent" and "已发出" in batch["error"]


def test_merge_preserves_all_originals_when_merged_draft_changes_before_cleanup(
    merge_db, acct, monkeypatch,
):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def late_merged_edit(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        # 第 1 次是回读核实；第 2 次是删原稿前的紧邻重读。
        if snap.appmsgid == NEW_DRAFT and calls == 2:
            return replace(snap, items=(snap.items[0],
                                        replace(snap.items[1], content="<p>替换</p>")))
        return snap

    created, deleted = _fake_draft(monkeypatch, change=late_merged_edit)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "合并稿在核实后" in r.message
    assert len(created) == 1 and deleted == []
    batch = db.get_merge_batch(acct.id, mp_merge.local_today())
    assert batch["status"] == "scheduled" and batch["item_binding"]
    # 绑定仍在；到点发表前会因实际内容不符被逐篇核验拦截，不会发出去。
    assert db.get_schedule(r.schedule_id)["status"] == "pending"


def test_merge_rereads_each_original_immediately_before_deleting(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")

    def late_edit(snap: EditorSnapshot, calls: int) -> EditorSnapshot:
        return replace(snap, data_seq="rev2") if snap.appmsgid == "1001" and calls == 3 else snap

    _, deleted = _fake_draft(monkeypatch, change=late_edit)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok and deleted == ["1002"]
    assert r.errors == ["原草稿 1001 已变化或无法核实，已保留"]


# ---------------------------------------------------------------- 4. 调度器闸门
def test_scheduler_disabled_by_default(merge_db, monkeypatch):
    from server import merge_scheduler

    monkeypatch.setattr(settings, "publish_auto_merge", False)
    called = []
    monkeypatch.setattr("publishers.mp_merge.merge_all",
                        lambda **k: called.append(k) or [])
    res = merge_scheduler.scheduler.run_once()
    assert res["skipped"] == "disabled" and called == []


def test_scheduler_needs_allow_freepublish(merge_db, monkeypatch):
    from server import merge_scheduler

    monkeypatch.setattr(settings, "publish_auto_merge", True)
    monkeypatch.setattr(settings, "wx_allow_freepublish", False)
    res = merge_scheduler.scheduler.run_once()
    assert res["skipped"] == "disabled"


def test_scheduler_not_yet(merge_db, monkeypatch):
    from server import merge_scheduler

    monkeypatch.setattr(settings, "publish_auto_merge", True)
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_merge_at", "23:59")
    # 「今天 23:59」= 1 小时后 → 现在还没到点
    monkeypatch.setattr(merge_scheduler, "_today_at", lambda hhmm: time.time() + 3600)
    called = []
    monkeypatch.setattr("publishers.mp_merge.merge_all",
                        lambda **k: called.append(k) or [])
    res = merge_scheduler.scheduler.run_once()
    assert res["skipped"] == "not_yet" and called == []


def test_scheduler_runs_and_passes_settings(merge_db, monkeypatch):
    from server import merge_scheduler

    monkeypatch.setattr(settings, "publish_auto_merge", True)
    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_merge_at", "00:00")
    monkeypatch.setattr(settings, "publish_merge_max", 5)
    monkeypatch.setattr(settings, "publish_merge_window_days", 2)
    monkeypatch.setattr(settings, "publish_notify_first", False)
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return [MergeResult(ok=True, status="merged", account_id=1)]

    monkeypatch.setattr("publishers.mp_merge.merge_all", fake)
    monkeypatch.setattr(merge_scheduler, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(merge_scheduler, "_audit", lambda *a, **k: None)

    res = merge_scheduler.scheduler.run_once()
    assert res["ok"] and res["results"][0]["account_id"] == 1
    assert seen["limit"] == 5 and seen["window_days"] == 2
    assert seen["notify"] is False
    assert seen["due_at"] > time.time() - 60


def test_send_due_is_future(merge_db, monkeypatch):
    from publishers import mp_merge

    monkeypatch.setattr(settings, "publish_send_at", "08:00")
    assert mp_merge.send_due_of_today() > time.time()


def test_status_lists_untagged_accounts(merge_db, monkeypatch):
    """自动合并静默跳过没打标的号 —— 状态里必须把清单给前端，否则用户无感。"""
    from publishers import mp_store
    from server import merge_scheduler

    monkeypatch.setattr(settings, "publish_auto_tag", "全自动发表")
    mp_store.save(MPAccount(id=1, name="号A", bizuin="b1", tags="全自动发表"))
    mp_store.save(MPAccount(id=2, name="号B", bizuin="b2", tags=""))
    mp_store.save(MPAccount(id=3, name="号C", bizuin="b3", tags="需扫码"))
    mp_store.save(MPAccount(id=4, name="号D", bizuin="b4", tags="", enabled=False))

    st = merge_scheduler.scheduler.status()
    assert [a["id"] for a in st["untagged_accounts"]] == [2, 3]


def test_status_untagged_empty_when_tag_filter_off(merge_db, monkeypatch):
    from server import merge_scheduler

    monkeypatch.setattr(settings, "publish_auto_tag", "")
    assert merge_scheduler.scheduler.status()["untagged_accounts"] == []


# ---------------------------------------------------------------- 5. 库层
def test_migration_v3_keeps_unverified_batches_unbound(merge_db):
    path = Path(settings.db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as c:
        c.executescript("""
            CREATE TABLE merge_batches (
                id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, merge_date TEXT NOT NULL,
                item_count INTEGER DEFAULT 0, source_task_ids TEXT DEFAULT '',
                source_appmsgids TEXT DEFAULT '', merged_appmsgid TEXT DEFAULT '',
                schedule_id INTEGER DEFAULT 0, status TEXT DEFAULT 'pending', error TEXT DEFAULT '',
                created_at REAL, updated_at REAL, UNIQUE(account_id, merge_date)
            );
            INSERT INTO merge_batches (account_id, merge_date, item_count, source_task_ids,
                source_appmsgids, merged_appmsgid, schedule_id, status)
            VALUES (1, '2026-11-26', 2, '1,2', '1001,1002', '9900', 4, 'scheduled');
            PRAGMA user_version=3;
        """)
    with db.session() as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        indexes = {r[1] for r in c.execute("PRAGMA index_list(merge_batches)")}
        assert "ix_merge_draft" in indexes
        cols = {r[1] for r in c.execute("PRAGMA table_info(publish_schedules)")}
        assert {"notify", "source_task_ids"} <= cols
        assert c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                         "AND name='orig_declarations'").fetchone()
    row, = db.merge_batches_for_draft(1, NEW_DRAFT)
    assert row["item_binding"] == ""
    assert (row["item_count"], row["source_task_ids"], row["source_appmsgids"],
            row["schedule_id"], row["status"]) == (2, "1,2", "1001,1002", 4, "scheduled")


@pytest.mark.parametrize(("day", "other_draft"), [
    ("2026-11-26", "9800"),  # 插入排程后，批次的账号与日期冲突
    ("2026-11-25", NEW_DRAFT),  # 插入排程后，发现同一合并稿已有绑定记录
])
def test_bound_merge_rolls_back_schedule_on_batch_conflict(merge_db, day, other_draft):
    bid = db.create_merge_batch(account_id=1, merge_date=day, status="scheduled",
                               merged_appmsgid=other_draft)
    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")
    sid = db.create_bound_merge_schedule(
        account_id=1, merge_date="2026-11-26", appmsgid=NEW_DRAFT,
        due_at=time.time() + 3600, title="首篇", notify=False,
        sources=[DraftSource(1, "1001", -1, ()), DraftSource(2, "1002", -2, ())],
        item_binding="offline-binding",
    )
    assert sid == 0 and not db.list_schedules()
    assert [row["id"] for row in db.list_merge_batches()] == [bid]


def test_merge_batch_unique_conflict(merge_db):
    a = db.create_merge_batch(account_id=1, merge_date="2026-01-01", status="merged")
    b = db.create_merge_batch(account_id=1, merge_date="2026-01-01", status="merged")
    c = db.create_merge_batch(account_id=2, merge_date="2026-01-01", status="merged")
    assert a > 0 and b == 0 and c > 0, "同号同日只能一条，不同号互不影响"


def test_merged_task_ids_parses(merge_db):
    db.create_merge_batch(account_id=1, merge_date="2026-01-01",
                          source_task_ids="3,4,5", status="scheduled")
    db.create_merge_batch(account_id=1, merge_date="2026-01-02",
                          source_task_ids="9", status="skipped")
    ids = db.merged_task_ids(days=7)
    assert ids == {3, 4, 5}, "skipped 批次不算已合并"


def test_merge_stats(merge_db):
    db.create_merge_batch(account_id=1, merge_date=db_today(), item_count=2,
                          status="scheduled")
    db.create_merge_batch(account_id=2, merge_date=db_today(), item_count=1,
                          status="failed")
    st = db.merge_stats()
    assert st["accounts"] == 2 and st["items"] == 3
    assert st["scheduled"] == 1 and st["failed"] == 1


def db_today() -> str:
    return time.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 6. 发表层 notify
def test_publish_notify_only_for_publish_mode(monkeypatch, acct):
    """群发本身推粉丝，不再叠通知 —— notify 静默降级为 False。"""
    from publishers import mp_publish

    seen = {}

    def fake_browser(a, appmsgid, mode, **kw):
        seen.update(kw)
        return mp_publish.PublishResult(verdict="dry_run", step="dry_run")

    monkeypatch.setattr(settings, "wx_allow_freepublish", True)
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    monkeypatch.setattr(settings, "egress_guard", "off")
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **k: None)
    monkeypatch.setattr(mp_publish, "_http_precheck", lambda *a, **k: (True, ""))
    monkeypatch.setattr(mp_publish, "_run_browser", fake_browser)

    mp_publish.publish(acct, "100", "mass", confirm_mass=True, notify=True, dry_run=True)
    assert seen["notify"] is False

    mp_publish.publish(acct, "100", "publish", notify=True, dry_run=True)
    assert seen["notify"] is True


def test_notify_js_shape():
    """_NOTIFY_JS 里引用了关键的容器/控件选择器，别被误删。"""
    from publishers import mp_publish

    src = mp_publish._NOTIFY_JS
    for frag in ("input[type=\"checkbox\"]", ".weui-desktop-switch",
                 "[role=\"switch\"]", "closest('label')"):
        assert frag in src, frag
    assert "群发通知" in mp_publish._NOTIFY_WORDS


# ---------------------------------------------------------------- 7. 原创周配额
def test_ori_today_stable_within_week(merge_db, monkeypatch):
    """同一周内种子稳定：同号同周任意一天算出的原创日集合一致，天数=配额。"""

    from publishers import mp_merge

    monkeypatch.setattr(settings, "publish_ori_per_week", 2)
    # 2026-11-23(周一) .. 11-29(周日) 是同一个 ISO 周
    days = [mp_merge.ori_today("100", f"2026-11-{23 + i:02d}") for i in range(7)]
    assert sum(days) == 2, f"一周应恰好 2 个原创日: {days}"
    assert days == [mp_merge.ori_today("100", f"2026-11-{23 + i:02d}")
                    for i in range(7)], "同周重复调用必须一致（稳定种子）"


def test_ori_today_zero_disables(merge_db, monkeypatch):
    from publishers import mp_merge

    monkeypatch.setattr(settings, "publish_ori_per_week", 0)
    assert mp_merge.ori_today("100", "2026-11-27") is False


def test_merge_applies_ori_on_its_day(merge_db, acct, monkeypatch):
    """原创日当天：首篇 applyori=1，其它篇不动。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    _add_task(task_id=2, account_id=1, appmsgid="1002", title="乙")
    created, _deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge, "ori_today", lambda b, t=None: True)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok
    assert created[0][0].get("extra", {}).get("applyori") == "1", "首篇应声明原创"
    assert "applyori" not in (created[0][1].get("extra") or {}), "第二篇不声明"
    assert "今日原创" in r.message


def test_merge_no_ori_off_its_day(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    created, _deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge, "ori_today", lambda b, t=None: False)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok
    assert "applyori" not in (created[0][0].get("extra") or {})


def test_original_claim_is_global_once(merge_db):
    assert db.claim_original(7, article_id=70, account_id=1, merge_date="2026-11-28")
    assert not db.claim_original(7, article_id=70, account_id=2, merge_date="2026-11-29")
    assert db.claim_original(8, article_id=80, account_id=1, merge_date="2026-11-28")
    assert not db.claim_original(0)


def test_merge_skips_original_for_claimed_work(merge_db, acct, monkeypatch):
    """同一成稿已被别的号声明过原创时，本条合并稿不再声明。"""
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲", orig_score=9)
    _add_task(task_id=2, account_id=1, appmsgid="1002", title="乙", orig_score=8)
    created, _deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(mp_merge, "ori_today", lambda b, t=None: True)
    assert db.claim_original(1, article_id=-1, account_id=2, merge_date="2026-11-20")
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok
    assert "applyori" not in (created[0][0].get("extra") or {})
    assert "原创跳过" in r.message


def test_merge_mass_mode_schedules_confirm(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    _add_task(task_id=2, account_id=1, appmsgid="1002", title="乙")
    created, _deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(settings, "publish_merge_mode", "mass")
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    monkeypatch.setattr(mp_merge, "ori_today", lambda b, t=None: False)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600, notify=False)
    assert r.ok and "群发" in r.message
    row = db.get_schedule(r.schedule_id)
    assert (row["mode"], row["confirm_mass"]) == ("mass", 1)
    assert created


def test_merge_mass_refuses_without_switch(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    created, deleted = _fake_draft(monkeypatch)
    monkeypatch.setattr(settings, "publish_merge_mode", "mass")
    monkeypatch.setattr(settings, "publish_allow_mass", False)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.status == "failed" and "PUBLISH_ALLOW_MASS" in r.message
    assert not created and not deleted and not db.list_schedules()


def test_merge_mass_skips_when_day_already_has_mass(merge_db, acct, monkeypatch):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    created, _deleted = _fake_draft(monkeypatch)
    now = time.localtime()
    noon = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 12, 0, 0, 0, 0, -1))
    assert db.create_schedule(account_id=1, appmsgid="999", due_at=noon,
                              mode="mass", confirm_mass=True) > 0
    monkeypatch.setattr(settings, "publish_merge_mode", "mass")
    monkeypatch.setattr(settings, "publish_allow_mass", True)
    r = mp_merge.merge_today(acct, limit=8, due_at=noon, notify=False)
    assert r.status == "skipped" and "已有群发" in r.message
    assert not created


def test_mass_limited_to_one_per_account_per_day(merge_db):
    now = time.localtime()
    noon = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 12, 0, 0, 0, 0, -1))
    first = db.create_schedule(account_id=1, appmsgid="100", due_at=noon,
                               mode="mass", confirm_mass=True)
    second = db.create_schedule(account_id=1, appmsgid="101", due_at=noon + 60,
                                mode="mass", confirm_mass=True)
    other = db.create_schedule(account_id=2, appmsgid="100", due_at=noon,
                               mode="mass", confirm_mass=True)
    tomorrow = db.create_schedule(account_id=1, appmsgid="101", due_at=noon + 86400,
                                  mode="mass", confirm_mass=True)
    assert first > 0 and second == 0 and other > 0 and tomorrow > 0
    assert db.cancel_schedule(first)
    again = db.create_schedule(account_id=1, appmsgid="102", due_at=noon + 120,
                               mode="mass", confirm_mass=True)
    assert again > 0


def test_merge_all_filters_by_auto_tag(merge_db, monkeypatch):
    """自动合并只碰「全自动发表」标签的号（2026-11-27 逐号实测圈组）。"""
    from publishers import mp_merge, mp_store

    # 测试库自给自足: 两个带标签 + 一个不带（save 按自增回填 id）
    real_ids: dict[str, int] = {}
    for name, tags in (("甲", "全自动发表"), ("乙", "全自动发表"), ("丙", "")):
        a = MPAccount(id=0, name=name, nickname=name, bizuin=f"9{len(real_ids)}{name}",
                      cookies={"x": "1"}, token="t", tags=tags)
        real_ids[name] = int(mp_store.save(a))

    monkeypatch.setattr(settings, "publish_auto_tag", "全自动发表")
    seen_ids: list[int] = []

    def fake_merge(acct, **kw):
        seen_ids.append(int(acct.id or 0))
        return mp_merge.MergeResult(account_id=int(acct.id or 0),
                                    status="skipped", message="x")

    monkeypatch.setattr(mp_merge, "merge_today", fake_merge)
    mp_merge.merge_all(limit=8, due_at=time.time() + 3600)
    assert sorted(seen_ids) == [real_ids["甲"], real_ids["乙"]], seen_ids

    # 显式指定 account_id 时不过滤
    seen_ids.clear()
    mp_merge.merge_all(limit=8, due_at=time.time() + 3600,
                       account_id=real_ids["丙"])
    assert seen_ids == [real_ids["丙"]]

    # 标签置空 = 不过滤
    monkeypatch.setattr(settings, "publish_auto_tag", "")
    seen_ids.clear()
    mp_merge.merge_all(limit=8, due_at=time.time() + 3600)
    assert sorted(seen_ids) == sorted(real_ids.values())


def test_applyori_in_per_item_bases():
    """applyori 必须是每篇字段模板的一员，extra 覆盖才能生效。"""
    from publishers import mp_draft_multi

    assert "applyori" in mp_draft_multi._PER_ITEM_BASES

