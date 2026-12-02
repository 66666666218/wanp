# -*- coding: utf-8 -*-
"""rename 带重试的最终验证(探针 v4)。

三次实验收敛出的事实:
  v1 建目录后等 1s 改名 → `23008 file is doloading`
  v2 等 2s、不做别的动作 → 三个方案全部 code=0
  v3 先删了几个旧探针目录再建 → 又是 23008(删除是异步任务,目录树处于处理中)
⇒ 23008 **不是参数错、也不是名字冲突**,是"服务端还没就绪"的瞬时态。
⇒ 正确做法:重试,**且不能被别的写操作夹在中间**。

本探针验证:建 → 立即重试改名(2/4/6s)→ 搜索读回 → 清理残留。
用法: python -X utf8 tools/_quark_rename_probe4.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.pan_accounts import primary_cookie  # noqa: E402
from vendor.quark_transfer import QUARK_FILE_API, QuarkError, QuarkTransfer  # noqa: E402


def find(q, name):
    try:
        for h in q.search_files(name):
            if str(h.get("file_name")) == name:
                return str(h.get("fid"))
    except Exception:  # noqa: BLE001
        pass
    return None


def rename_retry(q, fid, new_name, tries=4):
    """改名 + 重试。返回 (ok, 说明)。"""
    last = ""
    for i in range(tries):
        wait = 2 * (i + 1)
        time.sleep(wait)
        try:
            r = q._request("POST", "/1/clouddrive/file/rename", api=QUARK_FILE_API,
                           json={"fid": fid, "file_name": new_name})
            return True, f"第{i + 1}次成功(等待{wait}s, code={r.get('code')})"
        except QuarkError as exc:
            last = str(exc)[:70]
    return False, f"{tries}次全失败:{last}"


def main() -> int:
    ck = primary_cookie("quark")
    if not ck:
        print("✗ 无夸克 cookie")
        return 1
    q = QuarkTransfer(ck)
    tag = str(int(time.time()))[-5:]
    A, B = f"prb{tag}A_原名", f"prb{tag}B_改后"

    fid = q._mk_dir("0", A)
    print(f"[1] 建 {A!r} → {fid}")

    ok, msg = rename_retry(q, fid, B)
    print(f"[2] {msg}")

    time.sleep(1.5)
    has_b, has_a = find(q, B), find(q, A)
    print(f"[3] 搜索:B={has_b}  A={has_a}  fid 一致={has_b == fid}")

    for f in (has_b, has_a):
        if f:
            q.delete_files([f])
    print("[4] 已清理探针目录")

    good = ok and has_b == fid and not has_a
    print("结论:", "✓ 改名可用(重试后生效)" if good else "✗ 仍不可用")
    return 0 if good else 2


if __name__ == "__main__":
    raise SystemExit(main())
