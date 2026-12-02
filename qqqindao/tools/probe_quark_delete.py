"""验证夸克删除端点：**自建临时目录再删它**，不拿真资源当小白鼠。

用法::

    python tools/probe_quark_delete.py

## 为什么必须先跑这个

`QuarkDrive.delete_files()` 的 `action_type` 口径来自 redian 的
`QuarkTransfer.delete_files`，而 redian 自己的 docstring 写着：

> ⚠️ **端点是按公开协议写的，没在真数据上试过** —— 上线前请先用
> `scripts/quark_delete_probe.py`（**它建一个临时文件夹再删它**）验证，
> 别拿真资源当小白鼠。

要删的是 86 TB 盘上 600+ 个真目录，端点没验证过就上手 = 拿用户的数据赌。
本脚本只碰**自己刚建的两个空目录**，删完就没了。

## 它要回答三个问题

1. 端点**通不通**（会不会报未知错误码）；
2. `action_type=2` / `1` 到底哪个是**回收站**、哪个是**彻底删**；
3. 有没有办法**程序化确认**"它进了回收站"（否则我们无法在删除后自检）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import load_config          # noqa: E402
from qqdrive.services import quark as qk             # noqa: E402
from qqdrive.services.quark import QuarkDrive, QuarkError  # noqa: E402

cfg = load_config()
q = QuarkDrive(cfg.quark.cookie)
stamp = time.strftime("%Y%m%d-%H%M%S")

try:
    # ⚠️ 建在 `qqdrive` 容器里（我们自己那个），别污染根目录
    parent = q.find_existing("qqdrive") or "0"
    print(f"临时目录放在 pdir_fid={parent}")

    def mk(tag: str) -> tuple[str, str]:
        name = f"_delete_probe_{tag}_{stamp}"
        fid = q.ensure_dir(name, parent_fid=parent)
        print(f"  建 {name} -> fid={fid}")
        return name, fid

    def exists(fid: str, name: str) -> bool:
        """⚠️ 不能用 `list_dir(parent)` 判定存在与否 —— 它只取第一页（200 条），
        新建的目录根本不在那一页里，会得到**假阴性**（"删掉了"其实只是没列到）。
        实测踩过：创建完立刻查就是 False。改用 `search` 按名字找 fid。
        """
        hits = q.search(name, size=50)
        found = any(str(i.get("fid") or "") == fid for i in hits)
        if not found:
            # 搜索有索引延迟，多试几次再下结论
            for _ in range(3):
                time.sleep(1.5)
                hits = q.search(name, size=50)
                if any(str(i.get("fid") or "") == fid for i in hits):
                    return True
        return found

    # --- A: action_type=2 ---
    an, a = mk("A")
    print(f"  A 删前能搜到？{exists(a, an)}   ← True 才说明核验手段有效")
    try:
        q.delete_files([a], to_recycle=True)
        print("  ✅ action_type=2 调用成功（没报错）")
    except QuarkError as exc:
        print(f"  ❌ action_type=2 失败：{exc}")
    print(f"  A 删后还能搜到？{exists(a, an)}   ← False 才是真删掉了")

    # --- 能不能程序化确认"进了回收站" ---
    print("\n尝试列出回收站（只读 GET，探一下有没有这个端点）：")
    for path in ("/1/clouddrive/file/recycle/list",
                 "/1/clouddrive/file/recycle",
                 "/1/clouddrive/recycle/list"):
        try:
            d = q._get(qk.FILE_HOST, path, {"pr": "ucpro", "fr": "pc"})
            print(f"  {path} -> 有响应：{str(d)[:160]}")
        except QuarkError as exc:
            print(f"  {path} -> {str(exc)[:90]}")

    # --- B: action_type=1 ---
    print()
    bn, b = mk("B")
    print(f"  B 删前能搜到？{exists(b, bn)}   ← True 才说明核验手段有效")
    try:
        q.delete_files([b], to_recycle=False)
        print("  ✅ action_type=1 调用成功（没报错）")
    except QuarkError as exc:
        print(f"  ❌ action_type=1 失败：{exc}")
    print(f"  B 删后还能搜到？{exists(b, bn)}   ← False 才是真删掉了")
finally:
    q.close()

print("""
## 结论怎么写回代码

跑完把实测结果填进 `QuarkDrive.delete_files()` 的 docstring，并**去掉**
"不得对真资源调用"那句限制。在拿到结论之前，删除计划只能出清单、不能执行。
""")
