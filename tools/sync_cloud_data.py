"""把本机 redian / memory 库打成只读快照并同步到云端打分服务。

用法（在本机执行）：
    python tools/sync_cloud_data.py --upload \
        --host root@103.117.136.167 --key C:/Users/me/.ssh/gzhzdfw_ed25519

    # 只生成快照不传：
    python tools/sync_cloud_data.py --out build/cloud-data

设计：
- 用 SQLite backup API 生成一致快照，不直接拷 WAL 文件；
- 上传前校验关键表行数，避免把空库/坏库覆盖到线上；
- 上传后重启 license-server（也会清掉进程内索引缓存）。
"""
from __future__ import annotations

import argparse
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REDIAN = Path(r"D:\code\redian\data\platform.db")
DEFAULT_MEMORY = ROOT / "data" / "memory.db"
TABLES = ("wechat_articles", "wechat_pan_links", "xianyu_items",
          "xunlei_group_shares", "hot_source_items")


def snapshot(src: Path, dst: Path) -> int:
    if not src.exists():
        raise SystemExit(f"源库不存在: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    return dst.stat().st_size


def validate(redian: Path, memory: Path, min_articles: int) -> dict:
    counts = {}
    with sqlite3.connect(f"file:{redian}?mode=ro", uri=True) as c:
        for t in TABLES:
            try:
                counts[t] = int(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            except sqlite3.Error as exc:
                raise SystemExit(f"redian 快照缺少表 {t}: {exc}") from exc
    with sqlite3.connect(f"file:{memory}?mode=ro", uri=True) as c:
        try:
            counts["feature_stats"] = int(
                c.execute("SELECT COUNT(*) FROM feature_stats").fetchone()[0])
        except sqlite3.Error as exc:
            raise SystemExit(f"memory 快照缺少 feature_stats: {exc}") from exc
    if counts["wechat_articles"] < min_articles:
        raise SystemExit(
            f"wechat_articles 只有 {counts['wechat_articles']} 行，"
            f"低于安全阈值 {min_articles}；拒绝覆盖线上快照")
    return counts


def upload(redian: Path, memory: Path, host: str, key: str,
           remote_dir: str) -> None:
    if not key:
        raise SystemExit("--upload 需要 --key（SSH 私钥路径）")
    if not host:
        raise SystemExit("--upload 需要 --host（如 root@1.2.3.4）")
    for local in (redian, memory):
        cmd = ["scp", "-i", key, "-o", "StrictHostKeyChecking=no",
               str(local), f"{host}:{remote_dir}/{local.name}.new"]
        print("+", " ".join(cmd))
        subprocess.run(cmd, check=True)
    # 先传 .new 再原子替换，避免上传一半时线上查询读到残缺 SQLite。
    commit = (f"mv {remote_dir}/redian.db.new {remote_dir}/redian.db && "
              f"mv {remote_dir}/memory.db.new {remote_dir}/memory.db && "
              f"chmod 600 {remote_dir}/redian.db {remote_dir}/memory.db && "
              "systemctl restart license-server && sleep 2 && "
              "systemctl is-active license-server")
    cmd = ["ssh", "-i", key, "-o", "StrictHostKeyChecking=no", host, commit]
    print("+", " ".join(cmd))
    subprocess.run(cmd, check=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--redian", default=str(DEFAULT_REDIAN))
    ap.add_argument("--memory", default=str(DEFAULT_MEMORY))
    ap.add_argument("--out", default=str(ROOT / "build" / "cloud-data"))
    ap.add_argument("--min-articles", type=int, default=500)
    ap.add_argument("--upload", action="store_true")
    ap.add_argument("--host", default="")
    ap.add_argument("--key", default="")
    ap.add_argument("--remote-dir", default="/opt/license_server/data")
    a = ap.parse_args()

    out = Path(a.out)
    redian = out / "redian.db"
    memory = out / "memory.db"
    print(f"[1/3] redian 快照 {a.redian} -> {redian}")
    print("      ", snapshot(Path(a.redian), redian), "bytes")
    print(f"[2/3] memory 快照 {a.memory} -> {memory}")
    print("      ", snapshot(Path(a.memory), memory), "bytes")
    counts = validate(redian, memory, a.min_articles)
    print("[3/3] 校验通过:", ", ".join(f"{k}={v}" for k, v in counts.items()))
    if a.upload:
        upload(redian, memory, a.host, a.key, a.remote_dir)
        print("已上传并重启 license-server")
    else:
        print("未上传（加 --upload 才会同步到云端）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
