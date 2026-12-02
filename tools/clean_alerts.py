# -*- coding: utf-8 -*-
"""告警卫生:把"已经不再成立的告警"摘掉。

## 为什么需要它
`raise_alert` 按 `(kind, key)` 去重、`resolve_alert` 负责摘,但**摘的动作
要有人在正确时机调**。历史上漏了两处:

1. `preflight_fail` 的 key 曾是**任务 id**,任务发了/取消了就再没人碰它
   ⇒ 告警永远挂在"未解决"。未解决列表一旦不能当待办清单用,人就不看了。
2. 节律类红灯(休息日/日限/冷却)本来就**不是故障**,却按告警报了。

代码侧已分别改成"按账号聚合 + 成功后摘"和"节律类只记日志"(2026-11-20)。
本工具负责把**存量**那批清掉。

## 判定(只做减法,不动真问题)
- `preflight_fail` 且 key 是**纯数字任务 id** (老形态):
  - 任务不存在 / 任务已不是 pending ⇒ 摘(它已经不再"发前"了)
  - 任务仍 pending ⇒ 留着
- 任何 kind:消息里出现节律词且 level=warning ⇒ 摘(节律不是故障)

## 用法
    python tools/clean_alerts.py --dry-run
    python tools/clean_alerts.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Alert, PublishTask  # noqa: E402
from app.services.alerting import resolve_alert  # noqa: E402

#: 与 scheduler._PREFLIGHT_RHYTHM 同源。这里抄一份是因为工具要能独立跑
#: (不想为了一个字符串 import 整个调度器模块)。
_RHYTHM = ("休息日", "已达上限", "冷却中", "静默时段", "发育不足", "warm_level")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    with get_session_factory()() as db:
        rows = list(db.scalars(select(Alert).where(
            Alert.resolved_at.is_(None))).all())
        n_task = n_rhythm = 0
        for a in rows:
            why = ""
            if (a.kind == "preflight_fail" and (a.key or "").isdigit()):
                t = db.get(PublishTask, int(a.key))
                if t is None:
                    why = "任务已不存在"
                elif t.status != "pending":
                    why = f"任务已 {t.status}"
            if not why and a.level == "warning" and any(
                    k in (a.message or "") for k in _RHYTHM):
                why = "节律类,不是故障"
            if not why:
                continue
            tag = "任务" if not why.startswith("节律") else "节律"
            print(f"摘 [{a.level}] {a.kind}/{a.key} ({why}) {a.message[:56]}")
            if args.dry_run:
                continue
            resolve_alert(db, a.kind, a.key)
            if tag == "任务":
                n_task += 1
            else:
                n_rhythm += 1

        if args.dry_run:
            print("\n(--dry-run,未改库)")
        else:
            print(f"\n已摘 {n_task + n_rhythm} 条(任务过期 {n_task} / 节律噪音 {n_rhythm})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
