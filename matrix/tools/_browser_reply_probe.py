# -*- coding: utf-8 -*-
"""判别实验：协议路出码时，浏览器网页端回帖能否独立发出去。

协议路 App 的 stk 验签仍有未解变量；网页端回帖走的是**另一套会话**
（浏览器累积 cookie + 页面表单），不经过 AddPost 的 stk 验签。如果这条
能成功，就可以在 `comment()` 里把 `retry-later:` 改成"回退浏览器"，
让出码时的养号评论不再停摆。

复用 adapter 现成的浏览器兜底分支（解墙 → 填框 → 提交），只把协议路
monkeypatch 成 None 强制走浏览器。

用法:
    python -m tools._browser_reply_probe --account 4 --tid 11235719941 \
        --content "..." --confirm
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="浏览器网页端回帖判别")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", type=int, required=True)
    ap.add_argument("--content", required=True)
    ap.add_argument("--confirm", action="store_true")
    args = ap.parse_args(argv)
    if not args.confirm:
        print("✗ 会发真实写请求，必须显式 --confirm")
        return 3

    from app.adapters.tieba import TiebaAdapter
    from app.db.database import get_session_factory
    from app.db.models import Account

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    adapter = TiebaAdapter()
    # 强制走浏览器分支：协议路本轮已经反复出码
    adapter._reply_via_protocol = lambda *a, **kw: None  # type: ignore[method-assign]
    t0 = time.time()
    res = adapter.comment(acc, str(args.tid), args.content)
    print(f"耗时 {time.time()-t0:.1f}s")
    print(f"ok={res.ok} tid={res.tid} url={res.url}")
    print(f"error={res.error}")
    return 0 if res.ok else 5


if __name__ == "__main__":
    raise SystemExit(_main())
