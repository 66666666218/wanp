"""自动停机闸：连续若干轮**一条都发不出去**时，把每日任务停下来。

## 为什么必须停

2026-10-20 三个号全废之后，`daily` 仍然每 3 小时跑一轮、每轮对着被封的号
**撞 20 次**（10 个目标 + 10 个替补）。到 10-25 已经空转 **5 天、约 800 次**。

这不只是白费调用 —— 《QQ频道管理规则》里「**屡教不改**」是**加重条款**：

    一般违规类（违规广告、无授权引流、多账号恶意操作）
      一般情节：封禁 7 天 + 禁止重新申请入群 30 天
      严重情节：封禁 30 天 + 上报平台黑名单 + **永久禁止入群**
    补充说明：多次违规、屡教不改者，将在对应梯度基础上**加重处罚**

也就是说：号已经废了还每轮去撞，等于持续给平台递"屡教不改"的证据，
把一个"等 7 天"的处罚往"30 天 + 黑名单"推。

## 判据要严（别误停）

只认一种情况：**一条都没发出去**，且失败原因**全是**封禁/冻结。
下面这些都不算（它们会自己好，停了反而是损失）：

    · 限流（等一会儿就过）
    · 网络抖动 / 接口 5xx
    · 素材池空（多拿点素材就行）
    · 未入群（补入群就能发）

## 恢复

写文件的 `paused` 字段被清掉就恢复。手工恢复：

    python tools/resume_daily.py            # 清掉停机标记
    python tools/resume_daily.py --status   # 只看状态

或者号池里出现一个**能发的号**（`mark_ok` 之后）自动恢复 —— 见 `note_success()`。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

#: 连续几轮"零成功且全是号的问题"就停机。3 轮 = 约 9 小时（8 轮/天）。
#: 给 3 而不是 1：单轮全灭可能只是那个时间点风控紧，连着 3 轮才说明号真的废了。
PAUSE_AFTER_DEAD_ROUNDS = 3

#: 停机状态文件（放在 data/daily/ 下，与 run.log 同级）。
FILENAME = "autopause.json"


def state_path(daily_dir: str | Path) -> Path:
    return Path(daily_dir) / FILENAME


def load(daily_dir: str | Path) -> dict[str, Any]:
    p = state_path(daily_dir)
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return d if isinstance(d, dict) else {}


def _save(daily_dir: str | Path, data: dict[str, Any]) -> None:
    p = state_path(daily_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def skip_reason(daily_dir: str | Path) -> str:
    """该不该跳过这一轮。空串 = 正常跑。"""
    d = load(daily_dir)
    if not d.get("paused"):
        return ""
    since = d.get("paused_at") or 0
    when = (time.strftime("%m-%d %H:%M", time.localtime(since))
            if since else "未知时间")
    why = d.get("reason") or "连续多轮零产出"
    return (f"自动停机中（{when} 起）：{why}\n"
            f"   号恢复后运行 `python tools/resume_daily.py` 解除，"
            f"或加一个新号后它自己恢复。")


def _is_dead_round(ok: int, banned: int, frozen: int, targets: int) -> bool:
    """这轮是不是"号全废"导致的零产出。

    ⚠️ 必须 `ok == 0` **且** 封禁+冻结覆盖了目标数 —— 只有一两条撞封禁、
    其余发得出去，那叫正常波动，停手是自损。
    """
    if ok > 0 or targets <= 0:
        return False
    return (banned + frozen) >= targets


def record_round(daily_dir: str | Path, *, ok: int, banned: int, frozen: int,
                 targets: int) -> str:
    """记一轮结果，必要时落停机标记。返回给日志用的一句话（空串=不用打印）。"""
    d = load(daily_dir)
    if d.get("paused"):
        return ""
    if not _is_dead_round(ok, banned, frozen, targets):
        if d.get("dead_rounds"):
            d["dead_rounds"] = 0
            _save(daily_dir, d)
        return ""
    n = int(d.get("dead_rounds") or 0) + 1
    d["dead_rounds"] = n
    d["last_zero_at"] = int(time.time())
    if n < PAUSE_AFTER_DEAD_ROUNDS:
        _save(daily_dir, d)
        return (f"   ⚠️ 连续 {n}/{PAUSE_AFTER_DEAD_ROUNDS} 轮一条都没发出去"
                f"（全是封禁/冻结）—— 再这样 {PAUSE_AFTER_DEAD_ROUNDS - n} 轮就自动停机")
    d["paused"] = True
    d["paused_at"] = int(time.time())
    d["reason"] = (f"连续 {n} 轮零产出，失败原因全是「账号被封禁/被冻结」"
                   f"⇒ 判定号池已全废，停止空转（继续撞会按「屡教不改」加重处罚）")
    _save(daily_dir, d)
    return (f"   ⛔ 连续 {n} 轮零产出 ⇒ **自动停机**。"
            f"号恢复后跑 `python tools/resume_daily.py` 解除。")


def note_success(daily_dir: str | Path) -> str:
    """发出去至少一条 ⇒ 清空计数并解除停机。返回给日志用的一句话。"""
    d = load(daily_dir)
    if not d:
        return ""
    was = bool(d.get("paused"))
    d["dead_rounds"] = 0
    d.pop("paused", None)
    d.pop("paused_at", None)
    d.pop("reason", None)
    _save(daily_dir, d)
    return "   ✅ 本轮有产出 ⇒ 自动停机标记已解除" if was else ""


def resume(daily_dir: str | Path) -> bool:
    """手工解除停机。返回是否真的解除过。"""
    d = load(daily_dir)
    if not d.get("paused"):
        return False
    d["dead_rounds"] = 0
    d.pop("paused", None)
    d.pop("paused_at", None)
    d.pop("reason", None)
    _save(daily_dir, d)
    return True
