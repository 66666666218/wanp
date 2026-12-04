# -*- coding: utf-8 -*-
"""夸克 rename 探针 v2:分三种情况试,定位 23008 到底是哪来的。

v1 结论:建目录 OK(fid 拿到),但 rename 报 `23008 file is doloading[存在同名文件]`。
候选原因:①建目录后服务端还没就绪;②名字里的全角【】:;③body 缺参数。
一次只变一个变量,否则永远不知道是哪条。

用法: python -X utf8 tools/_quark_rename_probe2.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.pan_accounts import primary_cookie  # noqa: E402
from vendor.quark_transfer import QUARK_FILE_API, QuarkError, QuarkTransfer  # noqa: E402


def try_rename(q, fid, new_name, extra=None, wait=2.0):
    time.sleep(wait)
    body = {"fid": fid, "file_name": new_name}
    if extra:
        body.update(extra)
    try:
        r = q._request("POST", "/1/clouddrive/file/rename", api=QUARK_FILE_API, json=body)
        return True, f"code={r.get('code')}"
    except QuarkError as exc:
        return False, str(exc)[:80]


def main() -> int:
    ck = primary_cookie("quark")
    if not ck:
        print("✗ 无夸克 cookie")
        return 1
    q = QuarkTransfer(ck)
    made: list[str] = []

    def mk(name):
        fid = q._mk_dir("0", name)
        made.append(fid)
        print(f"  建 {name!r} → {fid}")
        return fid

    # A:纯 ASCII 名,等 2s
    print("[A] 纯 ASCII 名 + 等待 2s")
    fid = mk("probe_aaa")
    ok, msg = try_rename(q, fid, "probe_bbb")
    print(f"   {'✓' if ok else '✗'} {msg}")

    # B:全角符号名(复现生产里的脏名字形态)
    print("[B] 带全角【】:的名字")
    fid2 = mk("probe_ccc【公众号：测试】")
    ok2, msg2 = try_rename(q, fid2, "probe_ddd【公众号：测试】")
    print(f"   {'✓' if ok2 else '✗'} {msg2}")

    # C:纯 ASCII 名 + 带 to_pdir_fid
    print("[C] 纯 ASCII 名 + to_pdir_fid=0")
    fid3 = mk("probe_eee")
    ok3, msg3 = try_rename(q, fid3, "probe_fff", extra={"to_pdir_fid": "0"})
    print(f"   {'✓' if ok3 else '✗'} {msg3}")

    # 读回核对
    time.sleep(1.5)
    names = {str(x.get("file_name")) for x in q._list_dir("0")}
    print("\n根目录现状(只列探针相关的):")
    for n in sorted(x for x in names if "probe" in x):
        print("  ", n)

    # 清理
    print("\n清理临时目录:")
    for fid in made:
        d = q.delete_files([fid])
        print(f"   {fid[:8]}… → {d.get('message')}")

    print("\n结论:")
    print(f"  A(普通名):{'可用' if ok else '不可用'}")
    print(f"  B(全角名):{'可用' if ok2 else '不可用'}")
    print(f"  C(带 to_pdir_fid):{'可用' if ok3 else '不可用'}")
    return 0 if (ok or ok3) else 2


if __name__ == "__main__":
    raise SystemExit(main())
