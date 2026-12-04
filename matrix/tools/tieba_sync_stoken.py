# -*- coding: utf-8 -*-
"""★ 从浏览器存档里把贴吧 `STOKEN` 同步进凭据表。

## 为什么需要它
贴吧的完整登录态是 **BDUSS + STOKEN**。我们历史上只存了 `bduss`
（`credentials` 表里 kind 只有 'bduss'），于是 `CommonReq.stoken(30)`
**一直是空串** —— 读接口不看它，写接口（发帖）就会把请求当成
"不完整的登录态"处理。

百度本身会用 BDUSS 给浏览器补发 STOKEN（域 `.tieba.baidu.com`），
所以只要这个号跑过一次浏览器会话，存档 `data/browser_state/tieba-{id}.json`
里就有现成的 STOKEN，不必让用户重新登录。

用法:
  python tools/tieba_sync_stoken.py --account 4            # 只看
  python tools/tieba_sync_stoken.py --account 4 --write     # 落库
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()


def stoken_from_state(account_id: int) -> tuple[str, str]:
    """返回 (stoken, 来源域)。优先 `.tieba.baidu.com`，其次 passport。"""
    p = ROOT / "data" / "browser_state" / f"tieba-{account_id}.json"
    if not p.exists():
        return "", ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return "", ""
    cands = [(c.get("value") or "", c.get("domain") or "")
             for c in data.get("cookies", [])
             if c.get("name") == "STOKEN" and c.get("value")]
    for want in (".tieba.baidu.com", ".passport.baidu.com"):
        for val, dom in cands:
            if dom == want:
                return val, dom
    return (cands[0][0], cands[0][1]) if cands else ("", "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="同步贴吧 STOKEN")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--write", action="store_true", help="写进凭据表")
    args = ap.parse_args(argv)

    tok, dom = stoken_from_state(args.account)
    if not tok:
        print(f"✗ 存档里没有 STOKEN（data/browser_state/tieba-{args.account}.json）")
        print("  → 先让这个号跑一次浏览器会话（百度会用 BDUSS 补发）")
        return 1
    print(f"找到 STOKEN len={len(tok)} 域={dom} 前 12 位={tok[:12]}…")
    if not args.write:
        print("（只读模式；加 --write 落库）")
        return 0

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.credentials import credential_of, set_credential

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 #{args.account} 不存在")
            return 2
        set_credential(db, args.account, "stoken", tok)
        back = credential_of(acc, "stoken")
    ok = back == tok
    print(f"{'✓ 已写入' if ok else '✗ 写入后回读不一致'} len={len(back)}")
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
