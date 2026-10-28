"""签发离线授权码（发行方工具，不随安装包分发）。

私钥默认在 D:\\code\\gzhzdfw-secrets\\license_private.pem，
可用 GZH_LICENSE_PRIVATE_KEY 指向别处。**不要把私钥提交到 git。**

示例：
    python tools/make_license.py --to "张三" --edition personal --machine PC-XXXXX
    python tools/make_license.py --to "某工作室" --edition team --expires 2027-12-31
    python tools/make_license.py --to "试用" --edition personal --expires 2026-11-30 --machine "*"
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import licensing  # noqa: E402

DEFAULT_KEY = Path(r"D:\code\gzhzdfw-secrets\license_private.pem")


def main() -> int:
    ap = argparse.ArgumentParser(description="签发 gzhzdfw 离线授权码")
    ap.add_argument("--to", required=True, help="授权给谁（显示在设置页）")
    ap.add_argument("--edition", choices=["personal", "team"], default="personal")
    ap.add_argument("--expires", default="", help="YYYY-MM-DD；空 = 永久")
    ap.add_argument("--machine", default="*", help="机器码，* = 不绑定")
    ap.add_argument("--max-accounts", type=int, default=0, help="0 = 版本默认")
    ap.add_argument("--max-users", type=int, default=0, help="0 = 版本默认")
    ap.add_argument("--private-key", default=os.getenv("GZH_LICENSE_PRIVATE_KEY", str(DEFAULT_KEY)))
    args = ap.parse_args()

    key_path = Path(args.private_key)
    if not key_path.exists():
        print(f"找不到私钥: {key_path}", file=sys.stderr)
        print("用 GZH_LICENSE_PRIVATE_KEY 指定，或重新生成密钥对后更新 core/licensing.py 的公钥。",
              file=sys.stderr)
        return 2

    try:
        key = licensing.issue(
            key_path.read_bytes(),
            edition=args.edition,
            issued_to=args.to,
            machine=args.machine,
            expires=args.expires,
            max_accounts=args.max_accounts,
            max_users=args.max_users,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"签发失败: {exc}", file=sys.stderr)
        return 1

    print(key)
    print("\n把上面整行发给用户；用户在「团队与授权」页粘贴激活。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
