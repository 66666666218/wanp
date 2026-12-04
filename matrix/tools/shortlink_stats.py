# -*- coding: utf-8 -*-
"""短链点击归因(2026-11-06 无链化配套的最后一环)。

背景:帖子正文已全部去链,转化入口是简介/签名里的自有短链
(www.tian1she.xyz/s/<code> → 302 网盘链)。发出去的帖有没有
带来点击、哪个资源最热,答案在 VPS nginx 访问日志里。

本工具 ssh 拉取 www.tian1she.xyz.log,解析 /s/<code> 命中,
关联 data/nav_site/shortlinks.json 的码表输出归因报告:

    python tools/shortlink_stats.py            # 点击总览(按资源聚合)
    python tools/shortlink_stats.py --recent   # 最近 20 条原始命中
    python tools/shortlink_stats.py --days 7   # 只看近 N 天

判读要点:
- Referer 为空 = 直接点短链(简介/签名入口,最常见——知乎简介
  的跳转不经过中间页);有 Referer = 从某个网页点过来,能定位到
  具体帖子的引流来源
- UA 带 spider/bot 的行剔除,只算真人点击
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CODEMAP = ROOT / "data" / "nav_site" / "shortlinks.json"

#: 部署目标(与 gen_nav_site.py 同一套)
VPS_HOST = "root@103.117.136.167"
SSH_KEY = Path.home() / ".ssh" / "lic_vps_key"
LOG = "/www/wwwlogs/www.tian1she.xyz.log"

#: nginx combined 格式:ip - - [time] "GET /s/code HTTP/1.1" 302 n "ref" "ua"
_LINE_RE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] "(?P<req>[^"]*)" '
    r'(?P<status>\d+) \d+ "(?P<ref>[^"]*)" "(?P<ua>[^"]*)"')
_REQ_RE = re.compile(r'^\S+ /s/(?P<code>[0-9a-z]{4,12})')
_BOT_RE = re.compile(r"spider|bot|crawl|slurp|curl|wget|python", re.I)


def _pull_log_lines() -> list[str]:
    """ssh 拉主站访问日志(只拉含 /s/ 的行,省传输)。"""
    cmd = ["ssh", "-i", str(SSH_KEY), "-o", "StrictHostKeyChecking=accept-new",
           "-o", "ConnectTimeout=15", VPS_HOST,
           f"grep ' /s/' {LOG} 2>/dev/null || true"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "ssh 失败")[:200])
    return [ln for ln in r.stdout.splitlines() if ln.strip()]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recent", action="store_true", help="打印最近 20 条原始命中")
    ap.add_argument("--days", type=int, default=0, help="只统计近 N 天")
    args = ap.parse_args()

    cmap = {row["code"]: row for row in
            json.loads(CODEMAP.read_text(encoding="utf-8"))} \
        if CODEMAP.exists() else {}

    rows = []
    for ln in _pull_log_lines():
        m = _LINE_RE.match(ln)
        if not m:
            continue
        rm = _REQ_RE.match(m.group("req"))
        if not rm:
            continue
        if _BOT_RE.search(m.group("ua")):
            continue                        # 爬虫不算真人点击
        try:
            t = datetime.strptime(m.group("time")[:20], "%d/%b/%Y:%H:%M:%S")
        except ValueError:
            t = None
        rows.append({"code": rm.group("code"), "t": t,
                     "ref": m.group("ref"), "ua": m.group("ua"),
                     "ip": m.group("ip")})
    if args.days and rows:
        cut = datetime.now() - timedelta(days=args.days)
        rows = [r for r in rows if r["t"] and r["t"] >= cut]

    if not rows:
        print("暂无 /s/ 命中(还没有人点短链)")
        return

    if args.recent:
        for r in rows[-20:]:
            title = cmap.get(r["code"], {}).get("title", "?")[:24]
            print(f"{r['t']} | {r['code']:8} | {r['ip']:15} | "
                  f"ref={r['ref'][:40] or '(直接)'} | {title}")
        return

    by_code = Counter(r["code"] for r in rows)
    by_hour = Counter(r["t"].hour for r in rows if r["t"])
    refs = Counter((r["ref"][:60] or "(直接/无 Referer)")
                   for r in rows if "tian1she.xyz" not in r["ref"])
    print(f"真人点击总数: {len(rows)} (去重 IP {len({r['ip'] for r in rows})})")
    print("\n== 按资源 ==")
    for code, n in by_code.most_common():
        info = cmap.get(code, {})
        print(f"  {code:8} x{n:<4} {info.get('kind', '?'):6} "
              f"{info.get('title', '(码表里没有,可能已下线)')[:36]}")
    if by_hour:
        print("\n== 按小时分布(0-23) ==")
        print("  " + " ".join(f"{h:2d}" for h in range(24)))
        print("  " + " ".join(f"{by_hour.get(h, 0):2d}" for h in range(24)))
    print("\n== 来源(非本站 Referer) ==")
    for ref, n in refs.most_common(8):
        print(f"  x{n:<4} {ref}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"失败: {exc}", file=sys.stderr)
        sys.exit(1)
