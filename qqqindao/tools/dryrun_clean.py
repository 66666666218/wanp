"""**只读**预览某个资源目录的 Layer 2 清理计划（去引流 + 加简介）。

不删、不拷 —— 强制 dry-run，只把「会动哪些文件」列出来供人工核对。

用法::

    python tools/dryrun_clean.py quark "兰香如故"            # 预览夸克某个资源目录
    python tools/dryrun_clean.py baidu "来自AI/某资源" --cookie <BDUSS>
    python tools/dryrun_clean.py xunlei "某资源目录"

⚠️ 真正的执行发生在每日投放里（`PUBLISH_CLEAN_DRYRUN=false` 时），本工具永远只读。
   要核对「真会删谁」，跑这一条即可，不会动盘上任何东西。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import _env_str, load_config              # noqa: E402
from qqdrive.services.clean_intro import (                         # noqa: E402
    clean_and_intro, make_clean_client,
)


def _baidu_cookie() -> str:
    """没显式传 --cookie 时，从 config/accounts.json 取第一个百度账号。

    ⚠️ 2026-10-16 补：原来不取，跑 `dryrun_clean.py baidu <目录>` 直接
    traceback（BaiduOwnClient 拒绝空 cookie）。人工核对 Layer 2 计划时
    应当和每日投放用**同一份凭据**，否则预览结果不可信。
    """
    import json

    p = Path(__file__).resolve().parents[1] / "config" / "accounts.json"
    try:
        acc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return ""
    rows = acc.get("baidu") or []
    return str(rows[0].get("cookie") or "") if rows else ""


def _resolve(pan: str, name: str, cookie: str) -> tuple[str, object]:
    """把目录名解析成该盘的目录标识（fid / path / id），并返回底层客户端。"""
    if pan == "quark":
        from qqdrive.services.quark import QuarkDrive
        q = QuarkDrive(cookie or _env_str("QUARK_COOKIE", ""))
        fid = q.find_existing(name)
        if not fid:
            hits = q.search(name, size=20)
            for h in hits:
                if h.get("file_type") == 0 and str(h.get("file_name") or "") == name:
                    fid = str(h.get("fid") or "")
                    break
        if not fid:
            raise SystemExit(f"夸克盘里找不到目录「{name}」")
        return fid, q
    if pan == "baidu":
        from qqdrive.services import baidu as bq
        b = bq.BaiduOwnClient(cookie or _baidu_cookie())
        root = b.list_dir("/")
        path = ""
        for it in root:
            if str(it.get("server_filename") or "") == name:
                path = str(it.get("path") or "")
                break
        if not path and name.startswith("/"):
            path = name
        if not path:
            raise SystemExit(f"百度盘里找不到目录「{name}」")
        return path, b
    if pan == "xunlei":
        import qqdrive.services.xunlei as xl
        hit = xl.find_existing(name)
        if not hit:
            raise SystemExit(f"迅雷盘里找不到目录「{name}」")
        return str(hit.get("id") or ""), None
    raise SystemExit(f"未知 pan: {pan}")


def main() -> None:
    ap = argparse.ArgumentParser(description="只读预览某个资源目录的清理计划")
    ap.add_argument("pan", choices=("quark", "baidu", "xunlei"))
    ap.add_argument("dir", help="资源目录名（或百度用绝对路径）")
    ap.add_argument("--cookie", default="", help="盘凭据（夸克 cookie / 百度 BDUSS）")
    args = ap.parse_args()

    # ⚠️ 必须先装载 `.env`：各盘的凭据与 PAN_INTRO_*_DIR 都在里面，
    # 不装载的话夸克会拿不到 QUARK_COOKIE（实测 2026-10-15：工具直接报
    # "未配置夸克 Cookie"，而同样的代码在每日任务里正常 —— 就是少这一步）。
    load_config()

    target, client = _resolve(args.pan, args.dir, args.cookie)
    clean_client = make_clean_client(args.pan, quark=client, baidu=client)

    # ⚠️ 强制只读：本工具绝不执行删除/复制。
    rep = clean_and_intro(target, client=clean_client, dry_run=True)

    print(f"=== Layer 2 清理预览（dry-run，不会改动盘）===")
    print(f"目录标识 : {target}")
    print(f"简介目录 : {_env_str('PAN_INTRO_' + args.pan.upper() + '_DIR', '(未配置)')}")
    print("-" * 60)
    if not rep.actions:
        print("（无动作）")
    for a in rep.actions:
        print(f"  {a}")
    print("-" * 60)
    print(f"将删除引流文件 : {len(rep.deleted)} 个")
    print(f"将复制简介文件 : {len(rep.copied)} 个")
    print("⚠️ 以上均为预览；要真正执行请改 PUBLISH_CLEAN_DRYRUN=false 后跑每日投放。")


if __name__ == "__main__":
    main()
