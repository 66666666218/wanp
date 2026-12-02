# -*- coding: utf-8 -*-
"""发前彩排 CLI —— 只亮灯不发送。

用法:
    python -X utf8 tools/preflight.py --task 41
    python -X utf8 tools/preflight.py --account 3 --material 16
    python -X utf8 tools/preflight.py --task 41 --json

逻辑全在 `app/services/preflight.py`(调度器也调它,一份实现两处用)。
退出码:0 全绿 / 1 有红灯。
"""
from __future__ import annotations

import argparse
import json
import sys

sys.path.insert(0, ".")

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account, Material, PublishTask, Target  # noqa: E402
from app.services.preflight import inspect  # noqa: E402

_MARK = {"OK": "[ OK ]", "WARN": "[WARN]", "BAD": "[FAIL]"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", type=int)
    ap.add_argument("--account", type=int)
    ap.add_argument("--material", type=int)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if not a.task and not (a.account and a.material):
        ap.error("需要 --task N,或 --account N --material M")

    with get_session_factory()() as db:
        task = db.get(PublishTask, a.task) if a.task else None
        if a.task and task is None:
            print(f"✗ 任务 #{a.task} 不存在")
            return 1
        acc = db.get(Account, a.account or (task.account_id if task else None))
        mat = db.get(Material, a.material or (task.material_id if task else None))
        if acc is None or mat is None:
            print(f"✗ 账号/素材缺失 acc={a.account} mat={a.material}")
            return 1
        target = db.get(Target, task.target_id) if (task and task.target_id) else None
        res = inspect(db, acc, mat, target, a.task)
        payload = {
            "task": a.task,
            "account": {"id": acc.id, "platform": acc.platform,
                        "name": acc.nickname or acc.label},
            "material": {"id": mat.id, "title": mat.title,
                         "chars": len(res["final_text"])},
            "target": target.key if target else None,
            **res,
        }

    if a.json:
        print(json.dumps(payload, ensure_ascii=False, indent=1, default=str))
        return 1 if payload["bad"] else 0

    print(f"══ 发前彩排 · 任务#{a.task} · {acc.nickname or acc.label}"
          f"({acc.platform}) ══")
    print(f"   素材 #{mat.id} {mat.title}({payload['material']['chars']} 字)"
          f"  目标位 {payload['target'] or '主页/时间线'}")
    print("-" * 72)
    for r in payload["rows"]:
        print(f"{_MARK[r['level']]} {r['layer']} {r['title']}: {r['detail']}")
    print("-" * 72)
    print("最终正文预览:")
    print(payload["final_text"][:600])
    print("-" * 72)
    if payload["bad"]:
        print(f"✗ {payload['bad']} 项红灯 / {payload['warn']} 项警告 —— **不许发**")
        return 1
    print(f"✓ 全绿(警告 {payload['warn']} 项,不阻塞)—— 可以发")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
