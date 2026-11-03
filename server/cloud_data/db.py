"""云端只读数据层 —— 不依赖项目其它模块，可直接部署到 license_server。

两个库都是**只读快照**：
- redian 快照：候选文章、盘链、闲鱼/迅雷/B站需求池；
- memory 快照：从高阅读稿学出来的特征统计（feature_stats）。

路径用环境变量覆盖，缺省指向 `/opt/license_server/data/`；本地开发/测试
直接传 `db_path` 或设置环境变量即可，不需要改代码。
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

DEFAULT_REDIAN = "/opt/license_server/data/redian.db"
DEFAULT_MEMORY = "/opt/license_server/data/memory.db"


def redian_path() -> Path:
    return Path(os.environ.get("REDIAN_DB", DEFAULT_REDIAN)).expanduser()


def memory_path() -> Path:
    return Path(os.environ.get("GZH_MEMORY_DB", DEFAULT_MEMORY)).expanduser()


def _connect(path: Path) -> sqlite3.Connection:
    """只读打开。`mode=ro` 保证服务端永远不会改到快照。"""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def redian_conn(path: str | Path | None = None) -> sqlite3.Connection:
    return _connect(Path(path) if path else redian_path())


def memory_conn(path: str | Path | None = None) -> sqlite3.Connection:
    return _connect(Path(path) if path else memory_path())


def file_info(path: Path) -> dict:
    try:
        st = path.stat()
    except OSError:
        return {"path": str(path), "exists": False, "size": 0,
                "mtime": 0, "age_hours": None}
    return {
        "path": str(path),
        "exists": True,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "age_hours": round((time.time() - st.st_mtime) / 3600, 2),
    }


def health() -> dict:
    """给 /data/health 用：文件新鲜度 + 关键表行数。"""
    rp, mp = redian_path(), memory_path()
    out = {"redian": file_info(rp), "memory": file_info(mp)}
    for key, path, sql in (
        ("redian", rp, "SELECT COUNT(*) FROM wechat_articles"),
        ("memory", mp, "SELECT COUNT(*) FROM feature_stats"),
    ):
        try:
            with _connect(path) as c:
                out[key]["rows"] = int(c.execute(sql).fetchone()[0])
        except Exception as exc:  # noqa: BLE001
            out[key]["rows"] = None
            out[key]["error"] = f"{type(exc).__name__}: {exc}"
    return out


def data_age_hours() -> float | None:
    try:
        return (time.time() - redian_path().stat().st_mtime) / 3600
    except OSError:
        return None

