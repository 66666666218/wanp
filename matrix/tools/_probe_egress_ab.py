# -*- coding: utf-8 -*-
"""A/B: 同一份 cookie、同一组头，换出口打同一个只读接口 —— 判断 403 归因。

用法（必须绕开工具会话注入的 PYTHONPATH）：
    env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 tools/_probe_egress_ab.py

只读：GET `/api/v4/answers/{aid}/voters?limit=1`，不写任何库。
判据：
- 本地 200 + 隧道 403 → **出口脏**（账号没事），换通道
- 三个都 403          → 账号/凭据侧被标记，与出口无关
- 三个都 200          → 探测失败是「请求形态」或「时段」，要再查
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

AID = "2034598257951772697"
URL = f"https://www.zhihu.com/api/v4/answers/{AID}/voters"


def main() -> int:
    db = Session(get_engine())
    acc = db.get(Account, 5)
    if acc is None:
        print("没有账号 #5")
        return 1
    row = db.scalars(select(Credential).where(
        Credential.account_id == 5, Credential.kind == "cookie")).first()
    ck = decrypt(row.encrypted_blob) if row else ""
    print(f"账号 #{acc.id} {acc.nickname}  cookie {len(ck)} 字符  "
          f"d_c0={'d_c0' in ck}  z_c0={'z_c0' in ck}")

    channels: list[tuple[str, str]] = [("本地直连", "")]
    for p in db.scalars(select(Proxy)).all():
        channels.append((f"proxy#{p.id} {p.url.split('@')[-1]}", p.url))

    from app.adapters.zhihu import ZhihuAdapter

    ad = ZhihuAdapter()
    for label, purl in channels:
        ctx = ad.ctx(acc)                      # 与 probe 完全同一份头
        if purl:
            ctx = replace(ctx, proxies=proxy_dict(purl), proxy_url=purl)
        try:
            r = request_via(ctx, "GET", URL, cookie=ck,
                            params={"limit": 1, "offset": 0},
                            headers={"Referer": "https://www.zhihu.com/"},
                            timeout=20)
            body = (r.text or "")[:150].replace("\n", " ")
            print(f"{label:<30} HTTP {r.status_code}  {body}")
        except Exception as exc:  # noqa: BLE001
            print(f"{label:<30} 异常 {type(exc).__name__}: {str(exc)[:90]}")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
