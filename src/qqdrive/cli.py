"""命令行入口。

用法示例：
    python -m qqdrive probe                      # 通道连通性自检
    python -m qqdrive feeds --guild-id 627...    # 拉取频道帖子（原样输出 JSON）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from qqdrive.channels import build_client
from qqdrive.core.config import load_config
from qqdrive.core.errors import QQDriveError


def _dump(obj: Any) -> None:
    """以 UTF-8 安全地打印 JSON。"""
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    sys.stdout.buffer.write(text.encode("utf-8", "replace"))
    sys.stdout.buffer.write(b"\n")


async def _probe(as_json: bool) -> int:
    cfg = load_config()
    client = build_client(cfg.channel)
    print(f"[通道] transport={cfg.channel.transport}  端点={cfg.channel.mcp_endpoint}", file=sys.stderr)
    try:
        data = await client.call("get-my-join-guild-info", {})
    except QQDriveError as exc:
        print(f"[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()

    total = data.get("total_count", 0)
    print(f"[成功] 连通正常，已加入 {total} 个频道", file=sys.stderr)
    if as_json:
        _dump(data)
    return 0


async def _feeds(guild_id: str, get_type: int, count: int, as_json: bool) -> int:
    cfg = load_config()
    client = build_client(cfg.channel)
    try:
        data = await client.call(
            "get-guild-feeds",
            {"guild_id": guild_id, "get_type": get_type, "count": count},
        )
    except QQDriveError as exc:
        print(f"[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()

    feeds = data.get("feeds") or []
    print(f"[成功] 取得 {len(feeds)} 条帖子 (has_more={data.get('has_more')})", file=sys.stderr)
    if as_json:
        _dump(data)
    else:
        for f in feeds:
            print(f"  - {f.get('feed_id')}  {f.get('author')}  {(f.get('title') or '')[:50]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qqdrive", description="腾讯频道网盘资源采集与分析 Agent")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # 每个子命令也接受 --json，避免必须写在子命令之前
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="输出原始 JSON")

    sub.add_parser("probe", parents=[common], help="通道连通性自检")

    p_feeds = sub.add_parser("feeds", parents=[common], help="拉取频道帖子")
    p_feeds.add_argument("--guild-id", required=True)
    p_feeds.add_argument("--get-type", type=int, default=2, choices=(1, 2), help="1=热门 2=最新")
    p_feeds.add_argument("--count", type=int, default=20)

    args = parser.parse_args(argv)

    if args.cmd == "probe":
        return asyncio.run(_probe(args.json))
    if args.cmd == "feeds":
        return asyncio.run(_feeds(args.guild_id, args.get_type, args.count, args.json))

    parser.error(f"未知命令: {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
