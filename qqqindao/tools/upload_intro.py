"""把本地文件上传到某个盘的「简介目录」（PAN_INTRO_<PAN>_DIR）。

用法::

    python tools/upload_intro.py quark  D:/tmp/图.jpg
    python tools/upload_intro.py baidu  D:/tmp/图.jpg --name 宣传图.jpg
    python tools/upload_intro.py xunlei D:/tmp/图.jpg

⚠️ 这是**写盘**操作（只新增、不删除）。传同名文件时：
    · 夸克/迅雷：同名已存在会跳过（迅雷幂等、夸克靠 NEW 撞名 → 会自动加 (1)）
    · 百度：同名会覆盖（create 走的是同一路径）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import _env_str, load_config              # noqa: E402


def _intro_dir_var(pan: str) -> str:
    return f"PAN_INTRO_{pan.upper()}_DIR"


def _upload_quark(local: Path, name: str) -> dict:
    from qqdrive.services.quark import QuarkDrive
    q = QuarkDrive(_env_str("QUARK_COOKIE", ""))
    fid = q.find_existing(_env_str("PAN_INTRO_QUARK_DIR", ""))
    if not fid:
        raise SystemExit("夸克盘里找不到简介目录（看 PAN_INTRO_QUARK_DIR）")
    return q.upload_file(local, parent_fid=fid, file_name=name)


def _upload_baidu(local: Path, name: str) -> dict:
    import json

    from qqdrive.services import baidu as bq
    acc = json.loads((Path(__file__).resolve().parents[1] / "config" /
                      "accounts.json").read_text(encoding="utf-8"))
    rows = acc.get("baidu") or []
    if not rows:
        raise SystemExit("config/accounts.json 里没有百度账号")
    b = bq.BaiduOwnClient(str(rows[0].get("cookie") or ""))
    d = _env_str("PAN_INTRO_BAIDU_DIR", "").strip() or "监控简介"
    return b.upload_file(local, dir_path=d if d.startswith("/") else f"/{d}",
                         file_name=name)


def _upload_xunlei(local: Path, name: str) -> dict:
    import qqdrive.services.xunlei as xl
    d = _env_str("PAN_INTRO_XUNLEI_DIR", "").strip()
    hit = xl.find_existing(d)
    if not hit:
        raise SystemExit(f"迅雷盘里找不到简介目录「{d}」")
    return xl.upload_file(str(local), parent_id=str(hit.get("id") or ""),
                          file_name=name)


def main() -> None:
    ap = argparse.ArgumentParser(description="上传文件到某盘的简介目录")
    ap.add_argument("pan", choices=("quark", "baidu", "xunlei"))
    ap.add_argument("file", help="本地文件路径")
    ap.add_argument("--name", default="", help="上传后的文件名（默认用原名）")
    args = ap.parse_args()

    load_config()
    local = Path(args.file)
    if not local.is_file():
        raise SystemExit(f"文件不存在: {local}")
    name = args.name or local.name

    print(f"盘={args.pan} 简介目录={_env_str(_intro_dir_var(args.pan), '(未配置)')}")
    fn = {"quark": _upload_quark, "baidu": _upload_baidu, "xunlei": _upload_xunlei}[args.pan]
    res = fn(local, name)
    print(f"✅ 已上传: {res}")


if __name__ == "__main__":
    main()
