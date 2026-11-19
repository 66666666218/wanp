"""爆款加急: 判定阈值、提醒去重、tick 流程。"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings  # noqa: E402
from pipeline import burst  # noqa: E402
from sources.redian_source import Candidate  # noqa: E402


def _cd(read: int = 0, peer: int = 0, age_days: float | None = None) -> Candidate:
    pub = ""
    if age_days is not None:
        pub = (datetime.now() - timedelta(days=age_days)).strftime("%Y-%m-%d %H:%M:%S.%f")
    return Candidate(article_id=42, title="刺绣打字机入口", url="", author="",
                     content="", publish_at=pub, pan_urls=[], my_pan_urls=[],
                     read_num=read, peer_read=peer)


def test_detect_thresholds(monkeypatch):
    monkeypatch.setattr(settings, "burst_read", 1000)
    assert burst.detect(_cd(read=500)) is None
    assert burst.detect(_cd(read=1000)).level == "burst"
    assert burst.detect(_cd(peer=2500)).level == "strong"


def test_detect_rejects_old_high_read(monkeypatch):
    """高阅读但发布太久 = 历史数据, 不算当下爆款。"""
    monkeypatch.setattr(settings, "burst_max_age_days", 3)
    assert burst.detect(_cd(read=2000, age_days=5)) is None


def test_detect_accepts_recent_high_read(monkeypatch):
    monkeypatch.setattr(settings, "burst_max_age_days", 3)
    sig = burst.detect(_cd(read=2000, age_days=1))
    assert sig is not None
    assert sig.age_days is not None
    assert "发布" in sig.reason


def test_daily_limit_strong_extra(monkeypatch):
    monkeypatch.setattr(settings, "burst_daily_cap", 2)
    monkeypatch.setattr(settings, "burst_strong_extra", 2)
    assert burst._daily_limit("burst") == 2
    assert burst._daily_limit("strong") == 4


class _Resp:
    def __init__(self, js):
        self.status_code = 200
        self._js = js
        self.text = ""

    def json(self):
        return self._js


def test_post_webhook_checks_feishu_code(monkeypatch):
    """飞书失败时也返回 HTTP 200, 必须看 body.code。"""
    monkeypatch.setattr(settings, "burst_alert_webhook", "http://example.invalid/hook")
    monkeypatch.setattr(settings, "burst_alert_kind", "feishu")
    monkeypatch.setattr(burst.requests, "post",
                        lambda *a, **k: _Resp({"code": 19024, "msg": "bad"}))
    assert burst._post_webhook("爆款") is False
    monkeypatch.setattr(burst.requests, "post",
                        lambda *a, **k: _Resp({"code": 0, "msg": "success"}))
    assert burst._post_webhook("爆款") is True


def test_generate_skips_read_only_account(monkeypatch):
    """只读号不要先生成再投放失败。"""
    monkeypatch.setattr(settings, "burst_auto_gen", True)
    monkeypatch.setattr(settings, "burst_daily_cap", 2)
    monkeypatch.setattr(burst, "_write_ok", lambda *a, **k: (False, "只能读后台"))
    sig = burst.detect(_cd(read=1500))
    msg = burst.generate(sig, account_id=1)
    assert "只读" in msg


def test_send_test_without_webhook(monkeypatch):
    monkeypatch.setattr(settings, "burst_alert_webhook", "")
    assert burst.send_test() is False


def test_alert_writes_jsonl_and_dedups(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_alert_webhook", "")
    burst.clear_state()
    sig = burst.detect(_cd(read=1200))
    assert sig is not None
    burst.alert(sig, kind="found", message="草稿已出 3 版")
    burst.alert(sig, kind="found", message="重复")
    p = tmp_path / "burst_alerts.jsonl"
    lines = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 1
    assert lines[0]["article_id"] == 42
    assert "刺绣打字机" in lines[0]["title"]


def test_tick_alert_only_when_auto_gen_off(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_auto_gen", False)
    monkeypatch.setattr(settings, "burst_enabled", True)
    burst.clear_state()
    sig = burst.detect(_cd(read=1500))
    seen: list[tuple] = []
    monkeypatch.setattr(burst, "scan", lambda **k: [sig])
    monkeypatch.setattr(burst, "generate", lambda *a, **k: "不应调用")
    monkeypatch.setattr(burst, "alert", lambda s, kind="found", message="": seen.append((s.article_id, kind)))
    out = burst.tick(account_id=1)
    assert seen == [(42, "found")]
    assert out and "仅提醒" in out[0]


def test_tick_generates_and_alerts(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_auto_gen", True)
    monkeypatch.setattr(settings, "burst_enabled", True)
    burst.clear_state()
    sig = burst.detect(_cd(read=1500))
    seen: list[tuple] = []
    monkeypatch.setattr(burst, "scan", lambda **k: [sig])
    monkeypatch.setattr(burst, "generate", lambda *a, **k: "草稿已出 3 版; 已自动选定 v1")
    monkeypatch.setattr(burst, "alert", lambda s, kind="found", message="": seen.append((kind, message)))
    out = burst.tick(account_id=1)
    assert seen and seen[0][0] == "draft"
    assert "草稿已出" in out[0]


def test_scan_skips_resource_that_already_covered_enough_accounts(monkeypatch):
    """加急扫描也要受「每资源每天最多几个号」约束。

    ★ 回归 2026-11-15 实测: 04:20 加急 + 05:06 正常轮, 同一个号 46 分钟内
      同一资源出了两篇。加急走 evaluate→scan→generate, 不经过 allocate 的 hold,
      只看 blocks 的话资源上限会被整个绕过去。
    """
    from pipeline import decider

    monkeypatch.setattr(settings, "burst_enabled", True)
    monkeypatch.setattr(settings, "burst_read", 1000)
    monkeypatch.setattr(settings, "decide_max_accounts_per_res", 8)
    monkeypatch.setattr(settings, "burst_max_age_days", 30)

    hot = _cd(read=5000, age_days=1)
    hot.res_key = "res_hot"
    fresh = _cd(read=5000, age_days=1)
    fresh.article_id = 43
    fresh.res_key = "res_fresh"

    made = []

    def _fake_eval(**kw):
        for cd, cov, mine in ((hot, 9, False), (fresh, 2, False)):
            d = decider.Decision(cd=cd, score=70.0)
            d.res_cov, d.res_self = cov, mine
            made.append(d)
        return made

    monkeypatch.setattr(decider, "evaluate", _fake_eval)
    sigs = burst.scan(days=7, account_id=99, limit=5)
    assert [s.article_id for s in sigs] == [43]

    # 开关关掉 → 两个都放行
    monkeypatch.setattr(settings, "decide_max_accounts_per_res", 0)
    made.clear()
    sigs2 = burst.scan(days=7, account_id=99, limit=5)
    assert sorted(s.article_id for s in sigs2) == [42, 43]


def test_generate_force_bypasses_daily_cap(tmp_path, monkeypatch):
    """加急名额满了仍允许人工放行指定爆款；普通调用只提醒并给出放行命令。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_auto_gen", True)
    monkeypatch.setattr(settings, "burst_daily_cap", 2)
    monkeypatch.setattr(settings, "burst_strong_extra", 0)
    monkeypatch.setattr(settings, "burst_over_quota", False)
    monkeypatch.setattr(burst, "_write_ok", lambda *a, **k: (True, ""))
    monkeypatch.setattr(burst, "_quota_full", lambda *a, **k: True)
    burst.clear_state()
    st = burst._load_state()
    st["generated"] = {"1:101": 1.0, "1:102": 2.0}
    st["articles"] = {"101": [1], "102": [1]}
    burst._save_state(st)

    sig = burst.detect(_cd(read=1500))
    assert sig is not None and sig.article_id == 42

    msg = burst.generate(sig, account_id=1)
    assert "名额已满" in msg
    assert "--id 42 --force" in msg

    class _Task:
        status = "rewritten"

    monkeypatch.setattr("pipeline.runner.process", lambda *a, **k: [_Task()])
    monkeypatch.setattr("pipeline.scheduler.auto_pick_best",
                        lambda *a, **k: "已投草稿 v1")
    monkeypatch.setattr(burst.db, "list_tasks", lambda *a, **k: [])

    msg = burst.generate(sig, account_id=1, force=True)
    assert msg.startswith("草稿已出")
    assert "手动放行" in msg


