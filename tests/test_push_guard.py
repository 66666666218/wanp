"""投放的重复保护 —— 同一篇不能悄悄投进多个号。

★ 为什么必须拦:
   多账号最容易出的事故不是"投不出去", 而是**同一篇内容出现在好几个号里**。
   平台侧看到的是一模一样的标题+正文+网盘链接, 这已经不是"多账号", 是"矩阵搬运"。
   而且原实现还有个数据 bug: 投第二个号时 `account_id` 被覆盖,
   第一个号的投放事实直接丢失, 事后连"这篇投过几个号"都查不出来。
"""
from __future__ import annotations

import argparse
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from config.settings import settings
from core import db


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "output_dir", str(tmp_path / "out"))
    (tmp_path / "out").mkdir()
    yield tmp_path
    shutil.rmtree(tmp_path, ignore_errors=True)


def make_task(html="<p>正文</p>", **kw):
    # flavor_score 默认 90(=自然): 真实库里所有稿件都是 100, 造数据时给个高分,
    # 免得 AI 味闸把与它无关的用例误拦。
    t = db.Task(article_id=555, variant_no=1, style="practical", theme="green",
                mode="rewrite", account_id=1, kind="resource",
                src_title="原文标题", new_title="成稿标题", src_url="",
                flavor_score=90)
    t.html_path = ""
    db.upsert_task(t)
    row = db.get_task(555, 1)
    p = Path(settings.output_dir) / "x.html"
    p.write_text(html, encoding="utf-8")
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET html_path=?, md_path=? WHERE id=?",
                  (str(p), str(p), row["id"]))
    for k, v in kw.items():
        with db.session() as c:
            c.execute(f"UPDATE rewrite_tasks SET {k}=? WHERE id=?", (v, row["id"]))
    return p


def ns(**kw):
    base = dict(id=555, variant=0, account=1, dry_run=False, test=False, force=False)
    base.update(kw)
    return argparse.Namespace(**base)


class Result:
    media_id = "m1"
    account_id = 1
    account_name = "号A"
    verified = True
    img_replaced = 0
    message = "ok"


def test_first_push_records_account(env):
    from main import cmd_push

    make_task()
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        assert cmd_push(ns(account=1)) == 0
    row = db.get_task(555, 1)
    # 存储格式统一为 "号id:草稿id"(拼接只留 db.mark_pushed 一处),
    # 只判"有没有登记这个号", 不锁死草稿 id 的具体值。
    assert db.parse_pushed(row["pushed_accounts"]) == {1: "m1"}
    assert row["status"] == "drafted"


def test_second_account_is_refused_without_force(env, capsys):
    """同一篇投第二个号 —— 必须要求显式确认。"""
    from main import cmd_push

    make_task(pushed_accounts="1")
    with patch("publishers.dispatch.push_draft", return_value=Result()) as m:
        assert cmd_push(ns(account=2)) == 1
        m.assert_not_called()
    out = capsys.readouterr().out
    assert "同源" in out
    assert "--force" in out


def test_same_account_twice_is_refused(env, capsys):
    """同号重复投的**判断**已下沉到 dispatch(见 test_dispatch.py),
    这里只验 CLI 层的契约: 投放层抛错时必须转成返回码 1, 不能静默当成功。"""
    from main import cmd_push
    from publishers.wechat_draft import DraftError

    make_task(pushed_accounts="1")
    with patch("publishers.dispatch.push_draft",
               side_effect=DraftError("这篇已经投过账号 id=1 了")) as m:
        assert cmd_push(ns(account=1)) == 1
        m.assert_called_once()
    assert "已经投过" in capsys.readouterr().out


def test_force_allows_and_accumulates(env):
    """--force 之后 pushed_accounts 要累加, 不能覆盖 —— 覆盖就丢掉了 A 号的投放事实。"""
    from main import cmd_push

    make_task(pushed_accounts="1")

    class R2(Result):
        account_id = 2
        account_name = "号B"

    with patch("publishers.dispatch.push_draft", return_value=R2()):
        assert cmd_push(ns(account=2, force=True)) == 0
    row = db.get_task(555, 1)
    # 累加: A 号的登记不能被 B 号覆盖掉
    assert set(db.parse_pushed(row["pushed_accounts"])) == {1, 2}


