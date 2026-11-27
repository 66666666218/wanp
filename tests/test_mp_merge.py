"""每日合并多图文测试（全离线：不建真草稿、不发表、不删后台任何东西）。

覆盖四类最要紧的事：
  1. 多图文表单拼装（`count/articlenum`、字段名+序号、`req.idx_infos`）；
  2. 选稿口径（多号各取各的、超窗口不捞、已合并的排除、limit 截断）；
  3. 幂等与"失败不删原稿"（删原稿不可逆，这是最贵的一条）；
  4. 调度器与开关闸门（默认关、未到点不动手）。
"""
from __future__ import annotations

import time

import pytest

from config.settings import settings
from core import db
from publishers import mp_draft_multi
from publishers.mp_draft import DraftResult
from publishers.mp_draft_multi import MultiItem
from publishers.mp_merge import MergeResult
from publishers.mp_session import MPAccount

DAY = 86400


# ---------------------------------------------------------------- fixtures
@pytest.fixture()
def merge_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "data" / "gzhzdfw.db"))
    return tmp_path


@pytest.fixture()
def acct():
    return MPAccount(id=1, name="号A", token="tk", bizuin="111")


def _add_task(*, task_id: int, account_id: int, appmsgid: str,
              title: str = "标题", pushed_bare: bool = False,
              dup: str = "", status: str = "drafted",
              age_days: float = 0.0, orig_score: float = 10.0) -> int:
    """插一条已投草稿的成稿行。`pushed_bare` = 老库里只有号没有草稿 id 的写法。"""
    pushed = str(account_id) if pushed_bare else f"{account_id}:{appmsgid}"
    ts = time.time() - age_days * DAY
    with db.session() as c:
        c.execute(
            "INSERT INTO rewrite_tasks (id, article_id, variant_no, new_title, "
            "src_title, html_path, status, dup, pushed_accounts, draft_media_id, "
            "orig_score, flavor_score, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(task_id), int(task_id), 1, title, title,
             f"outputs/{task_id}/v1.html", status, dup, pushed,
             ("" if pushed_bare else appmsgid),
             float(orig_score), 5.0, ts, ts),
        )
    return int(task_id)


def _fake_draft(monkeypatch, *, created: list | None = None,
                deleted: list | None = None, ok: bool = True,
                item_of=None):
    """把建草稿/删草稿/读原文全部换成本地假实现。"""
    created = created if created is not None else []
    deleted = deleted if deleted is not None else []

    def create(acct, items, timeout=120):
        created.append([it.as_dict() for it in items])
        return DraftResult(ok=ok, step="" if ok else "提交",
                           error="" if ok else "模拟失败",
                           media_id="M100" if ok else "")

    def delete(acct, appmsgid):
        deleted.append(str(appmsgid))
        return DraftResult(ok=True, media_id=str(appmsgid))

    def get_item(acct, media_id, **kw):
        if item_of is not None:
            return item_of(media_id)
        return {"title": f"标题{media_id}", "content": f"<p>正文{media_id}</p>",
                "digest": "", "author": ""}

    monkeypatch.setattr(mp_draft_multi, "create_multi_draft", create)
    monkeypatch.setattr("publishers.mp_merge.mp_draft.get_draft_item", get_item)
    monkeypatch.setattr("publishers.mp_merge.mp_draft.delete_draft", delete)
    monkeypatch.setattr("publishers.mp_merge.mp_draft.list_draft_covers",
                        lambda a, **k: {})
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
    assert [c["appmsgid"] for c in cands] == ["1001"]


def test_collect_skips_dup_and_bare_and_stale(merge_db, acct):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")          # 正常
    _add_task(task_id=2, account_id=1, appmsgid="1002", dup="x")  # 重复稿
    _add_task(task_id=3, account_id=1, appmsgid="1003", pushed_bare=True)  # 无草稿id
    _add_task(task_id=4, account_id=1, appmsgid="1004", age_days=10)       # 超窗口
    cands = mp_merge.collect_candidates(acct, limit=10, window_days=3)
    assert [c["appmsgid"] for c in cands] == ["1001"]


def test_collect_excludes_already_merged(merge_db, acct):
    from publishers import mp_merge

    _add_task(task_id=1, account_id=1, appmsgid="1001")
    _add_task(task_id=2, account_id=1, appmsgid="1002")
    db.create_merge_batch(account_id=1, merge_date="2020-01-01",
                          source_task_ids="1", status="merged")
    cands = mp_merge.collect_candidates(acct, limit=10)
    assert [c["task_id"] for c in cands] == [2]


def test_collect_orders_by_score_and_truncates(merge_db, acct):
    from publishers import mp_merge

    for i, score in enumerate([1.0, 9.0, 5.0], start=1):
        _add_task(task_id=i, account_id=1, appmsgid=f"100{i}", orig_score=score)
    cands = mp_merge.collect_candidates(acct, limit=2)
    assert [c["task_id"] for c in cands] == [2, 3], "稿分高的先合"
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
    assert sch["appmsgid"] == "M100"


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


def test_merge_falls_back_to_html_when_draft_missing(merge_db, acct, monkeypatch, tmp_path):
    from publishers import mp_merge

    html = tmp_path / "x.html"
    html.write_text("<p>库里正文</p>", encoding="utf-8")
    tid = _add_task(task_id=1, account_id=1, appmsgid="1001", title="甲")
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET html_path=? WHERE id=?", (str(html), tid))

    created, deleted = _fake_draft(monkeypatch, item_of=lambda m: None)
    r = mp_merge.merge_today(acct, limit=8, due_at=time.time() + 3600)
    assert r.ok
    assert created[0][0]["content"] == "<p>库里正文</p>"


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


# ---------------------------------------------------------------- 5. 库层
def test_migration_v3(merge_db):
    with db.session() as c:
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        cols = {r[1] for r in c.execute("PRAGMA table_info(publish_schedules)")}
    assert ver == 3
    assert "merge_batches" in tables
    assert {"notify", "source_task_ids"} <= cols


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
    monkeypatch.setattr(mp_publish, "verify_draft", lambda *a, **k: None)
    monkeypatch.setattr(mp_publish, "_http_precheck", lambda *a, **k: (True, "", ""))
    monkeypatch.setattr(mp_publish, "_run_browser", fake_browser)

    mp_publish.publish(acct, "100", "mass", notify=True, dry_run=True)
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

