"""并发扫描百度盘 `/自动转存` 下每个子目录的真实体积,按赛道分类。

用法: python -X utf8 tools/pan_space_scan2.py [label]
输出: data/pan_space_scan2.json

★ 为什么必须并发(2026-11-24): `list_dir` 对目录项返回 size=0,体积只能递归
  进去累加。串行扫 200 个子目录实测 >15 分钟被超时打断;6 并发约 1-2 分钟。
★ 为什么不能整目录删: `/自动转存` 里 200 个子目录**混着**考研专业课和影视剧,
  "自动转存"这个名字不构成"与赛道无关"的证据,只有子目录名能判。
"""
from __future__ import annotations

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.database import get_session_factory  # noqa: E402
from app.services import pan_accounts  # noqa: E402
from config.settings import get_settings  # noqa: E402
from vendor.baidupan_transfer import BaiduPanClient  # noqa: E402

#: 赛道相关 —— **必须保留**。判据要宽(宁可少清,不可误删真题)。
_ON_TRACK = re.compile(
    r"考研|真题|专业课|四六级|考公|上岸|网课|讲义|笔记|背诵|政治|英语|数学|"
    r"金融|机械|电路|统计|翻译|农业|公共卫生|马克思|日语|法硕|医学|计算机|"
    r"教育|心理|历史|经济|管理|复试|初试|题库|解析|大纲|押题",
    re.I,
)

#: 影视/设计软件之类,与赛道无关 —— 清理候选。
_OFF_TRACK = re.compile(
    r"短丨剧|短剧|电视剧|剧集|全集|电影|动漫|纪录片|综艺|"
    r"4K|2160p|1080P|蓝光|REMUX|WEB-?DL|HDR|"
    r"\.mkv|\.mp4|插件|渲染器|C4D|AE模板|PR模板|PS笔刷|字体库|"
    r"素材包|贴图|预设|模型库|音效|配乐",
    re.I,
)


def dir_size(client: BaiduPanClient, path: str, depth: int = 0,
             max_depth: int = 6) -> tuple[int, int]:
    """返回 (文件数, 字节数)。"""
    n = size = 0
    try:
        items = client.list_dir(path)
    except Exception:  # noqa: BLE001
        return 0, 0
    for it in items:
        if str(it.get("isdir")) == "1":
            if depth >= max_depth:
                continue
            a, b = dir_size(client, str(it.get("path")), depth + 1, max_depth)
            n += a
            size += b
        else:
            n += 1
            size += it.get("size") or 0
    return n, size


def classify(name: str) -> str:
    # 赛道词优先:名字里同时出现"考研"和"真题"这类,一律保留
    if _ON_TRACK.search(name):
        return "keep"
    if _OFF_TRACK.search(name):
        return "delete"
    return "unknown"


def main() -> int:
    label = sys.argv[1] if len(sys.argv) > 1 else ""
    st = get_settings()
    db = get_session_factory()()
    creds = list(pan_accounts.pool(db, "baidu", st))
    cred = next((c for c in creds if c.label == label), creds[-1]) if label else creds[-1]
    client = BaiduPanClient(cred.cookie)
    client.timeout = 30
    print(f"账号 {cred.label} | quota {client.quota_usage()}", flush=True)

    items = client.list_dir("/自动转存")
    dirs = [it for it in items if str(it.get("isdir")) == "1"]
    print(f"/自动转存 下 {len(dirs)} 个子目录,开始并发测量 …", flush=True)

    def work(it):
        name = str(it.get("server_filename") or "")
        path = str(it.get("path") or "")
        n, size = dir_size(client, path)
        return {"name": name, "path": path, "files": n,
                "size_gb": round(size / 1024 ** 3, 2), "verdict": classify(name)}

    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for i, r in enumerate(pool.map(work, dirs), 1):
            rows.append(r)
            if i % 25 == 0:
                print(f"  … {i}/{len(dirs)}", flush=True)

    rows.sort(key=lambda r: r["size_gb"], reverse=True)
    tot = round(sum(r["size_gb"] for r in rows), 2)
    cand = [r for r in rows if r["verdict"] == "delete"]
    keep = [r for r in rows if r["verdict"] == "keep"]
    unk = [r for r in rows if r["verdict"] == "unknown"]
    print(f"\n合计 {tot} GB 共 {len(rows)} 目录")
    print(f"  可清 {len(cand)} 个 {round(sum(r['size_gb'] for r in cand),2)} GB")
    print(f"  保留 {len(keep)} 个 {round(sum(r['size_gb'] for r in keep),2)} GB")
    print(f"  待定 {len(unk)} 个 {round(sum(r['size_gb'] for r in unk),2)} GB")

    print("\n--- 可清 top20 ---")
    for r in cand[:20]:
        print(f"  {r['size_gb']:8.2f} GB {r['files']:5d}f  {r['name'][:52]}")
    print("\n--- 保留 top12 ---")
    for r in keep[:12]:
        print(f"  {r['size_gb']:8.2f} GB {r['files']:5d}f  {r['name'][:52]}")
    print("\n--- 待定 top12 ---")
    for r in unk[:12]:
        print(f"  {r['size_gb']:8.2f} GB {r['files']:5d}f  {r['name'][:52]}")

    out = Path("data/pan_space_scan2.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "account": cred.label, "scanned_at": datetime.now().isoformat(),
        "total_gb": tot, "dirs": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n清单已写 {out}")
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
