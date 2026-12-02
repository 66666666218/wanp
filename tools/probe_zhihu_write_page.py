"""列出知乎写文章页会调用的接口（只读观察，不发写请求）。

用于确定发布链路的真实端点：不猜路径，看它自己打哪些。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=6)
    ap.add_argument("--url", default="https://zhuanlan.zhihu.com/write")
    args = ap.parse_args()

    from app.infra.browser import open_session

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 {args.account} 不存在")
            return 3

    seen: list[str] = []

    def on_request(req) -> None:
        try:
            url = req.url
            if "zhihu.com" not in url:
                return
            if req.method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                line = f"{req.method:6s} {url.split('?')[0]}"
                if line not in seen:
                    seen.append(line)
        except Exception:                            # noqa: BLE001
            pass

    with open_session(acc, platform="zhihu") as s:
        s.page.on("request", on_request)
        ok = s.goto(args.url)
        print(f"打开 {args.url} -> {ok}  实际 {s.page.url[:90]}")
        s.human_pause(4.0, 6.0)
        title = s.page.title()

    print(f"\n页面标题: {title!r}")
    print(f"共 {len(seen)} 个非静态请求：\n")
    for line in seen:
        if any(k in line for k in ("/api/", "/content/", "publish", "draft",
                                   "article", "write")):
            print("  " + line)
    print("\n--- 全部 ---")
    for line in seen:
        print("  " + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
