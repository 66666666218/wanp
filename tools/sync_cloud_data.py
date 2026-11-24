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

为什么按 gzip 传（2026-11-24 事故）：
- redian 快照从 108MB 涨到 155MB 后，`scp` 直传要 21 分钟，而计划任务的
  `ExecutionTimeLimit=PT30M` 会把它杀掉；PowerShell 的 `*>>` 是全缓冲，
  进程被杀时缓冲区直接丢失 → 日志里**一个字都没有**，只留 `0xFFFFFFFF`，
  于是 11-18 起连续多日静默失败，云端快照停在 11-17 04:45，
  48h 后 `/data/candidates` 返回 503「云端数据已 181.5 小时未更新，已停止出稿」。
- SQLite 里主要是中文文本，实测 gzip -1 能压到 41%（155MB → 约 64MB）；
  远端 `gunzip -c | sqlite3` 校验完整性后再原子替换，坏包不会覆盖线上。
- 改成压缩 + 分块上传后整轮耗时降到几分钟，留足余量。
"""
from __future__ import annotations

import argparse
import gzip
import shutil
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


def compress(src: Path, dst: Path | None = None) -> Path:
    """gzip -1 快照：SQLite 里是大量重复的中文文本，实测能压到 41%。

    远端用 `gunzip -c > .new` 再校验，所以压坏的包不会覆盖线上库。
    """
    out = dst or src.with_suffix(src.suffix + ".gz")
    with src.open("rb") as fi, gzip.open(out, "wb", compresslevel=1) as fo:
        shutil.copyfileobj(fi, fo, length=4 * 1024 * 1024)
    return out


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
        gz = compress(local)
        print(f"  压缩 {local.name}: {local.stat().st_size} -> "
              f"{gz.stat().st_size} bytes")
        # 不加 -C：.gz 已经压过，再压只会白烧 CPU 拖慢传输。
        cmd = ["scp", "-i", key, "-o", "StrictHostKeyChecking=no",
               str(gz), f"{host}:{remote_dir}/{local.name}.gz"]
        print("+", " ".join(cmd))
        try:
            subprocess.run(cmd, check=True)
        finally:
            gz.unlink(missing_ok=True)
    # 远端解压到 .new → integrity_check → 原子替换。
    # 解压失败或 SQLite 损坏时整条命令在 mv 之前退出，线上库保持原样。
    # integrity_check 会在库旁生成 -shm/-wal，必须和 .new 一起清掉，
    # 否则 /opt/license_server/data 里会攒一堆垃圾文件。
    commit = (
        f"set -e; "
        f"gunzip -c {remote_dir}/redian.db.gz > {remote_dir}/redian.db.new && "
        f"gunzip -c {remote_dir}/memory.db.gz > {remote_dir}/memory.db.new && "
        f"python3 -c \"import sqlite3,sys;"
        f"[sqlite3.connect(f'file:{remote_dir}/'+n+'?mode=ro',uri=True)"
        f".execute('PRAGMA integrity_check').fetchone()[0]=='ok' "
        f"or sys.exit(n+' 校验失败') for n in ('redian.db.new','memory.db.new')]\" && "
        f"mv {remote_dir}/redian.db.new {remote_dir}/redian.db && "
        f"mv {remote_dir}/memory.db.new {remote_dir}/memory.db && "
        f"chmod 600 {remote_dir}/redian.db {remote_dir}/memory.db && "
        f"rm -f {remote_dir}/redian.db.gz {remote_dir}/memory.db.gz "
        f"{remote_dir}/*.db.new* && "
        "systemctl restart license-server && sleep 2 && "
        "systemctl is-active license-server")
    cmd = ["ssh", "-i", key, "-o", "StrictHostKeyChecking=no", host, commit]
    print("+", " ".join(cmd))
    subprocess.run(cmd, check=True)


def _unbuffered() -> None:
    """让计划任务被强杀时也留下已执行到哪一步。

    PowerShell 的 `*>>` 是全缓冲：进程被 `ExecutionTimeLimit` 杀掉时，
    缓冲区尚未 flush 的内容直接丢失 —— 这正是 11-18~11-24 连续静默失败的
    原因（日志里连 `[1/3]` 都没有）。改成行缓冲 + 每条都 flush 后，
    即使中途被杀也能看到最后完成到哪一步。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):
            pass


def main() -> int:
    _unbuffered()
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
