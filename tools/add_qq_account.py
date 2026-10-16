# -*- coding: utf-8 -*-
"""往 `config/qq_accounts.json` 注册一个发帖 QQ 号（多号轮换池）。

【由使用者本人运行，不是由 AI 代跑】
本工具只做一件事：把一个新号**登记进轮换池**。它不碰 token 本身 ——
token 由 `export_token.py` 从 Windows 凭据管理器导出，本工具只记路径。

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
    4) python -m qqdrive qq-accounts                              # 核对：应显示 N 个号

⚠️ 安全：**不要把 QQ 号、密码、token 贴进聊天窗口或提交进仓库**。
    token 文件默认放在用户目录下（已被 .gitignore 覆盖的 config 之外），
    本工具只写路径，不写内容。
"""

from __future__ import annotations

import argparse
import json
import subprocess  # noqa: S404 - 仅用于末尾调用只读的 qq-accounts 展示
import sys
from pathlib import Path

#: 账号池文件（与 `channels/qq_accounts.py` 的默认值一致）
ACCOUNTS_FILE = Path(__file__).resolve().parents[1] / "config" / "qq_accounts.json"

#: token 文件的默认落点（与 `export_token.py` 的 --out 默认值同目录）
TOKEN_HOME = Path.home() / ".qqdrive"


def add_account(path: str | Path, label: str,
                token_file: str | Path) -> dict[str, object]:
    """把 `{label, token_file}` 加进账号文件（幂等：同名 label 则更新）。

    Returns:
        摘要 dict：`{"added": bool, "updated": bool, "total": int, "accounts": [...]}`

    ⚠️ 同名 label **更新而不是跳过**：改 token 路径（换号/重导出）是常态，
       静默跳过会让人以为改好了、其实池子里还是旧路径。
    ⚠️ 文件坏了**大声失败**，不从零重建 —— 重建会静默丢掉里面已有的其他号，
       比崩掉糟糕得多（本仓母题：别让"没做到"和"做到了"长得一样）。
    """
    p = Path(path)
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise SystemExit(
                f"[失败] 账号文件不是合法 JSON，拒绝改写（以免丢号）：{p}\n"
                f"       {type(exc).__name__}: {exc}\n"
                f"       请先手工备份/修复该文件，或删掉它重新从 example 建。") from exc
        if not isinstance(raw, dict):
            raise SystemExit(f"[失败] 账号文件顶层不是对象，拒绝改写：{p}")
    else:
        raw = {}
    items = raw.get("accounts")
    if not isinstance(items, list):
        items = []

    entry = {"label": label,
             # 统一成正斜杠：Windows 下两种写法都认，但混着出现在
             # 人要读的配置文件里很难看（`str(Path)` 会渲染成反斜杠）。
             "token_file": str(token_file).replace("\\", "/"),
             "enabled": True}
    added = updated = False
    for i, it in enumerate(items):
        if isinstance(it, dict) and str(it.get("label") or "").strip() == label:
            if {k: it.get(k) for k in ("label", "token_file", "enabled")} != entry:
                items[i] = entry
                updated = True
            added = False
            break
    else:
        items.append(entry)
        added = True

    raw["accounts"] = items
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")
    return {"added": added, "updated": updated, "total": len(items),
            "accounts": items}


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
        # 裸名（不含路径分隔符）→ 补默认目录；给的是路径就原样用
        t = Path(args.token)
        token_file = t if (t.is_absolute() or "/" in args.token
                           or "\\" in args.token) else TOKEN_HOME / t.name
    else:
        print("[失败] 要给出 token 文件名或 --file 路径", file=sys.stderr)
        print("       例: python tools/add_qq_account.py 三号 token3", file=sys.stderr)
        return 1

    info = add_account(args.accounts, label, token_file)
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
            [sys.executable, "-m", "qqdrive", "qq-accounts"], cwd=str(ACCOUNTS_FILE.parents[1]),
            timeout=120)
    except Exception:  # noqa: BLE001 - 展示失败不该让登记看起来失败了
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
