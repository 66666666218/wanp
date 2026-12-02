"""本地数据备份(2026-11-02)。

`data/matrix.db` 是整个矩阵的命根子 —— 账号、素材、发布记录、判重账本
全在里面,此前**零备份**(授权服务器端有 backup.sh,但那是另一台机器
另一份数据)。SQLite 文件损坏/误删/盘坏 = 全部重来。

设计:
- **sqlite backup API**(`Connection.backup`)做一致性快照 —— 不停服、
  不锁业务,连 WAL 模式下也是安全的;直接 copy 文件在写入进行中会拿到
  撕裂页,不能那么干。
- 授权缓存 `data/license.json` 顺带备份(丢了要重新激活,麻烦)。
- 保留最近 KEEP 份,db 与 license 成对按同批次删。
- 纯本地、无网络请求;失败只落日志,不许把调度器带崩(scheduler 已兜)。
"""
from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from vendor._compat import get_logger

logger = get_logger(__name__)

#: 保留份数(与授权服务器 backup.sh 的 14 天对齐)
KEEP = 14
BACKUP_DIR = Path("backups/local")


def run_backup(st=None) -> dict:
    """备份一次。返回 {file, size, kept} 供调度器打日志。"""
    from app.db.database import get_engine

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = BACKUP_DIR / f"matrix-{stamp}.db"

    src = Path(get_engine().url.database or "data/matrix.db")
    if not src.exists():
        raise FileNotFoundError(f"主数据库不存在:{src}")

    # ★ backup API:源连接只读打开也没关系,它把一致视图拷到目标
    a = sqlite3.connect(str(src))
    b = sqlite3.connect(str(out))
    try:
        a.backup(b)
    finally:
        b.close()
        a.close()

    extra: list[str] = []
    lic = Path("data/license.json")
    if lic.exists():
        shutil.copy2(lic, BACKUP_DIR / f"license-{stamp}.json")
        extra.append("license.json")

    # 只按 matrix-*.db 计数保留(license 跟着同批次走)
    dbs = sorted(BACKUP_DIR.glob("matrix-*.db"), key=lambda p: p.stat().st_mtime)
    for old in dbs[:-KEEP]:
        old.unlink(missing_ok=True)
        lic_old = BACKUP_DIR / old.name.replace("matrix-", "license-").replace(
            ".db", ".json")
        lic_old.unlink(missing_ok=True)

    size = out.stat().st_size
    logger.info("本地备份完成:%s (%.1f MB)%s", out, size / 2**20,
                f" +{','.join(extra)}" if extra else "")
    return {"file": str(out), "size": size, "kept": min(len(dbs), KEEP)}
