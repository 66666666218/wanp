"""替换迅雷简介目录里的某个文件（**先删后传**）。

    python tools/xunlei_replace_intro.py list
    python tools/xunlei_replace_intro.py put <本地文件> [盘内名]

⚠️ **为什么必须"先删后传"**：迅雷的 `upload_file` 是**幂等**的 ——
目录里已有同名文件就直接 `return {"skipped": True}`，**什么也不做**。
于是"换图"会静默失败：调用方以为传上去了，盘里其实还是旧图。
（这是本仓的母题又一次现形：静默降级。）

    · 本工具默认盘内名 = 本地名；要换名字显式传第三个参数。
    · 删不掉就**不传**（宁可留旧图，也不要"以为换了其实没换"）。

⚠️ 删除走 `DELETE /drive/v1/files/{id}`，已验证可用（`xunlei.delete_by_name`）。
   不要再用 `/drive/v1/files/trash` —— 那不是删除接口（POST 501 / DELETE file_not_found）。

⚠️ 盘内目录名取 `.env` 的 `PAN_INTRO_XUNLEI_DIR`（口径是**目录名，不是路径**）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import _env_str, load_config   # noqa: E402
from qqdrive.services import xunlei as xl              # noqa: E402


def intro_dir_id() -> str:
    name = _env_str("PAN_INTRO_XUNLEI_DIR", "").strip()
    hit = xl.find_existing(name)
    if not hit:
        raise SystemExit(f"迅雷盘里找不到简介目录「{name}」（看 PAN_INTRO_XUNLEI_DIR）")
    return str(hit.get("id") or "")


def do_list() -> None:
    name = _env_str("PAN_INTRO_XUNLEI_DIR", "").strip()
    xt = xl._load()                                                    # noqa: SLF001
    h = xt._drive_headers(xt._fresh_cred(xl._cred()))                  # noqa: SLF001
    fid = intro_dir_id()
    print(f"简介目录「{name}」id={fid} 内容：")
    for it in xl._list_with(h, fid):                                   # noqa: SLF001
        print(f"  {it.get('name')}  ({it.get('size')} 字节, id={it.get('id')})")


def do_put(local: str, target_name: str) -> int:
    p = Path(local)
    if not p.is_file():
        raise SystemExit(f"文件不存在: {p}")
    fid = intro_dir_id()
    print(f"目标目录 id={fid}")
    print(f"本地 {p.name} ({p.stat().st_size} 字节) -> 盘内名 {target_name}")

    old = xl.delete_by_name(target_name, parent_id=fid)
    print(f"① 先删同名旧文件 -> {old}")

    res = xl.upload_file(str(p), parent_id=fid, file_name=target_name)
    print(f"② 上传 -> {res}")
    if res.get("skipped"):
        print("❌ 仍是 skipped（同名没删干净），图没换成功", file=sys.stderr)
        return 1

    print("\n③ 复核目录：")
    do_list()
    return 0


def main() -> int:
    load_config()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        do_list()
        return 0
    if cmd == "put":
        if len(sys.argv) < 3:
            print("用法: python tools/xunlei_replace_intro.py put <图片路径> [盘内名]",
                  file=sys.stderr)
            return 2
        target = sys.argv[3] if len(sys.argv) > 3 else Path(sys.argv[2]).name
        return do_put(sys.argv[2], target)
    print(f"未知命令: {cmd}（可用：list / put）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
