# -*- coding: utf-8 -*-
"""把浏览器会话里的现行 cookie 回写到凭据库 —— CLI 壳。

核心逻辑在 `app/services/cookie_sync.py`(采集自愈也调它)。这个脚本只负责
"人想手动看一眼/手动抄一次"的场景。

背景(2026-11-09 实测):库里微博 SUB 比浏览器里那份旧 4 个字符长度,
`m.weibo.cn` 采集连续 35 轮 `ok=-100` 跳登录页;抄回浏览器那份立刻恢复
(15 条正文)。**所谓"登录失效"其实只是凭据漂移。**

用法:
    python tools/export_cookie.py --id 3            # 回写某个号
    python tools/export_cookie.py --all --dry       # 全平台看差异不写
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.cookie_sync import all_accounts, sync_one  # noqa: E402


def main() -> int:
    dry = "--dry" in sys.argv
    ids: list[int] = []
    if "--id" in sys.argv:
        ids.append(int(sys.argv[sys.argv.index("--id") + 1]))
    accs = all_accounts()
    if ids:
        accs = [a for a in accs if a.id in ids]
    elif "--all" not in sys.argv:
        print("请给 --id <id> 或 --all")
        return 2
    for acc in accs:
        try:
            msg = sync_one(acc, dry=dry)
        except Exception as exc:          # noqa: BLE001
            msg = f"失败:{type(exc).__name__}: {exc}"
        print(f"#{acc.id} {acc.platform}「{acc.nickname or acc.label}」{msg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