def test_test_mode_does_not_write(env):
    """测试投放不写库: 否则这篇会被标成已发, 正常流程就跳过它了。"""
    from main import cmd_push

    make_task()
    with patch("publishers.dispatch.push_draft", return_value=Result()) as m:
        assert cmd_push(ns(account=1, test=True)) == 0
    title = m.call_args.kwargs["title"]
    assert title.startswith("【测试勿发】")
    row = db.get_task(555, 1)
    assert row["status"] != "drafted"        # 关键: 没有被标成已投
    assert (row["pushed_accounts"] or "") == ""
    assert not row["draft_media_id"]


# ---- 自动投放路径也必须登记 ----------------------------------------------------
# ★ 踩过: `dispatch.push_draft` 只**读** `pushed_accounts` 做防重复、从不写。
#   runner / scheduler / nurture 三条自动路径原先全都没调 `db.mark_pushed`,
#   于是 `cron --push` 每轮都查不到"已投过" —— 同一篇会被反复投进同一个号草稿箱。
#   这类 bug 不会报错、不会崩, 只会让草稿箱悄悄堆重复稿, 所以必须有测试钉住。

def _seed_rewritten(env, flavor: int = 90):
    """造一条 status=rewritten、原创度 safe、有 html 的任务, 返回 article_id。

    flavor: 文风分。多数用例给 90(自然), 单独测 AI 味闸时传低分。
    """
    p = make_task()
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET status='rewritten', orig_level='safe', "
                  "orig_score=90, flavor_score=?, compliance='clean', dup='' "
                  "WHERE article_id=555", (flavor,))
    return 555, p


def test_scheduler_auto_push_records_account(env):
    """scheduler.auto_pick_best(push=True) 投完必须登记, 否则下一轮重复投。"""
    from pipeline import scheduler

    aid, _ = _seed_rewritten(env)
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        msg = scheduler.auto_pick_best(aid, push=True, account_id=1)
    assert "已投草稿" in msg, msg
    row = db.get_task(555, 1)
    assert db.parse_pushed(row["pushed_accounts"]) == {1: "m1"}, row["pushed_accounts"]
    assert row["status"] == "drafted"


def test_auto_pick_is_per_account(env, monkeypatch):
    """同资源多号分发: 号A 已投过, 不代表号B 也投过。"""
    from pipeline import scheduler

    p = make_task()
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET status='drafted', picked=1 "
                  "WHERE article_id=555 AND variant_no=1")
        c.commit()
    t2 = db.Task(article_id=555, variant_no=2, account_id=2, kind="resource",
                 style="hype", theme="blue", mode="rewrite",
                 src_title="原文标题", new_title="成稿标题2", src_url="",
                 orig_level="safe", orig_score=90, flavor_score=90,
                 compliance="clean", status="rewritten",
                 md_path=str(p), html_path=str(p))
    db.upsert_task(t2)
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        msg = scheduler.auto_pick_best(555, push=True, account_id=2)
    assert "已投草稿" in msg, msg
    assert db.get_task(555, 2)["status"] == "drafted"
    # picked 也按号隔离: 号1 的 v1 不被号2 的 v2 清掉
    assert db.get_task(555, 1)["picked"] == 1
    assert db.get_task(555, 2)["picked"] == 1


def test_rotated_order_per_round():
    """多号轮转每轮换起点, 否则后面的号永远吃不到共享候选。"""
    from pipeline.scheduler import _rotated

    assert _rotated([1, 2, 3], 1) == [1, 2, 3]
    assert _rotated([1, 2, 3], 2) == [2, 3, 1]
    assert _rotated([1, 2, 3], 3) == [3, 1, 2]
    assert _rotated([], 1) == []


