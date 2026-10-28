"""草稿箱回填登记测试(全离线)。

背景: 只有走本项目代码建的草稿才会写 `pushed_accounts`。用户在公众号后台
**手工建的草稿, 系统里查不到"投过"这个事实**, 防重复对它们完全失效。
`main.py mpscan` 就是补这件事: 读后台草稿箱 → 按标题精确匹配我方成稿 →
把"本号已投"登记回库。

这里钉四件事:
  1. 标题归一化够用但没有过度宽松(宁可漏登记, 不许误登记);
  2. 已登记的不重复登记;
  3. 默认只报告不写库(--apply 才写);
  4. 写库后 `dispatch._pushed_to` 真的能看见这条新登记。
"""
from __future__ import annotations

import json

import pytest

import main
from config.settings import settings
from core import db as _db
from publishers import mp_draft, mp_store
from publishers.mp_draft import DraftResult
from publishers.mp_session import MPAccount


# ---------------------------------------------------------------- 造数据
def _mp(aid: int = 2) -> MPAccount:
    return MPAccount(id=aid, name=f"号{aid}", token="tk", bizuin="456",
                     cookies={"slave_sid": "x"})


def _task(title: str, html: str = "/out/a.html", account_id: int = 0,
          pushed: str = "") -> _db.Task:
    t = _db.Task(article_id=1, variant_no=1, style="practical", theme="green",
                 mode="rewrite", account_id=account_id, kind="resource",
                 src_title="原文标题", new_title=title, src_url="")
    t.html_path = html
    _db.upsert_task(t)
    if pushed:
        with _db.session() as c:
            c.execute("UPDATE rewrite_tasks SET pushed_accounts=? WHERE html_path=?",
                      (pushed, html))
            c.commit()
    return t


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    return tmp_path


def _patch_drafts(monkeypatch, items: list[dict]) -> None:
    """替掉后台草稿列表, 不联网。"""
    def _f(acct, max_count: int = 300, page: int = 20):
        return DraftResult(ok=True, media_id=json.dumps(items, ensure_ascii=False))
    monkeypatch.setattr(mp_draft, "list_all_drafts", _f)


def _ns(**kw):
    import argparse

    d = {"account": 0, "apply": False, "limit": 50}
    d.update(kw)
    return argparse.Namespace(**d)


# ---------------------------------------------------------------- 归一化
def test_norm_title_strips_common_noise():
    assert main._norm_title("【测试勿发】某标题") == "某标题"
    assert main._norm_title("  某标题  ") == "某标题"
    assert main._norm_title("某标题\u3000二") == "某标题 二"


def test_norm_title_unifies_quotes():
    """中文引号/英文引号在后台与库里常不一致, 不统一就匹配不上。"""
    assert main._norm_title("《高性价比》指南") == main._norm_title("《高性价比》指南")
    assert main._norm_title('“引号”测试') == main._norm_title("引号测试")


def test_norm_title_does_not_merge_different_titles():
    """★ 反向保护: 归一化不能宽松到把两篇不同的稿子当成一篇。"""
    assert main._norm_title("2027国考岗位表") != main._norm_title("2027国考职位表")


# ---------------------------------------------------------------- 扫描
def test_scan_reports_without_writing(env, monkeypatch, capsys):
    _task("已经很旧的稿", "/out/x.html")
    monkeypatch.setattr(mp_store, "list_all", lambda: [_mp(2)])
    _patch_drafts(monkeypatch, [{"title": "已经很旧的稿", "appmsgid": "100000999"}])
    assert main.cmd_mpscan(_ns()) == 0
    # 默认不写库
    with _db.session() as c:
        raw = c.execute("SELECT pushed_accounts FROM rewrite_tasks "
                        "WHERE html_path='/out/x.html'").fetchone()[0]
    assert not raw
    assert "需回填 1 条" in capsys.readouterr().out


def test_scan_apply_writes_and_dispatch_sees_it(env, monkeypatch):
    from publishers import dispatch

    _task("待回填的稿", "/out/y.html")
    monkeypatch.setattr(mp_store, "list_all", lambda: [_mp(2)])
    _patch_drafts(monkeypatch, [{"title": "待回填的稿", "appmsgid": "100000777"}])
    assert main.cmd_mpscan(_ns(apply=True)) == 0
    # 登记成功, 而且 dispatch 的防重复真的看得见
    assert dispatch._pushed_to("/out/y.html") == {2}
    with _db.session() as c:
        row = c.execute("SELECT pushed_accounts, draft_media_id, status "
                        "FROM rewrite_tasks WHERE html_path='/out/y.html'").fetchone()
    assert row["pushed_accounts"] == "2:100000777"
    assert row["draft_media_id"] == "100000777"
    assert row["status"] == "drafted"


def test_scan_skips_already_registered(env, monkeypatch):
    _task("已登记过的稿", "/out/z.html", pushed="1:100000051,2:100000847")
    monkeypatch.setattr(mp_store, "list_all", lambda: [_mp(2)])
    _patch_drafts(monkeypatch, [{"title": "已登记过的稿", "appmsgid": "100000847"}])
    assert main.cmd_mpscan(_ns(apply=True)) == 0
    with _db.session() as c:
        raw = c.execute("SELECT pushed_accounts FROM rewrite_tasks "
                        "WHERE html_path='/out/z.html'").fetchone()[0]
    assert raw == "1:100000051,2:100000847", "不该重复登记或改掉别的号"


def test_scan_matches_by_source_title_too(env, monkeypatch):
    """成稿标题被改过也能认出来 —— src_title 也参与匹配。"""
    _task("模型改过的标题", "/out/s.html")
    monkeypatch.setattr(mp_store, "list_all", lambda: [_mp(2)])
    _patch_drafts(monkeypatch, [{"title": "原文标题", "appmsgid": "100000888"}])
    assert main.cmd_mpscan(_ns(apply=True)) == 0
    from publishers import dispatch

    assert dispatch._pushed_to("/out/s.html") == {2}


def test_scan_ignores_unrelated_drafts(env, monkeypatch):
    """后台里用户自己的稿子不能被误登记 —— 否则会凭空挡住我们自己的稿。"""
    _task("我们的稿", "/out/u.html")
    monkeypatch.setattr(mp_store, "list_all", lambda: [_mp(2)])
    _patch_drafts(monkeypatch, [{"title": "用户自己写的东西|入口", "appmsgid": "1"},
                                {"title": "完全不相干", "appmsgid": "2"}])
    assert main.cmd_mpscan(_ns(apply=True)) == 0
    with _db.session() as c:
        raw = c.execute("SELECT pushed_accounts FROM rewrite_tasks "
                        "WHERE html_path='/out/u.html'").fetchone()[0]
    assert not raw


def test_scan_without_accounts(env, monkeypatch, capsys):
    monkeypatch.setattr(mp_store, "list_all", lambda: [])
    assert main.cmd_mpscan(_ns()) == 1
    assert "mplogin" in capsys.readouterr().out