def test_paused_account_skipped_even_with_over_quota(tmp_path, monkeypatch):
    """配额 0 = 停铺，即使 BURST_OVER_QUOTA=1 也不许加急。

    ★ 2026-11-19 回归：旧逻辑只有 `_quota_full(...) and not burst_over_quota`，
      over_quota=True 时条件被短路，停铺号照样被出稿（实测号 9 在 00:11 出了 2 篇）。
    """
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_auto_gen", True)
    monkeypatch.setattr(settings, "burst_daily_cap", 3)
    monkeypatch.setattr(settings, "burst_over_quota", True)   # 关键：超额加急是开的
    monkeypatch.setattr(settings, "per_account_progress", True)
    monkeypatch.setattr(settings, "daily_quota_overrides", {9: 0})
    monkeypatch.setattr(settings, "daily_quota", 2)
    monkeypatch.setattr(burst, "_write_ok", lambda *a, **k: (True, ""))
    burst.clear_state()
    sig = burst.detect(_cd(read=1500))
    assert sig is not None

    msg = burst.generate(sig, account_id=9)
    assert "已停铺" in msg
    assert "--force" in msg
    # 没有调用 runner，说明确实没出稿
    assert burst._load_state()["generated"] == {}


def test_order_targets_priority(monkeypatch):
    monkeypatch.setattr(settings, "burst_priority_accounts", [6, 5, 1])
    assert burst.order_targets([1, 2, 4, 5, 6]) == [6, 5, 1, 2, 4]