def test_push_circuit_breaker_marks_bad_account(env):
    """一个号登录态失效后, 本轮不再继续给它投第二篇。"""
    from pipeline import scheduler

    aid, _ = _seed_rewritten(env)
    scheduler._PUSH_BAD.clear()
    try:
        with patch("publishers.dispatch.push_draft",
                   side_effect=Exception("登录态失效(invalid session)")):
            m1 = scheduler.auto_pick_best(aid, push=True, account_id=1)
        assert "投放失败" in m1, m1
        with patch("publishers.dispatch.push_draft", return_value=Result()) as p:
            m2 = scheduler.auto_pick_best(aid, push=True, account_id=1)
        assert "跳过" in m2, m2
        assert p.called is False
    finally:
        scheduler._PUSH_BAD.clear()


def test_auto_push_review_allowed(env, monkeypatch):
    """AUTO_PUSH_REVIEW=1 时, review 版本也能自动建草稿(仍然只建草稿)。"""
    from pipeline import scheduler

    aid, _ = _seed_rewritten(env)
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET orig_level='review', orig_score=90 "
                  "WHERE article_id=555")
    monkeypatch.setattr(settings, "auto_push_review", True)
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        msg = scheduler.auto_pick_best(aid, push=True, account_id=1)
    assert "已投草稿" in msg and "review" in msg, msg
    assert db.get_task(555, 1)["status"] == "drafted"


def test_auto_push_review_disabled_by_default(env, monkeypatch):
    from pipeline import scheduler

    aid, _ = _seed_rewritten(env)
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET orig_level='review', orig_score=90 "
                  "WHERE article_id=555")
    monkeypatch.setattr(settings, "auto_push_review", False)
    with patch("publishers.dispatch.push_draft", return_value=Result()) as p:
        msg = scheduler.auto_pick_best(aid, push=True, account_id=1)
    assert "跳过" in msg, msg
    assert p.called is False
    assert db.get_task(555, 1)["status"] == "rewritten"


def test_auto_pick_selects_review_when_not_pushing(env):
    """不投放时, 原创度 review 的最优版也要选定 —— 爆款加急常有这种情况。"""
    from pipeline import scheduler

    aid, _ = _seed_rewritten(env)
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET orig_level='review', orig_score=90 "
                  "WHERE article_id=555")
    msg = scheduler.auto_pick_best(aid, push=False, account_id=1)
    assert "已自动选定" in msg, msg
    assert db.get_task(555, 1)["picked"] == 1


def test_auto_pick_keeps_already_drafted_version(env):
    """已经投过草稿的稿子, 再次出稿时不能被自动改选到别的版本。

    踩过的坑: auto_pick_best 只从 status='rewritten' 里挑, 已 drafted 的版本被排除,
    于是重跑后会把 picked 换到新版本 —— 下次不带 --variant 投递就换了稿。
    """
    from pipeline import scheduler

    aid, _ = _seed_rewritten(env)
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        scheduler.auto_pick_best(aid, push=True, account_id=1)
    msg = scheduler.auto_pick_best(aid, push=False, account_id=1)
    assert "已有草稿" in msg, msg
    assert db.get_task(555, 1)["picked"] == 1


def test_scheduler_auto_push_still_refused_second_time(env):
    """登记生效后, 防重复的读端必须能看见这个号。

    之所以不去跑第二次 `auto_pick_best`: 那会先卡在"账号未配置"的路由检查,
    走不到防重复那一步(本地无 cookie/AppSecret)。守卫点是 `_pushed_to`, 直接断言它。
    """
    from pipeline import scheduler
    from publishers import dispatch

    aid, html = _seed_rewritten(env)
    # 投之前: 读端看不见任何号 —— 这正是原来三条自动路径的处境
    assert dispatch._pushed_to(str(html)) == set()
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        scheduler.auto_pick_best(aid, push=True, account_id=1)
    # 投之后: 读端必须看见号 1, 下一轮才不会重复投
    assert dispatch._pushed_to(str(html)) == {1}, "自动路径没登记 ⇒ 防重复对它是隐形的"


