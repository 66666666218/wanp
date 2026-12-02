# -*- coding: utf-8 -*-
"""每日从 VPS 拉授权服务器备份到本地(离盘容灾)。
密钥登录(lic_vps_key),无密码;只拉最新的 license-*.tar.gz;本地保留 14 份。
计划任务: zidongfatieyanghao-pull-lic-backup (每日 04:10,VPS 03:40 备份之后)。"""
import glob
import os
import sys
import time

import paramiko

sys.stdout.reconfigure(encoding="utf-8")
HOST, PORT, USER = "103.117.136.167", 22, "root"
KEY = os.path.expanduser(r"~\.ssh\lic_vps_key")
DST_DIR = r"D:\code\zidongfatieyanghao\backups\vps"
KEEP = 14

os.makedirs(DST_DIR, exist_ok=True)
cli = paramiko.SSHClient()
cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
cli.connect(HOST, port=PORT, username=USER,
            key_filename=KEY, timeout=20,
            allow_agent=False, look_for_keys=False)
_, out, _ = cli.exec_command(
    "ls -1t /opt/backups/license-*.tar.gz 2>/dev/null | head -1", timeout=30)
remote = out.read().decode().strip()
if not remote:
    print("FAIL: 服务器上没有任何 license-*.tar.gz 备份")
    cli.close()
    sys.exit(1)
name = os.path.basename(remote)
dst = os.path.join(DST_DIR, name)
if os.path.exists(dst) and os.path.getsize(dst) > 0:
    print(f"SKIP: {name} 本地已有")
else:
    sftp = cli.open_sftp()
    sftp.get(remote, dst)
    sftp.close()
    print(f"PULLED: {name} ({os.path.getsize(dst)} 字节)")
cli.close()
# 本地保留最近 KEEP 份
olds = sorted(glob.glob(os.path.join(DST_DIR, "license-*.tar.gz")),
              key=os.path.getmtime)
for f in olds[:-KEEP]:
    os.remove(f)
    print(f"PRUNED: {os.path.basename(f)}")
print("DONE", time.strftime("%Y-%m-%d %H:%M:%S"))
