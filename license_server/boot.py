# -*- coding: utf-8 -*-
"""授权服务器常驻启动器(给计划任务用,2026-10-31)。

    为什么有这个文件:计划任务的 Action 设不了环境变量,而
    license_server/app.py 从 os.environ 读 LICENSE_ADMIN_KEY /
    LICENSE_DB —— 所以在这里集中注入后再拉 uvicorn。

    管理密钥放同级 .admin_key(首次运行自动生成),发卡工具用:
    python tools/license_admin.py --server http://127.0.0.1:9777 \
        --admin-key <.admin_key 内容> issue --n 1 --days 365 --note 自用
"""
import os
import secrets
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# 直接 `python license_server\boot.py` 跑时 sys.path[0] 是 license_server/,
# 项目根不在里面,`import license_server.app` 会炸 —— 手动补上。
sys.path.insert(0, str(ROOT))
KEY_FILE = HERE / ".admin_key"

if not KEY_FILE.exists():
    KEY_FILE.write_text(secrets.token_hex(16), encoding="utf-8")
os.environ.setdefault("LICENSE_ADMIN_KEY", KEY_FILE.read_text(encoding="utf-8").strip())
os.environ.setdefault("LICENSE_DB", str(HERE.parent / "data" / "licenses.db"))

import uvicorn  # noqa: E402

uvicorn.run("license_server.app:app", host="127.0.0.1", port=9777,
            log_level="warning")
