# -*- coding: utf-8 -*-
"""往 `config/qq_accounts.json` 注册一个发帖 QQ 号（多号轮换池）。

【由使用者本人运行，不是由 AI 代跑】
本工具只做一件事：把一个新号**登记进轮换池**。它不碰 token 本身 ——
token 由 `export_token.py` 从 Windows 凭据管理器导出，本工具只记路径。

⚠️ 实现已经搬到 `src/qqdrive/services/account_registry.py`（运营台的
   「扫码登录新号」用的是同一份）—— 这里只是命令行外壳。

用法::

    # 快捷写法：token3 → ~/.qqdrive/token3（Windows 上是 C:/Users/<你>/.qqdrive/token3）
    python tools/add_qq_account.py 三号 token3

    # 显式指定 token 文件
    python tools/add_qq_account.py 三号 --file D:/keys/token-3

每个新号的完整流程（**必须逐个来**，凭据管理器只有一个 `qq-cli:token` 条目，
登录新号会覆盖旧的，所以登录一个、导出一个、再登录下一个）::

    1) tencent-channel-cli login --json                          # 用新号扫码
    2) python tools/export_token.py --out ~/.qqdrive/token3      # 导出该号的 token
    3) python tools/add_qq_account.py 三号 token3                # 登记进轮换池（本工具）
    4) python tools/join_pool.py ~/.qqdrive/token3               # 补入群（token 有效 ≠ 能发帖）
    5) python -m qqdrive qq-accounts --joins                      # 核对

    → 运营台里点「+ 扫码登录新号」可以一键走完 1~3（推荐）。

⚠️ 安全：**不要把 QQ 号、密码、token 贴进聊天窗口或提交进仓库**。
    token 文件默认放在用户目录下（已被 .gitignore 覆盖的 config 之外），
    本工具只写路径，不写内容。
"""

from __future__ import annotations

import argparse
import subprocess  # noqa: S404 - 仅用于末尾调用只读的 qq-accounts 展示
import sys
from pathlib import Path

from qqdrive.services import account_registry as R

#: 账号池文件（与 `channels/qq_accounts.py` 的默认值一致）
ACCOUNTS_FILE = Path(__file__).resolve().parents[1] / "config" / "qq_accounts.json"

#: token 文件的默认落点（与 `export_token.py` 的 --out 默认值同目录）
TOKEN_HOME = R.TOKEN_HOME

#: 兼容老名字（外部脚本曾经 import 过它）
add_account = R.register_account


def main() -> int:
    ap = argparse.ArgumentParser(
        description="注册一个发帖 QQ 号进多号轮换池（只写配置，不碰 token）")
    ap.add_argument("label", help="别名，如「三号」（同名再跑 = 更新路径）")
    ap.add_argument("token", nargs="?", default="",
                    help="token 文件名（裸名 → ~/.qqdrive/<名>）或完整路径")
    ap.add_argument("--file", dest="file", default="",
                    help="token 文件完整路径（与上面的 token 二选一）")
    ap.add_argument("--accounts", default=str(ACCOUNTS_FILE),
                    help=f"账号池文件（默认 {ACCOUNTS_FILE}）")
    args = ap.parse_args()

    label = args.label.strip()
    if not label:
        print("[失败] 别名不能为空", file=sys.stderr)
        return 1

    if args.file:
        token_file = Path(args.file)
    elif args.token:
        token_file = R.normalize_token_file(args.token)
    else:
        print("[失败] 要给出 token 文件名或 --file 路径", file=sys.stderr)
        print("       例: python tools/add_qq_account.py 三号 token3", file=sys.stderr)
        return 1

    try:
        info = R.register_account(args.accounts, label, token_file)
    except R.AccountsFileError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        return 1

    shown = str(token_file).replace("\\", "/")     # 显示与落盘一致
    verb = "已更新" if info["updated"] else ("已新增" if info["added"] else "无变化")
    print(f"[{verb}] {label} → {shown}", flush=True)
    print(f"   账号池现有 {info['total']} 个号（不足 2 个或 token 取不到时，"
          f"系统自动保持单号行为 —— 不是故障）", flush=True)
    if not Path(token_file).exists():
        print(f"   ⚠️ token 文件还不存在：{shown}", flush=True)
        print(f"      先跑: tencent-channel-cli login --json（用该号扫码）", flush=True)
        print(f"      再跑: python tools/export_token.py --out {shown}", flush=True)
        print("      导出后**下一轮投放自动启用轮换**，不用再改任何东西", flush=True)
    print(flush=True)
    print("接下来核对：python -m qqdrive qq-accounts", flush=True)

    # 顺手展示当前池状态（只读，失败不影响登记结果）
    try:
        subprocess.run(  # noqa: S603 - 固定参数，无用户输入注入
            [sys.executable, "-m", "qqdrive", "qq-accounts"],
            cwd=str(ACCOUNTS_FILE.parents[1]), timeout=120)
    except Exception:  # noqa: BLE001 - 展示失败不该让登记看起来失败了
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
