# -*- coding: utf-8 -*-
"""App 域 vs 网页域：#5 的 unhuman 是不是跨域生效。

用法：
    env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 tools/_probe_app_domain.py

只读 GET，不写库。判据：
- App 域 200、网页域 403 → unhuman 只钉网页域，**换域即解**，值得改造协议路
- 两边都 403 unhuman     → 账号级封控，跨域，模拟器/换端都救不了
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import get_engine
from app.db.models import Account, Credential
from app.infra.credentials import decrypt
from app.infra.http import request_via

AID = "2034598257951772697"
APP_UA = ("com.zhihu.android/Futureve/9.33.0 Mozilla/5.0 (Linux; Android 13; "
          "Pixel 8 Build/TQ3A.230901.001; wv) AppleWebKit/537.36 (KHTML, like "
          "Gecko) Version/4.0 Chrome/119.0.6045.193 Mobile Safari/537.36")
APP_HDR = {
    "User-Agent": APP_UA,
    "x-api-version": "3.0.91",
    "x-app-version": "9.33.0",
    "x-app-za": ("OS=Android&Release=13&Model=Pixel%208&VersionName=9.33.0"
                 "&VersionCode=9330&Width=1080&Height=2400&DeviceType=phone"),
    "x-app-bundle": "com.zhihu.android",
    "Accept": "application/json",
}

CASES = [
    ("App域 /answers/{aid}", "https://api.zhihu.com/answers/" + AID, True),
    ("App域 /me", "https://api.zhihu.com/me", True),
    ("网页域 /api/v4/me", "https://www.zhihu.com/api/v4/me?include=account_status", False),
    ("网页域 /answers/{aid}/voters", f"https://www.zhihu.com/api/v4/answers/{AID}/voters?limit=1&offset=0", False),
]


def main() -> int:
    db = Session(get_engine())
    acc = db.get(Account, 5)
    row = db.scalars(select(Credential).where(
        Credential.account_id == 5, Credential.kind == "cookie")).first()
    ck = decrypt(row.encrypted_blob) if row else ""
    print(f"账号 #{acc.id} {acc.nickname}  cookie {len(ck)} 字符\n")

    for label, url, is_app in CASES:
        if is_app:
            from app.infra.context import RequestContext

            ctx = RequestContext(ua=APP_UA, headers=dict(APP_HDR),
                                 impersonate="chrome", mobile=True)
        else:
            from app.adapters.zhihu import ZhihuAdapter

            ctx = ZhihuAdapter.ctx(acc, xhr=True)
        try:
            r = request_via(ctx, "GET", url, cookie=ck, timeout=20)
            body = (r.text or "")[:180].replace("\n", " ")
            print(f"{label:<30} HTTP {r.status_code}  {body}")
        except Exception as exc:  # noqa: BLE001
            print(f"{label:<30} 异常 {type(exc).__name__}: {str(exc)[:90]}")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
