# -*- coding: utf-8 -*-
"""知乎读接口可用性测绘（只读）—— 找出 unhuman 到底压了哪些端点。

背景（2026-11-18）：#5 的 `/voters`、`/comments`、`articles/{id}` 全 403
unhuman，但同一时刻它**发回答成功**（post#20，19:10）。所以"unhuman 是账号
维度、读写全废"这个结论是错的 —— 至少写没废。真正要回答的是：

    **哪些读端点还活着？** 只要有一个能拿到内容的读端点，
    探活/指标就不必依赖被拦的那两个。

用法：
    env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 \
        tools/_probe_zhihu_readmap.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.database import get_engine  # noqa: E402
from app.db.models import Account, Credential  # noqa: E402
from app.infra.credentials import decrypt  # noqa: E402
from app.infra.http import request_via  # noqa: E402
from tools.zhihu_draft import _dc0, sign  # noqa: E402

#: 自己的回答 / 专栏文（#5 真实产出的）
AID = "2106464228106303146"
PID = "2104205159370965388"
UID = ""            # 下面从 /me 里取

HDR = {"Accept": "application/json, text/plain, */*",
       "Referer": "https://www.zhihu.com/"}


def brief(r, n: int = 110) -> str:
    try:
        t = (r.text or "").replace("\n", " ")
    except Exception:  # noqa: BLE001
        return "<no text>"
    return t[:n]


def main() -> int:
    db = Session(get_engine())
    acc = db.get(Account, 5)
    row = db.scalars(select(Credential).where(
        Credential.account_id == 5, Credential.kind == "cookie")).first()
    ck = decrypt(row.encrypted_blob) if row else ""
    ad = __import__("app.adapters.zhihu", fromlist=["ZhihuAdapter"]).ZhihuAdapter()
    ctx = ad.ctx(acc, xhr=True)
    dc0 = _dc0(ck)

    # (标签, path, 是否带签名)
    cases = [
        ("/me", "/api/v4/me?include=account_status", False),
        ("answers/{aid}", f"/api/v4/answers/{AID}", False),
        ("answers/{aid}/voters", f"/api/v4/answers/{AID}/voters?limit=1&offset=0", False),
        ("answers/{aid}/comments", f"/api/v4/answers/{AID}/comments?limit=1&offset=0", False),
        ("articles/{id}", f"/api/v4/articles/{PID}", True),
        ("answers/{aid} 带签名", f"/api/v4/answers/{AID}", True),
        ("questions/{qid}", "/api/v4/questions/32185170", False),
        ("search_v3", "/api/v4/search_v3?t=general&q=%E8%80%83%E7%A0%94&limit=1", False),
    ]

    for label, path, need_sign in cases:
        h = dict(HDR)
        if need_sign:
            if not dc0:
                print(f"{label:<24} 跳过（无 d_c0，签不出来）")
                continue
            h["x-zse-93"] = "101_3_3.0"
            h["x-zse-96"] = sign(path, dc0)
        try:
            r = request_via(ctx, "GET", "https://www.zhihu.com" + path,
                            cookie=ck, headers=h, timeout=20)
            print(f"{label:<24} HTTP {r.status_code}  {brief(r)}")
        except Exception as exc:  # noqa: BLE001
            print(f"{label:<24} 异常 {type(exc).__name__}: {str(exc)[:70]}")

    # 用还活着的端点验证"能拿到内容"到哪一步
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
