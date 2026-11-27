"""只读验证指定草稿的全篇编辑器快照；不点击、保存或记录正文。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publishers import mp_store  # noqa: E402
from publishers.mp_editor_snapshot import (  # noqa: E402
    SnapshotError,
    read_draft_snapshot,
    valid_draft_id,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", type=int, default=0, help="公众号 ID（默认使用默认号）")
    parser.add_argument("--appmsgid", required=True, help="草稿箱里的 appmsgid")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--mode", choices=("publish", "mass"), help=argparse.SUPPRESS)
    parser.add_argument("--go", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--click-and-probe", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--i-understand", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.go or args.click_and_probe:
        parser.error("探针已改为只读，不支持 --go 或 --click-and-probe")
    if not valid_draft_id(args.appmsgid):
        parser.error("草稿 ID 格式不正确")

    try:
        account = mp_store.get(args.account) if args.account else mp_store.default()
    except Exception:  # noqa: BLE001 - 不输出账号记录或凭证
        print("无法读取指定的公众号账号")
        return 1
    if account is None:
        print("没有可用的公众号账号")
        return 1
    try:
        snapshot = read_draft_snapshot(account, args.appmsgid, headless=args.headless)
    except SnapshotError as exc:
        print(f"只读核验失败：{exc}")
        return 1
    print(f"只读核验通过：{len(snapshot.items)} 篇，当前第 {snapshot.active_index + 1} 篇。"
          "仅核验编辑器结构，未发表。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
