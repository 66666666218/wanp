"""扫描百度盘真实占用,生成清理清单(只读,不删除)。

用法: python -X utf8 tools/pan_space_scan.py [account_label]
输出: data/pan_space_scan.json  —— 每个顶层目录的文件数/大小/建议动作

★ 为什么需要它(2026-11-24): 百度 `errno=-32 剩余空间不足` 实测确认盘真的满,
  但 `quota_usage` 的 `free` 字段回 100GB(虚假),按 `free` 判会误以为能写。
  判"满"只认 `errno=-32`,判"谁占的"必须自己遍历 —— 库里 `pan_files`
  只有 825 个文件 854GB,和 5.6TB 差了 4.7TB,清单是残缺的。
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.database import get_session_factory  # noqa: E402
from app.services import pan_accounts  # noqa: E402
from config.settings import get_settings  # noqa: E402
from vendor.baidupan_transfer import BaiduPanClient  # noqa: E402

#: 与赛道无关、可整目录清理的内容特征。**只用于"建议"**,不自动删。
_OFF_TRACK = re.compile(
    r"4K|2160p|1080p|720p|蓝光|REMUX|WEB-?DL|HDR|HEVC|x265|x264|"
    r"\.mkv|\.mp4|\.avi|\.rmvb|电影|剧集|全集|动漫|纪录片|短剧|综艺|"
    r"奧本海默|破蒼穹|繁花|韩剧|美剧",
    re.I,
)

#: 赛道相关,优先保留。
_ON_TRACK = re.compile(r"考研|真题|网课|四六级|考公|资料|讲义|笔记|真题|专业课", re.I)

SKIP_DIRS = {"来自：iPhone", "来自：PDCM00", "来自：百度App", "来自：AI相机"}


def scan(client: BaiduPanClient, root: str = "/", depth: int = 0,
         max_depth: int = 12) -> dict:
    """递归统计。返回 {files, size, truncated}。"""
    out = {"files": 0, "size": 0, "truncated": False}
    try:
        items = client.list_dir(root)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
        return out
    for it in items:
        size = it.get("size") or 0
        if str(it.get("isdir")) == "1":
            if depth >= max_depth:
                out["truncated"] = True
                continue
            sub = scan(client, str(it.get("path")), depth + 1, max_depth)
            out["files"] += sub["files"]
            out["size"] += sub["size"]
            out["truncated"] = out["truncated"] or sub.get("truncated", False)
        else:
            out["files"] += 1
            out["size"] += size
    return out


def top_dirs(client: BaiduPanClient) -> list[dict]:
    rows = []
    for it in client.list_dir("/"):
        if str(it.get("isdir")) != "1":
            continue
        name = str(it.get("server_filename") or "")
        path = str(it.get("path") or "")
        print(f"  扫描 {name[:36]} …", flush=True)
        st = scan(client, path)
        verdict = "keep"
        if name in SKIP_DIRS:
            verdict = "keep"
        elif _ON_TRACK.search(name):
            verdict = "keep"
        elif _OFF_TRACK.search(name) or name.startswith("自动转存"):
            verdict = "candidate"
        rows.append({
            "name": name, "path": path,
            "files": st["files"], "size_gb": round(st["size"] / 1024 ** 3, 2),
            "truncated": st.get("truncated", False),
            "verdict": verdict, "error": st.get("error", ""),
        })
    rows.sort(key=lambda r: r["size_gb"], reverse=True)
    return rows


def main() -> int:
    label = sys.argv[1] if len(sys.argv) > 1 else ""
    st = get_settings()
    db = get_session_factory()()
    creds = list(pan_accounts.pool(db, "baidu", st))
    if not creds:
        print("没有可用的百度账号")
        return 1
    cred = next((c for c in creds if c.label == label), creds[-1]) if label else creds[-1]
    print(f"扫描账号 {cred.label}", flush=True)
    client = BaiduPanClient(cred.cookie)
    client.timeout = 25
    q = client.quota_usage()
    print(f"quota_usage: {q}", flush=True)

    rows = top_dirs(client)
    total_gb = round(sum(r["size_gb"] for r in rows), 1)
    cand_gb = round(sum(r["size_gb"] for r in rows if r["verdict"] == "candidate"), 1)

    print("\n=== 顶层目录 ===")
    for r in rows:
        flag = "可清" if r["verdict"] == "candidate" else "保留"
        print(f"  [{flag}] {r['name'][:34]:36s} {r['files']:6d} 文件 {r['size_gb']:9.2f} GB"
              + ("  (深度截断)" if r["truncated"] else "")
              + (f"  ERR {r['error']}" if r.get("error") else ""))
    print(f"\n合计 {total_gb} GB | 可清候选 {cand_gb} GB")

    out = Path("data/pan_space_scan.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "account": cred.label, "quota": q, "scanned_at": datetime.now().isoformat(),
        "total_gb": total_gb, "candidate_gb": cand_gb, "dirs": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"清单已写 {out}")
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
