"""投放层"一篇多号"去重逻辑测试(全离线)。

★ 钉住的规则: 同一篇稿子投给**不同号**是正常需求(做号矩阵就是这么干的),
  只有当**同一个号**已经收到过这篇时才该拦。
  早期实现只按 html 判断, 结果第二号被误拦 —— 这个测试就是防它回退。
"""
from __future__ import annotations

import sqlite3

import pytest

import main as cli
from config.settings import settings

A, B = 1, 2
HTML = "D:/x/outputs/某标题/v1_1_2.html"


@pytest.fixture()
def tmpdb(tmp_path, monkeypatch):
    p = tmp_path / "t.db"
    monkeypatch.setattr(settings, "db_path", str(p))
    # ★ 必须用项目自己的 schema 建表(含 _migrate):
    #   手写的最小表缺 variant_no, 会被 db.connect() 当成 v1 旧库整表重建
    #   (RENAME 到 rewrite_tasks_v1), 刚插进去的行直接消失 —— 测试与实现
    #   必须共用一套结构, 否则测的是个空壳。登记改走 db.mark_pushed 后,
    #   它会通过 db.session() 建连, 绕不开这一步。
    from core import db as _db

    with _db.session() as c:
        c.execute("INSERT INTO rewrite_tasks (id, article_id, variant_no, html_path,"
                  " draft_media_id, pushed_accounts) VALUES (1, 1, 1, ?, '', '')",
                  (HTML,))
    return p


class _Acct:
    def __init__(self, i, name):
        self.id = i
        self.name = name
        self.label = name


def test_first_time_not_blocked(tmpdb):
    assert cli._prior_draft(HTML, A) == "", "第一次投不该被判为已投"


def test_same_account_blocked(tmpdb):
    cli._record_draft_id(HTML, "100000001", _Acct(A, "号A"))
    assert cli._prior_draft(HTML, A) == "100000001"
    assert cli._prior_draft(HTML, B) == "", "★ 同一篇投给另一个号不该被拦"


def test_multi_account_records_both(tmpdb):
    cli._record_draft_id(HTML, "100000001", _Acct(A, "号A"))
    cli._record_draft_id(HTML, "100000847", _Acct(B, "号B"))
    row = cli._draft_row(HTML)
    pushed = cli._parse_pushed(row[2])
    assert pushed == {A: "100000001", B: "100000847"}, "两个号各自的草稿 id 都要留住"
    assert cli._prior_draft(HTML, A) == "100000001"
    assert cli._prior_draft(HTML, B) == "100000847"


def test_rerecord_same_account_keeps_latest(tmpdb):
    cli._record_draft_id(HTML, "1", _Acct(A, "号A"))
    cli._record_draft_id(HTML, "2", _Acct(A, "号A"))
    pushed = cli._parse_pushed(cli._draft_row(HTML)[2])
    assert pushed == {A: "2"}, "同一个号重投应覆盖为自己的最新草稿 id, 不是堆一串"
    assert len(pushed) == 1


def test_parse_pushed_tolerates_garbage():
    assert cli._parse_pushed("") == {}
    assert cli._parse_pushed("1:100,2:200") == {1: "100", 2: "200"}
    assert cli._parse_pushed("坏的,1:100,,x:y") == {1: "100"}, "坏数据不能让整条链路崩"


def test_match_by_filename(tmpdb):
    """用户可能用相对路径/不同盘符传参, 要能按文件名兜底匹配。"""
    assert cli._prior_draft("E:/别处/v1_1_2.html", A) == ""
    cli._record_draft_id("E:/别处/v1_1_2.html", "999", _Acct(A, "号A"))
    assert cli._prior_draft("C:/另一处/v1_1_2.html", A) == "999"


def test_no_row_is_silent(tmpdb):
    """html 不在库里时不能抛异常, 也不能拦投稿。"""
    assert cli._prior_draft("D:/x/outputs/不存在的/v9.html", A) == ""
    cli._record_draft_id("D:/x/outputs/不存在的/v9.html", "1", _Acct(A, "号A"))
