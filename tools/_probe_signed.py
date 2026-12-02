# -*- coding: utf-8 -*-
"""对照：同一份 cookie、同一个只读 GET，带 / 不带 x-zse-96 签名。

用法：
    env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 tools/_probe_signed.py

只读，不写库。判据：
- 带签名 200、不带 403 unhuman → 知乎已把「裸 cookie 的 v4 读接口」并入签名门禁，
  探测必须签名（P0 就是这处）
- 两者都 403 → 账号侧 unhuman 没解，签名也救不了，必须人工验证
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import get_engine
from app.db.models import Account, Credential, Proxy
from app.infra.credentials import decrypt
from app.infra.egress import proxy_dict
from app.infra.http import request_via
from tools.zhihu_draft import cookie_val, sign

AID = "2034598257951772697"
PATH_Q = f"/api/v4/answers/{AID}/voters?limit=1&offset=0"
URL = "https://www.zhihu.com" + PATH_Q


def main() -> int:
    db = Session(get_engine())
    acc = db.get(Account, 5)
    row = db.scalars(select(Credential).where(
        Credential.account_id == 5, Credential.kind == "cookie")).first()
    ck = decrypt(row.encrypted_blob) if row else ""
    dc0 = cookie_val(ck, "d_c0")
    print(f"d_c0 {'有' if dc0 else '无'}  {dc0[:14]}…")

    sig = sign(PATH_Q, dc0)
    print(f"x-zse-96 = {sig[:24]}…  (len={len(sig)})")

    from app.adapters.zhihu import ZhihuAdapter

    ad = ZhihuAdapter()
    cases = [("不带签名", {}),
             ("带 x-zse-93/96", {"x-zse-93": "101_3_3.0", "x-zse-96": sig})]
    proxy = db.scalars(select(Proxy).where(Proxy.id == 1)).first()
    purl = proxy.url if proxy else ""

    for ch_name, purl_ in (("本地", ""), ("tx01", purl)):
        for label, extra in cases:
            ctx = ad.ctx(acc, xhr=True)
            if purl_:
                ctx = replace(ctx, proxies=proxy_dict(purl_), proxy_url=purl_)
            h = {"Referer": f"https://www.zhihu.com/answer/{AID}"}
            h.update(extra)
            try:
                r = request_via(ctx, "GET", URL, cookie=ck, headers=h, timeout=20)
                body = (r.text or "")[:110].replace("\n", " ")
                print(f"{ch_name:<5} {label:<18} HTTP {r.status_code}  {body}")
            except Exception as exc:  # noqa: BLE001
                print(f"{ch_name:<5} {label:<18} 异常 {type(exc).__name__}: {str(exc)[:80]}")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
