# -*- coding: utf-8 -*-
"""从 Windows 凭据管理器导出腾讯频道 CLI 的 Token 到本地文件。

【由使用者本人运行，不是由 AI 代跑】
本脚本只做一件事：把 tencent-channel-cli 登录后写入凭据管理器的 Token，
导出为 qqdrive 可读的本地文件。**不会打印 Token 明文**，也不会上传任何数据。

⚠️ 实现已经搬到 `src/qqdrive/services/cred_export.py`（运营台的「扫码登录新号」
   用的是同一份）—— 这里只是命令行外壳，避免两处各改各的。

用法（Windows，任意终端）：
    python tools/export_token.py

可选参数：
    --out PATH     导出路径，默认 ~/.qqdrive/token
    --list-only    只列出凭据条目的【名称】，不读取任何密钥内容

安全说明：
    * Token 等同账号权限，请勿提交进仓库、勿粘贴到聊天窗口。
    * 导出文件默认放在用户目录下，不在 git 仓库内。
    * 用完可以随时删除该文件；Token 失效后重新执行 CLI 登录再导出即可。
"""

from __future__ import annotations

import argparse
import os
import sys

from qqdrive.services import cred_export as CE


def main() -> int:
    ap = argparse.ArgumentParser(description="导出腾讯频道 CLI 的 Token 到本地文件")
    ap.add_argument("--out", default=os.path.expanduser("~/.qqdrive/token"))
    ap.add_argument("--list-only", action="store_true", help="只列出凭据名称，不读取内容")
    ap.add_argument("--all", action="store_true",
                    help="配合 --list-only：列出全部条目（默认只列匹配项）")
    args = ap.parse_args()

    try:
        creds = CE.enumerate_credentials()
    except CE.CredExportError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        return 1

    print(f"[信息] 凭据管理器中共有 {len(creds)} 条通用凭据")

    if args.list_only:
        # 默认只展示疑似相关的条目，避免把无关凭据刷屏
        shown = creds if args.all else [c for c in creds if CE.pick([c])]
        if not shown:
            print("[信息] 未匹配到腾讯频道 CLI 的条目；可用 --all 查看全部名称")
        for c in shown:
            print(f"  - 名称: {c.TargetName!r}   用户名: {c.UserName!r}")
        return 0

    try:
        info = CE.export_to(args.out)
    except CE.CredExportError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        print("       请先执行: tencent-channel-cli login --json", file=sys.stderr)
        return 2

    # 只回显元信息，绝不打印 Token 本身
    print(f"[成功] 已从凭据 {info['target']!r} 导出")
    print(f"       长度: {info['length']} 字符")
    print(f"       保存至: {info['path']}")
    print()
    print("接下来：")
    print("   python -m qqdrive probe --json      # 用纯协议通道自检")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
