"""发帖 QQ 号池的**登记**（只写 `config/qq_accounts.json`，不碰 token 内容）。

与 `cred_export` 一样放 src：exe 里没有 `tools/`，但「扫码登录新号」的最后一
步就是登记。`tools/add_qq_account.py` 退化成薄壳子调用这里。

纪律（照抄原工具，别改弱）：
    * **同名 label 更新而不是跳过** —— 换号/重导出是常态，静默跳过会让人以为改好了；
    * **文件坏了大声失败，不从零重建** —— 重建会静默丢掉里面已有的其他号，
      比崩掉糟糕得多；
    * `token_file` 统一正斜杠（Windows 两种都认，但配置文件是给人看的）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

#: 默认 token 文件目录（与 `export_token.py` 的 --out 默认值同目录）
TOKEN_HOME = Path.home() / ".qqdrive"


class AccountsFileError(RuntimeError):
    """号池文件坏了 / 顶层结构不对 —— 拒绝改写。"""


def default_accounts_file() -> Path:
    """`config/qq_accounts.json`（相对**当前工作目录**）。

    ⚠️ 运营台启动时会 `os.chdir` 到数据根（exe 同级），所以这里用相对路径是对的；
    写成 `__file__` 的相对路径会在打包后指进 `%TEMP%` 解包目录。
    """
    return Path("config") / "qq_accounts.json"


def normalize_token_file(token: str) -> Path:
    """裸名 → `~/.qqdrive/<名>`；给了路径就原样用。"""
    t = Path(token)
    if t.is_absolute() or "/" in token or "\\" in token:
        return t
    return TOKEN_HOME / t.name


def free_token_name(accounts_file: str | Path | None = None,
                    home: Path | None = None) -> str:
    """挑一个没被占用的 token 文件名（`token2`、`token3`…）。

    同时避开「文件已存在」和「号池里已引用」两种情况 —— 只看文件会撞上
    号池里配了但没导出的号（那种号是"幽灵号"，直接覆盖会让它突然活过来）。
    """
    home = home or TOKEN_HOME
    used: set[str] = set()
    p = Path(accounts_file or default_accounts_file())
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            for it in raw.get("accounts") or []:
                if isinstance(it, dict) and it.get("token_file"):
                    used.add(Path(str(it["token_file"])).name)
        except Exception:  # noqa: BLE001 - 坏了也别挡着取名字
            pass
    for n in range(2, 100):
        name = f"token{n}"
        if name not in used and not (home / name).exists():
            return name
    return "token99"


def register_account(path: str | Path, label: str,
                     token_file: str | Path) -> dict:
    """把 `{label, token_file, enabled}` 加进号池（同名则更新）。

    Returns:
        `{"added": bool, "updated": bool, "total": int, "accounts": [...]}`

    Raises:
        AccountsFileError: 文件不是合法 JSON / 顶层不是对象（**绝不重建**）。
    """
    p = Path(path)
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise AccountsFileError(
                f"账号文件不是合法 JSON，拒绝改写（以免丢号）：{p}；"
                f"{type(exc).__name__}: {exc}") from exc
        if not isinstance(raw, dict):
            raise AccountsFileError(f"账号文件顶层不是对象，拒绝改写：{p}")
    else:
        raw = {}

    items = raw.get("accounts")
    if not isinstance(items, list):
        items = []

    entry = {"label": label,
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


def account_labels(path: str | Path | None = None) -> list[str]:
    """号池里现有的别名（给 UI 提示"别重名"用）。"""
    p = Path(path or default_accounts_file())
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for it in raw.get("accounts") or []:
        if isinstance(it, dict) and it.get("label"):
            out.append(str(it["label"]))
    return out


#: 中文数字（够用到十个号；再多就直接用阿拉伯数字）
_CN_NUM = "一二三四五六七八九十"


def suggested_label(path: str | Path | None = None) -> str:
    """自动建议一个没被占用的别名：已有 3 个号 → 建议「四号」。

    ⚠️ 不能"从一号开始找第一个没占用的" —— 号池里是「主号/二号/三号」时，
    那样会建议「一号」，看着像要覆盖别人的号（实际只是取名，但很误导人）。
    """
    used = set(account_labels(path))
    start = len(used) + 1
    for n in range(start, start + 10):
        name = (_CN_NUM[n - 1] if n <= len(_CN_NUM) else str(n)) + "号"
        if name not in used:
            return name
    return f"号{start}"


def token_file_exists(token_file: str | Path) -> bool:
    try:
        return Path(os.path.expanduser(str(token_file))).exists()
    except OSError:
        return False