def test_per_account_cap_lets_other_accounts_generate(tmp_path, monkeypatch):
    """加急名额按号计：号1 满了，号2 仍可吃同一条爆款。

    ★ 2026-11-17 起同一篇爆款**可以铺多个号**（运营口径"可以发重复的，
      只要是爆款文章就行"），靠 `DECIDE_MAX_ACCOUNTS_PER_RES` 兜总铺量。
    """
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_auto_gen", True)
    monkeypatch.setattr(settings, "burst_daily_cap", 1)
    monkeypatch.setattr(settings, "burst_strong_extra", 0)
    monkeypatch.setattr(settings, "burst_global_cap", 6)
    monkeypatch.setattr(settings, "burst_over_quota", True)
    monkeypatch.setattr(settings, "decide_max_accounts_per_res", 0)
    monkeypatch.setattr(burst, "_write_ok", lambda *a, **k: (True, ""))
    monkeypatch.setattr(burst, "_quota_full", lambda *a, **k: False)
    burst.clear_state()
    st = burst._load_state()
    st["generated"] = {"1:101": 1.0}
    st["articles"] = {"101": [1]}
    burst._save_state(st)

    sig = burst.detect(_cd(read=1500))
    assert sig is not None

    assert "名额已满" in burst.generate(sig, account_id=1)

    class _Task:
        status = "rewritten"

    monkeypatch.setattr("pipeline.runner.process", lambda *a, **k: [_Task()])
    monkeypatch.setattr("pipeline.scheduler.auto_pick_best",
                        lambda *a, **k: "已投草稿 v1")
    monkeypatch.setattr(burst.db, "list_tasks", lambda *a, **k: [])

    msg = burst.generate(sig, account_id=2)
    assert msg.startswith("草稿已出")
    st2 = burst._load_state()
    assert "2:42" in st2["generated"]
    assert st2["articles"]["42"] == [2]

    # 号3 同样可以吃同一篇（换号铺量是允许的）
    msg3 = burst.generate(sig, account_id=3)
    assert msg3.startswith("草稿已出")
    st3 = burst._load_state()
    assert st3["articles"]["42"] == [2, 3]

    # 但同一个号不能再出第二次
    assert "已为该篇加急出过稿" in burst.generate(sig, account_id=2)


def test_generate_counts_accounts_by_resource_not_article(tmp_path, monkeypatch):
    """同一资源的不同文章必须合并计数 —— 否则 8 的上限会变成 8×N。

    ★ 回归 2026-11-17: #12341 和 #12335 同属 f365b97afaf6, 前者按 article_id
      数到 8 个号、后者又从 0 数起再铺 2 个, 资源层面合计 10 个号,
      13 个号里 10 个发了同一篇 lovei 测试入口。
    """
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_auto_gen", True)
    monkeypatch.setattr(settings, "burst_daily_cap", 1)
    monkeypatch.setattr(settings, "burst_strong_extra", 0)
    monkeypatch.setattr(settings, "burst_global_cap", 99)
    monkeypatch.setattr(settings, "burst_over_quota", True)
    monkeypatch.setattr(settings, "decide_max_accounts_per_res", 3)
    monkeypatch.setattr(burst, "_write_ok", lambda *a, **k: (True, ""))
    monkeypatch.setattr(burst, "_quota_full", lambda *a, **k: False)
    # 本地库: 两个号今天已经用同一资源铺过另一篇文章（普通调度推进的）
    monkeypatch.setattr("pipeline.decider.today_resource_accounts",
                        lambda: {"res_x": {1, 2}})
    burst.clear_state()
    st = burst._load_state()
    # 加急通道已经交出去 1 个号
    st["articles"] = {"42": [4]}
    burst._save_state(st)

    cd = _cd(read=1500)
    cd.res_key = "res_x"
    sig = burst.detect(cd)
    assert sig is not None

    assert burst._res_accounts(burst._load_state(), cd) == [1, 2, 4]

    msg = burst.generate(sig, account_id=5)
    assert "已铺 3 个号" in msg and "--force" in msg

    # 已铺过的号不受影响（幂等：会被"已为该篇出过稿"或出稿流程挡住）
    st = burst._load_state()
    assert burst._article_accounts(st, 42) == [4]


def test_generate_respects_max_accounts_per_res(tmp_path, monkeypatch):
    """加急通道也要守"每资源每天最多铺 N 个号"。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(settings, "burst_auto_gen", True)
    monkeypatch.setattr(settings, "burst_daily_cap", 1)
    monkeypatch.setattr(settings, "burst_strong_extra", 0)
    monkeypatch.setattr(settings, "burst_global_cap", 99)
    monkeypatch.setattr(settings, "burst_over_quota", True)
    monkeypatch.setattr(settings, "decide_max_accounts_per_res", 2)
    monkeypatch.setattr(burst, "_write_ok", lambda *a, **k: (True, ""))
    monkeypatch.setattr(burst, "_quota_full", lambda *a, **k: False)
    burst.clear_state()
    st = burst._load_state()
    st["articles"] = {"42": [1, 2]}
    burst._save_state(st)

    sig = burst.detect(_cd(read=1500))
    msg = burst.generate(sig, account_id=3)
    assert "已铺 2 个号" in msg and "--force" in msg

    # 已铺过的号仍可继续（幂等：会被"已为该篇出过稿"挡住）
    st = burst._load_state()
    assert burst._article_accounts(st, 42) == [1, 2]
