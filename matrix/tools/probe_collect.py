# -*- coding: utf-8 -*-
"""最小链路验证:采集 → 抽链 → 判盘型 → 统计。

用途:**半天内证明这条业务链在技术上成立**,不用等账号、不用等控制台。
贴吧采集**匿名可用**(不需要任何凭据),所以它是唯一的即时验证路径。

用法(项目根):
    python tools/probe_collect.py --platform tieba --keyword "考研资料 网盘,设计素材 网盘"
    python tools/probe_collect.py --platform zhihu --keyword "..." --cookie "$ZHIHU_CK"
    python tools/probe_collect.py --platform weibo --keyword "..." --cookie "$WEIBO_CK"

退出码:0 = 有产出;1 = 采集硬失败(按纪律,不该被读成"没搜到")。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
logger = get_logger(__name__)


def _collect(platform: str, keywords: list[str], cookie: str, limit: int) -> list[dict]:
    if platform == "tieba":
        from vendor.tieba_search import search
        return search(keywords, pages=1, rn=20, detail_limit=limit)
    if platform == "zhihu":
        from vendor.zhihu_search import search
        return search(keywords, cookie=cookie, limit=limit)
    if platform == "weibo":
        from vendor.weibo_search import search
        return search(keywords, cookie=cookie, pages=1)
    raise ValueError(f"未知平台: {platform}")


def main() -> int:
    ap = argparse.ArgumentParser(description="采集 → 抽链 最小链路验证")
    ap.add_argument("--platform", default="tieba", choices=["tieba", "zhihu", "weibo"])
    ap.add_argument("--keyword", default="考研资料 网盘,设计素材 网盘",
                    help="逗号分隔。★ 必须带『网盘/资料』限定词,裸词命中率 0%")
    ap.add_argument("--cookie", default="", help="知乎/微博需要;贴吧匿名,留空即可")
    ap.add_argument("--limit", type=int, default=20, help="取首楼详情的上限(贴吧每帖一次请求)")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON 而非摘要表")
    args = ap.parse_args()

    kws = [k.strip() for k in args.keyword.split(",") if k.strip()]
    print(f"[采集] 平台={args.platform} 关键词={kws}")

    try:
        rows = _collect(args.platform, kws, args.cookie, args.limit)
    except Exception as exc:  # noqa: BLE001 - 硬失败要说清楚,不能当"没搜到"
        kind = getattr(exc, "kind", "?")
        print(f"\n[!!] 采集硬失败(kind={kind}):{exc}")
        print("     ★ 这不是『没搜到』——按纪律必须修,不能当成空结果继续跑。")
        return 1

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    from vendor.pan_urls import kind_of

    with_link = [r for r in rows if r.get("pan_link")]
    kinds = Counter(kind_of(r["pan_link"]) for r in with_link)
    by_kw = Counter(r.get("keyword", "") for r in with_link)

    print(f"\n{'=' * 56}")
    print(f"总条数      {len(rows)}")
    print(f"带盘链      {len(with_link)}   (命中率 "
          f"{len(with_link) / len(rows) * 100:.0f}%)" if rows else "命中率 n/a")
    print(f"盘型分布    {dict(kinds) if kinds else '无'}")
    print(f"{'=' * 56}")

    if by_kw:
        print("\n按关键词:")
        for kw, n in by_kw.most_common():
            print(f"  {kw[:28]:<30} {n} 条")

    if with_link:
        print("\n样例(前 8 条带链的):")
        for r in with_link[:8]:
            print(f"\n  ─ {r.get('name') or '(匿名)'} | {r.get('keyword', '')[:16]}")
            print(f"    标题/摘要: {(r.get('snippet') or '')[:70]}")
            print(f"    盘链     : {r['pan_link'][:78]}")
            print(f"    盘型     : {kind_of(r['pan_link'])}")
            print(f"    指标     : {r.get('metrics') or {}}")
            print(f"    链接     : {r.get('url', '')[:70]}")
    else:
        print("\n[!] 没有抽到任何盘链。先自查两点:")
        print("    1) 关键词有没有带『网盘/资料/资源』限定词(裸词命中率实测 0%)")
        print("    2) 贴吧的话:盘链只在**首楼全文**里,detail_limit 是否被压到 0")
    return 0


if __name__ == "__main__":
    sys.exit(main())