def test_auto_pick_never_pushes_risk(env, monkeypatch):
    """auto_push_review=1 只放行 review，连续照搬（risk）必须留人工。"""
    from pipeline import scheduler

    monkeypatch.setattr(settings, "auto_push_review", True)
    make_task(orig_level="risk", compliance="clean", status="rewritten")
    with patch("publishers.dispatch.push_draft", return_value=Result()) as p:
        msg = scheduler.auto_pick_best(555, push=True, account_id=1)
    assert "risk" in msg and "跳过" in msg, msg
    assert p.called is False
    assert db.get_task(555, 1)["status"] != "drafted"


def test_auto_pick_never_pushes_warn(env, monkeypatch):
    """含极限词（warn）的版本不自动投，避免广告法风险。"""
    from pipeline import scheduler

    monkeypatch.setattr(settings, "auto_push_review", True)
    make_task(orig_level="review", compliance="warn", status="rewritten")
    with patch("publishers.dispatch.push_draft", return_value=Result()) as p:
        msg = scheduler.auto_pick_best(555, push=True, account_id=1)
    assert "极限词" in msg and "跳过" in msg, msg
    assert p.called is False
    assert db.get_task(555, 1)["status"] != "drafted"


def test_auto_pick_refuses_heavy_flavor(env, monkeypatch):
    """AI 味重(文风分低于下限)的版本不许自动投 —— 原创分再高也不行。"""
    from pipeline import scheduler

    monkeypatch.setattr(settings, "auto_push_min_flavor", 60)
    aid, _ = _seed_rewritten(env, flavor=30)   # heavy 档
    with patch("publishers.dispatch.push_draft", return_value=Result()) as p:
        msg = scheduler.auto_pick_best(aid, push=True, account_id=1)
    assert "跳过" in msg and "AI 味" in msg, msg
    assert p.called is False, "heavy 版本绝不能自动投"
    assert db.get_task(555, 1)["status"] == "rewritten"


def test_auto_pick_allows_natural_flavor(env, monkeypatch):
    from pipeline import scheduler

    monkeypatch.setattr(settings, "auto_push_min_flavor", 60)
    aid, _ = _seed_rewritten(env, flavor=90)
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        msg = scheduler.auto_pick_best(aid, push=True, account_id=1)
    assert "已投草稿" in msg, msg


def test_flavor_gate_can_be_disabled(env, monkeypatch):
    """AUTO_PUSH_MIN_FLAVOR=0 时关闭该闸(保留给想手动控制的人)。"""
    from pipeline import scheduler

    monkeypatch.setattr(settings, "auto_push_min_flavor", 0)
    aid, _ = _seed_rewritten(env, flavor=10)
    with patch("publishers.dispatch.push_draft", return_value=Result()):
        msg = scheduler.auto_pick_best(aid, push=True, account_id=1)
    assert "已投草稿" in msg, msg


def test_rank_prefers_natural_over_original(env):
    """多版同分时, 文风分高的优先于原创分高但 AI 味重的。"""
    from pipeline import scheduler

    # v1: 原创 95 / 文风 40; v2: 原创 80 / 文风 95
    make_task()
    with db.session() as c:
        c.execute("UPDATE rewrite_tasks SET status='rewritten', orig_level='safe', "
                  "orig_score=95, flavor_score=40, compliance='clean', dup='' "
                  "WHERE article_id=555 AND variant_no=1")
    from pathlib import Path
    p = Path(settings.output_dir) / "v2.html"
    p.write_text("<p>正文2</p>", encoding="utf-8")
    db.upsert_task(db.Task(article_id=555, variant_no=2, account_id=1, kind="resource",
                           style="hype", theme="blue", mode="rewrite",
                           src_title="原文", new_title="成稿2", src_url="",
                           orig_level="safe", orig_score=80, flavor_score=95,
                           compliance="clean", status="rewritten",
                           md_path=str(p), html_path=str(p)))
    msg = scheduler.auto_pick_best(555, push=False, account_id=1)
    assert "已自动选定 v2" in msg, msg
