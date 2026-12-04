# -*- coding: utf-8 -*-
"""夸克「文件重命名」接口探针 —— 建临时目录 → 改名 → 读回 → 删进回收站。

为什么先探:
  重命名是**写操作**,端点是按公开协议写的、没在我们号上验证过。
  直接拿去改真实资源目录,一旦参数不对(比如少 to_pdir_fid 就整体移动、
  或者 fid 语义不对)会把别人的资料根目录搞乱。所以先拿一个自己建的
  空目录当小白鼠,验证"改完名字真的变了、内容没动"。

用法: python -X utf8 tools/_quark_rename_probe.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.pan_accounts import primary_cookie  # noqa: E402
from vendor.quark_transfer import QUARK_FILE_API, QuarkTransfer  # noqa: E402

OLD = "改名探针_原始名【公众号：测试号】"
NEW = "改名探针_清洗后"


def main() -> int:
    ck = primary_cookie("quark")
    if not ck:
        print("✗ 没有可用夸克 cookie")
        return 1
    q = QuarkTransfer(ck)

    # 1) 建临时目录
    fid = q._mk_dir("0", OLD)
    print(f"[1] 建目录 fid={fid} name={OLD}")
    time.sleep(1)

    # 2) 改名
    r = q._request("POST", "/1/clouddrive/file/rename", api=QUARK_FILE_API,
                   json={"fid": fid, "file_name": NEW})
    print(f"[2] rename 返回 code={r.get('code')} status={r.get('status')}")
    time.sleep(1.5)

    # 3) 读回:名字变了没
    names = {str(x.get("file_name")): str(x.get("fid"))
             for x in q._list_dir("0")}
    hit = names.get(NEW)
    print(f"[3] 根目录读回:新名 {'命中 fid=' + hit if hit else '✗ 未命中'}")
    print(f"    旧名是否还在: {'是(改名失败)' if OLD in names else '否(已消失)'}")

    # 4) 清理:删进回收站
    if hit:
        d = q.delete_files([hit])
        print(f"[4] 清理临时目录:{d.get('message')} count={d.get('count')}")

    ok = hit == fid and OLD not in names
    print("结论:", "✓ rename 接口可用" if ok else "✗ rename 未生效,别接进流程")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
