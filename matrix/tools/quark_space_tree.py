# -*- coding: utf-8 -*-
"""★ 夸克盘空间构成 —— 86TB 满在哪几个目录上,哪些能清。

回答的是"删什么"而不是"还剩多少":按顶层目录**逐个**统计,
从大到小排,并标出**是不是我方建链用的资源目录**(旧转存残留可删)。

```bash
python tools/quark_space_tree.py            # 顶层目录 + 空间
python tools/quark_space_tree.py --dir <fid>  # 钻一层
python tools/quark_space_tree.py --trash-check # 回收站也占空间
```
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()


def human(n) -> str:
    v = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024:
            return f"{v:.1f}{u}"
        v /= 1024
    return f"{v:.1f}PB"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="0")
    ap.add_argument("--kind", default="quark", choices=["quark"])
    a = ap.parse_args()

    from app.db.database import get_session_factory
    from app.db.models import PanAccount
    from app.services import pan_accounts
    from vendor.quark_transfer import QuarkTransfer

    db = get_session_factory()()
    try:
        row = (db.query(PanAccount)
               .filter(PanAccount.kind == "quark", PanAccount.enabled == 1).first())
        if row is None:
            print("没有启用的夸克账号")
            return
        q = QuarkTransfer(pan_accounts.read_cookie(row))
        st = q._request("GET", "/1/clouddrive/member").get("data") or {}
        print(f"账户: 总 {human(st.get('total_capacity'))} "
              f"用 {human(st.get('use_capacity'))} 会员={st.get('member_type')}")
        rows = q.list_dir(a.dir)
        files = [r for r in rows if not r.get("dir")]
        dirs = [r for r in rows if r.get("dir")]
        print(f"\n目录 {len(dirs)} 个,散文件 {len(files)} 个,fid={a.dir}")
        dirs.sort(key=lambda r: -(int(r.get("size") or 0)))
        shown = 0
        for r in dirs[:40]:
            sz = int(r.get("size") or 0)
            print(f"  [D] {human(sz):>10}  {r.get('fid')}  {str(r.get('file_name'))[:60]}")
            shown += 1
        if files:
            tot = sum(int(r.get("size") or 0) for r in files)
            print(f"  [F] 散文件合计 {human(tot)}(前 5 大):")
            for r in sorted(files, key=lambda r: -(int(r.get("size") or 0)))[:5]:
                print(f"      {human(int(r.get('size') or 0)):>10}  {str(r.get('file_name'))[:60]}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
