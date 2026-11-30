"""把安装版库的 decisions 流水补回仓库库（只读安装版，按主键幂等）。

背景
----
2026-11-30 迁移时 decisions 已并入 24135 行；随后跑全量 pytest 时，
`tests/test_core.py::TestDecisionTable` 直连真实库调 prune_decisions(1)，
把这批流水整表清空（已改该测试到临时库）。本脚本从安装版库按 id 重新补齐，
仓库里已有的行不动。

用法
----
    python tools/restore_decisions.py           # dry-run，报告差多少
    python tools/restore_decisions.py --apply   # 真正写入
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

REPO_DB = Path(r"D:\code\gzhzdfw\data\gzhzdfw.db")
INST_DB = Path(os.path.expandvars(r"%APPDATA%\gzhzdfw-desktop\data\gzhzdfw.db"))

COLS = [
    "id", "article_id", "title", "res_key", "score", "action", "factors", "reasons",
    "blocks", "variants", "style", "theme", "acted", "created_at", "account_id",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写入（否则只报告）")
    args = ap.parse_args()

    for p in (REPO_DB, INST_DB):
        if not p.exists():
            print(f"缺少数据库: {p}")
            return 2

    repo = sqlite3.connect(str(REPO_DB), timeout=30)
    inst = sqlite3.connect(f"file:{INST_DB}?mode=ro", uri=True, timeout=30)

    have = {r[0] for r in repo.execute("SELECT id FROM decisions")}
    inst_rows = inst.execute(f"SELECT {','.join(COLS)} FROM decisions ORDER BY id").fetchall()
    missing = [r for r in inst_rows if r[0] not in have]

    print(f"安装版 decisions: {len(inst_rows)} 行")
    print(f"仓库库已有: {len(have)} 行")
    print(f"拟补: {len(missing)} 行")
    if missing:
        lo = min(r[13] for r in missing if r[13])
        hi = max(r[13] for r in missing if r[13])
        print(
            "时间范围:",
            time.strftime("%m-%d", time.localtime(lo)),
            "→",
            time.strftime("%m-%d", time.localtime(hi)),
        )

    if args.apply and missing:
        insert = (
            f"INSERT INTO decisions ({','.join(COLS)}) "
            f"VALUES ({','.join('?' * len(COLS))})"
        )
        repo.executemany(insert, missing)
        repo.commit()
        seq = repo.execute("SELECT seq FROM sqlite_sequence WHERE name='decisions'").fetchone()
        want = max(r[0] for r in inst_rows) if inst_rows else 0
        if seq is None:
            repo.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('decisions', ?)", (want,))
        elif seq[0] < want:
            repo.execute("UPDATE sqlite_sequence SET seq=? WHERE name='decisions'", (want,))
        repo.commit()
        print(f"已写入 {len(missing)} 行")
        print("仓库库现有:", repo.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], "行")

    repo.close()
    inst.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
