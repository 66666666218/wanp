# -*- coding: utf-8 -*-
"""客户激活工具:拿到卡密后在本机跑一次,写授权缓存。

    python tools/license_activate.py --card ab12...cd34
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.infra.license import activate, check_local, machine_code  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="激活卡密")
    ap.add_argument("--card", required=True, help="卡密")
    args = ap.parse_args()
    print("机器码:", machine_code())
    try:
        state = activate(args.card)
    except ValueError as exc:
        print(f"激活失败:{exc}")
        return 1
    print(f"激活成功,有效期至 {state['expires_at']}")
    ok, why = check_local()
    print("本地校验:", "通过" if ok else f"未通过({why})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
