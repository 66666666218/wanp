# -*- coding: utf-8 -*-
"""夸克 rename 精确验证:改成 B 之后,根目录里到底是 B 还是 A。

v2 三个方案都返回 code=0,但读回列表为空(很可能是 `_list_dir` 的 fid 缓存
或分页没刷新)—— **接口说成功不等于名字真变了**,这条必须落到实处,
否则接进转存流程就是"以为洗干净了、其实还是同行的公众号名"。

顺带清理 v1/v2 可能残留的探针目录。
用法: python -X utf8 tools/_quark_rename_probe3.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.pan_accounts import primary_cookie  # noqa: E402
from vendor.quark_transfer import QUARK_FILE_API, QuarkTransfer  # noqa: E402

A = "probeA_原目录名"
B = "probeB_已改名"


def find(q, name):
    """按名字搜盘里的条目(根目录 >1 万条时 list_dir 翻不到,只能搜)。"""
    try:
        hits = q.search_files(name)
    except Exception:  # noqa: BLE001
        return None
    for h in hits:
        if str(h.get("file_name")) == name:
            return str(h.get("fid"))
    return None


def main() -> int:
    ck = primary_cookie("quark")
    if not ck:
        print("✗ 无夸克 cookie")
        return 1
    q = QuarkTransfer(ck)

    # 先清历史探针残留(v1 那个停在半路的目录)
    leftovers = [f for n in ("probe", "改名探针") for f in [find(q, n)] if f]
    for nm in ("probe_aaa", "probe_bbb", "probe_ccc【公众号：测试】",
               "probe_ddd【公众号：测试】", "probe_eee", "probe_fff",
               "改名探针_原始名【公众号：测试号】"):
        f = find(q, nm)
        if f:
            leftovers.append(f)
    if leftovers:
        print("[0] 清理历史残留:", len(leftovers), "个")
        q.delete_files(leftovers)
        time.sleep(1)

    fid = q._mk_dir("0", A)
    print(f"[1] 建 {A!r} → {fid}")
    time.sleep(2.5)          # ★ v1 的教训:1s 不够,服务端还在 doloading

    r = q._request("POST", "/1/clouddrive/file/rename", api=QUARK_FILE_API,
                   json={"fid": fid, "file_name": B})
    print(f"[2] rename → code={r.get('code')}")

    time.sleep(2)
    has_b, has_a = find(q, B), find(q, A)
    print(f"[3] 搜索读回:B 存在={bool(has_b)} (fid {has_b})  A 存在={bool(has_a)}")

    # 内容是否还在同一 fid 上(改名不是删除重建)
    same = has_b == fid
    print(f"[4] B 的 fid 与建目录时的 fid 一致:{same}")

    if has_b:
        d = q.delete_files([has_b])
        print(f"[5] 清理:{d.get('message')}")
    if has_a:
        q.delete_files([has_a])
        print("[5b] 旧名残留也一并清理")

    ok = bool(has_b) and not has_a and same
    print("结论:", "✓ 改名真实生效(接口返回值可信)" if ok else "✗ 返回成功但名字没变")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
