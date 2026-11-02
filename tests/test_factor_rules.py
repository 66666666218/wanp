"""服务端因子重算（2.1.3）：原始字段上云，客户端分数不再被信任。"""
from __future__ import annotations

from datetime import datetime, timedelta

from server import decide_rules as d
from server import factor_rules as f


def _raw(**kw):
    base = {
        "title": "2026工作计划Excel模板",
        "content": "正文" * 200,
        "res_repost": 3,
        "repost": 2,
        "read_num": 0,
        "peer_read": 1200,
        "my_pan_urls": ["https://pan.baidu.com/s/x"],
        "publish_at": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        "created_at": "",
        "history_titles": ["Excel模板合集", "PPT模板", "简历模板", "合同模板", "表格模板"],
        "signals": {"demand": {"score": 70, "conf": 1, "note": "需求强"}},
    }
    base.update(kw)
    return base


def test_category_by_specificity():
    assert f.category("2026工作计划Excel模板") == "模板素材"
    assert f.category("公务员考试真题题库") == "考试资料"
    assert f.category("随便一个标题") == f.CAT_OTHER


def test_deterministic_factors():
    raw = _raw()
    assert f.supply(raw)["score"] == 45.5
    assert f.bench(raw)["conf"] == 0.6
    assert f.money(raw)["score"] == 76.0
    assert f.fresh(raw)["score"] >= 92
    assert f.fit(raw)["score"] == 100


def test_risk_deny_returns_hard_block():
    raw = _raw(title="高性价比人生指南PDF｜388页")
    factors, hard = f.factors_from_raw(
        raw, lambda t, c: ("deny", ["文档搬运"]) if "388页" in t else ("allow", []))
    assert hard == ["文档搬运"]
    assert next(x for x in factors if x["key"] == "risk")["score"] == 0


def test_raw_beats_client_factor_scores():
    cand = {
        "article_id": 1,
        "title": "2026工作计划Excel模板",
        "blocks": [],
        "raw": _raw(),
        # 客户端故意把因子全打成 0，服务端必须按 raw 重算
        "factors": [{"key": "demand", "score": 0, "conf": 1.0}],
    }
    out = d.evaluate_candidate(cand, policy_eval=lambda t, c: ("allow", []))
    assert out["score"] > d.PASS_LINE
    assert out["action"] == "publish"
    keys = {x["key"] for x in out["factors"]}
    assert {"supply", "bench", "money", "fresh", "fit", "risk"} <= keys


def test_deny_raw_forces_skip():
    cand = {"article_id": 2, "title": "高性价比人生指南PDF｜388页", "blocks": [],
            "raw": _raw(title="高性价比人生指南PDF｜388页")}
    out = d.evaluate_candidate(
        cand, policy_eval=lambda t, c: ("deny", ["文档搬运"]))
    assert out["action"] == "skip"
    assert "文档搬运" in out["blocks"]
