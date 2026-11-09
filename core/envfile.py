# -*- coding: utf-8 -*-
"""通用 .env 读写。

为什么独立成模块: publishers/mp_session.py 曾经用"无脑追加"的方式写
MP_ENC_KEY, 同一个 .env 里堆了 3 条同名 key —— python-dotenv 取最后一条,
一旦顺序变化已存的加密数据全部解不开。这里的 upsert 语义是 **键唯一**:
已存在的键原地替换, 只有没有的键才追加, 注释与空行原样保留。

供 server 的设置接口(在线配 LLM Key)使用; mp_session 的生成式写入
暂不迁移, 避免无谓回归 —— 下次动它时再收口到这里。
"""
from __future__ import annotations

from pathlib import Path


def load_env(path: Path) -> dict[str, str]:
    """极简解析, 与 config.settings._load_dotenv 行为一致(取最后一条)。"""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def upsert_env(path: Path, updates: dict[str, str], note: str = "") -> list[str]:
    """把 updates 合入 .env: 已有键原地替换, 缺失键追加到末尾。

    返回实际变更的键名列表(含新增)。文件不存在则创建。
    note: 追加区块的注释说明(可选)。
    """
    changed: list[str] = []
    lines = (path.read_text(encoding="utf-8", errors="ignore").splitlines()
             if path.exists() else [])
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_val = updates[key]
                if line.split("=", 1)[1].strip() != new_val:
                    changed.append(key)
                out.append(f"{key}={new_val}")
                seen.add(key)
                continue
        out.append(line)
    missing = {k: v for k, v in updates.items() if k not in seen}
    if missing:
        if note:
            out.append("")
            out.append(f"# {note}")
        for k, v in missing.items():
            out.append(f"{k}={v}")
            changed.append(k)
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    return changed
