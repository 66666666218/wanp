"""就地改 `.env` 里的若干键 —— **不动其它任何东西**。

为什么需要：运营台上「群引流」这种设置，用户点一下就改一句文案 / 一条链接。
让他自己去文本编辑器里找 `PUBLISH_GROUP_URL=` 再改，等于没有界面。

为什么不用 `dotenv` 库重写整个文件：**那会吃掉注释**。`.env` 里大段注释是
这套配置唯一的使用说明（每个键为什么这么填、踩过什么坑都写在上面），
被库里"键值对字典"的模型一转手就没了 —— 用户下次打开一看全是裸 KEY=VALUE，
再也想不起来为什么 `DAILY_PAN` 默认是 `quark-own`。

所以本模块只做一件事：**逐行扫，命中的那行换值，其它行原样吐回去**。

三条硬规矩：
  · **行尾原样保留**（`.env` 是 CRLF，混进 LF 会让整份文件在 diff 里翻一遍）；
  · **原子写**（`.env.tmp` → `os.replace`）：写一半断电就得到半个 `.env`，
    里面全是 cookie 和 token，重填一次能要人命；
  · **先备份一次** `.env.bak`（已存在就不覆盖 —— 别把"上次的好状态"冲掉）。
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

#: `KEY=VALUE` 行（允许前后空白与 `export ` 前缀）
_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def read_values(path: str | Path = ".env") -> dict[str, str]:
    """读出 `KEY → VALUE`（不做变量展开；同键取**第一次**出现的）。"""
    p = Path(path)
    out: dict[str, str] = {}
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE_RE.match(raw)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out.setdefault(key, value)
    return out


def _one_line(value: str) -> str:
    """值必须是单行 —— 带换行的值会把后面所有行顶掉，等于毁配置。"""
    return " ".join(str(value).replace("\r", " ").split("\n")).strip()


def update_values(path: str | Path, updates: dict[str, str | None],
                  *, backup: bool = True) -> dict[str, str]:
    """把 `updates` 里的键就地写进 `.env`，返回**实际改动**的键值。

    `value=None` 表示删掉这个键（只删第一处），用于"关掉某个功能"。

    文件不存在时按 `updates` 新建一个最小文件。
    """
    p = Path(path)
    try:
        raw = p.read_bytes()
    except OSError:
        raw = b""
    had_crlf = b"\r\n" in raw
    text = raw.decode("utf-8", errors="surrogateescape")

    lines = text.splitlines(keepends=True)
    changed: dict[str, str] = {}
    pending = {k: (None if v is None else _one_line(v)) for k, v in updates.items()}
    seen: set[str] = set()

    out: list[str] = []
    for line in lines:
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        m = _LINE_RE.match(body)
        key = m.group(1) if m else ""
        if key and key in pending and key not in seen:
            seen.add(key)
            new = pending[key]
            if new is None:
                changed[key] = ""            # 删掉：整行不输出
                continue
            out.append(f"{key}={new}{ending}")
            changed[key] = new
            continue
        out.append(line)

    # 没出现过的键：追加到末尾（宁可在文件尾部多一段，也不要插进别人的注释块里）
    missing = [k for k in pending if k not in seen]
    if missing:
        if out and not out[-1].endswith(("\n", "\r")):
            out.append("\r\n" if had_crlf else "\n")
        for k in missing:
            v = pending[k]
            if v is None:
                continue
            out.append(f"{k}={v}" + ("\r\n" if had_crlf else "\n"))
            changed[k] = v

    new_text = "".join(out)
    if new_text == text:
        return changed

    if backup and raw and p.exists():
        bak = p.with_suffix(p.suffix + ".bak")
        if not bak.exists():
            try:
                shutil.copyfile(p, bak)
            except OSError:
                pass

    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_bytes(new_text.encode("utf-8", errors="surrogateescape"))
    os.replace(tmp, p)
    return changed
