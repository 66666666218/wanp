"""自动停机闸 —— 号全废时别再空转（2026-10-25）。

背景：10-20 三个号全废之后，daily 仍然每 3 小时跑一轮、每轮对着被封的号撞 20 次，
到 10-25 已经空转 5 天约 800 次。而《QQ频道管理规则》里「屡教不改」是加重条款
（一般情节 7 天 → 严重情节 30 天 + 黑名单 + 永久禁止入群）。

所以这组测试钉三件事：
    1. 连续 3 轮「零成功 + 全是封禁/冻结」⇒ 停机；
    2. **有产出就清零**（哪怕只发出去一条）；
    3. 限流 / 网络抖动 / 未入群**都不算**死轮（那些会自己好，停了是自损）。
"""

from __future__ import annotations

from qqdrive.services import autopause


def _dead(d):
    """记一轮「10 个目标、成功 0、全是封禁」。"""
    return autopause.record_round(d, ok=0, banned=10, frozen=0, targets=10)


def test_pauses_after_three_dead_rounds(tmp_path):
    d = tmp_path / "daily"
    assert autopause.skip_reason(d) == "", "一开始不该停机"

    assert _dead(d) != "", "第一轮就该提示还差几轮"
    assert autopause.skip_reason(d) == "", "第一轮不停"

    _dead(d)
    assert autopause.skip_reason(d) == "", "第二轮还不该停"

    msg = _dead(d)
    assert "停机" in msg
    why = autopause.skip_reason(d)
    assert "自动停机中" in why
    assert "屡教不改" in why, "停机原因要说清为什么不能再撞"


def test_one_success_clears_the_counter(tmp_path):
    d = tmp_path / "daily"
    _dead(d)
    _dead(d)
    # 发出去一条 ⇒ 计数清零，不许再往下累计
    autopause.note_success(d)
    _dead(d)
    assert autopause.skip_reason(d) == "", "中间有过产出 ⇒ 不该停机"
    state = autopause.load(d)
    assert state["dead_rounds"] == 1


def test_partial_failure_is_not_a_dead_round(tmp_path):
    """10 个目标里发出去 3 条、7 条封禁 ⇒ 这是正常波动，**不许停机**。"""
    d = tmp_path / "daily"
    for _ in range(5):
        autopause.record_round(d, ok=3, banned=7, frozen=0, targets=10)
    assert autopause.skip_reason(d) == ""


def test_rate_limit_is_not_a_dead_round(tmp_path):
    """全是限流 ⇒ 号没问题，是平台在压速。停了反而错过恢复窗口。"""
    d = tmp_path / "daily"
    for _ in range(5):
        autopause.record_round(d, ok=0, banned=0, frozen=0, targets=10)
    assert autopause.skip_reason(d) == ""


def test_not_joined_is_not_a_dead_round(tmp_path):
    """全是「未入群」⇒ 补入群就好的事，不是号废了。"""
    d = tmp_path / "daily"
    for _ in range(5):
        autopause.record_round(d, ok=0, banned=0, frozen=0, targets=10)
    assert autopause.skip_reason(d) == ""


def test_paused_beats_further_rounds(tmp_path):
    """停机之后再跑几轮也不该把状态改回去（否则会自己复活继续撞）。"""
    d = tmp_path / "daily"
    for _ in range(3):
        _dead(d)
    assert autopause.skip_reason(d)
    _dead(d)
    assert autopause.skip_reason(d), "停机状态不能被后续轮次冲掉"


def test_resume_clears_the_pause(tmp_path):
    d = tmp_path / "daily"
    for _ in range(3):
        _dead(d)
    assert autopause.resume(d) is True
    assert autopause.skip_reason(d) == ""
    assert autopause.resume(d) is False, "没停机时 resume 要返回 False（别假装做了事）"


def test_success_after_pause_resumes(tmp_path):
    """加了一个能发的号 ⇒ 第一轮就发出去了 ⇒ 停机标记自动解除。"""
    d = tmp_path / "daily"
    for _ in range(3):
        _dead(d)
    assert autopause.skip_reason(d)
    msg = autopause.note_success(d)
    assert "解除" in msg
    assert autopause.skip_reason(d) == ""


def test_frozen_counts_as_dead_too(tmp_path):
    """「账号被冻结」和「被封禁」一样算号废了 —— 两种都要能触发停机。"""
    d = tmp_path / "daily"
    for _ in range(3):
        autopause.record_round(d, ok=0, banned=5, frozen=5, targets=10)
    assert autopause.skip_reason(d)


def test_corrupt_state_file_does_not_crash(tmp_path):
    d = tmp_path / "daily"
    d.mkdir(parents=True, exist_ok=True)
    (d / autopause.FILENAME).write_text("{ 坏掉的 json", encoding="utf-8")
    assert autopause.skip_reason(d) == "", "状态文件坏了当没停机，别把任务卡死"
    assert _dead(d) != ""
