# -*- coding: utf-8 -*-
"""知乎接口逆向验证（只读 + 零副作用）。

目的：把"接口规格"从代码推测变成实测事实，回答四个问题：

1. `tools/zhihu_sign.js` 算出的 `x-zse-96` 在**匿名**下能否换来 200？
   （能 → 签名算法本身正确，缺口只在"没调用"）
2. 签名原文里的 `d_c0` 必须与 Cookie 里的那份**一致**吗？
   （不一致 → 403 10003，即为签名原文规则的实证）
3. 同一条免签 GET，匿名 200、#5 cookie 403 —— 再确认一次 unhuman 是账号维度。
4. `zhuanlan` 域的写接口（PUT publish）对 #5 是否也被 unhuman 拦住？
   用**不存在的 draft id**，零副作用：若回"草稿不存在/参数错"⇒ 写门禁仍通；
   若回 403 unhuman ⇒ 专栏也一起被降权。

用法：
    env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 \
        tools/_reverse_zhihu_spec.py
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
from tools.zhihu_draft import cookie_val, sign  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
AID = "2104205159370965388"           # 一篇公开专栏文（只读）
PATH_Q = f"/api/v4/articles/{AID}"
ZSE93 = "101_3_3.0"


def brief(text: str, n: int = 150) -> str:
    return (text or "").replace("\n", " ")[:n]


def main() -> int:
    from curl_cffi import requests as creq

    s = creq.Session(impersonate="chrome")

    # ---- 0. 取一份真 d_c0（匿名首页不发，只能借已登录号的） --------
    db = Session(get_engine())
    acc = db.get(Account, 5)
    row = db.scalars(select(Credential).where(
        Credential.account_id == 5, Credential.kind == "cookie")).first()
    ck = decrypt(row.encrypted_blob) if row else ""
    dc0 = cookie_val(ck, "d_c0")
    print(f"[0] 借用 #5 的 d_c0 = {dc0[:20]}…  (len={len(dc0)})")

    hdr = {"User-Agent": UA,
           "Accept": "application/json, text/plain, */*",
           "Accept-Language": "zh-CN,zh;q=0.9",
           "Referer": f"https://zhuanlan.zhihu.com/p/{AID}"}
    anon = {"Cookie": f"d_c0={dc0}"}          # 只有 d_c0，没有 z_c0

    # ---- 1. 带正确签名（Cookie 里就是签名用的那份 d_c0） -----------
    sig = sign(PATH_Q, dc0)
    r = s.get("https://www.zhihu.com" + PATH_Q, timeout=20,
              headers={**hdr, **anon, "x-zse-93": ZSE93, "x-zse-96": sig})
    print(f"[1] 有 d_c0+正确签名   HTTP {r.status_code}  sig={sig[:16]}…  "
          f"{brief(r.text)}")

    # ---- 2. 签名里的 d_c0 与 Cookie 不一致（对照） -----------------
    sig_bad = sign(PATH_Q, dc0 + "tamper")
    r = s.get("https://www.zhihu.com" + PATH_Q, timeout=20,
              headers={**hdr, **anon, "x-zse-93": ZSE93, "x-zse-96": sig_bad})
    print(f"[2] 有 d_c0+d_c0 不一致 HTTP {r.status_code}  {brief(r.text)}")

    # ---- 3. 有 d_c0 但不带签名（对照） ----------------------------
    r = s.get("https://www.zhihu.com" + PATH_Q, timeout=20,
              headers={**hdr, **anon})
    print(f"[3] 有 d_c0+不带签名   HTTP {r.status_code}  {brief(r.text)}")

    # ---- 4. 完全匿名（无任何 cookie） -----------------------------
    r = s.get("https://www.zhihu.com" + PATH_Q, timeout=20, headers=hdr)
    print(f"[4] 完全匿名           HTTP {r.status_code}  {brief(r.text)}")

    # ---- 5. #5 cookie（账号维度复核 + 专栏读） ---------------------
    ad = __import__("app.adapters.zhihu", fromlist=["ZhihuAdapter"]).ZhihuAdapter()
    ctx = ad.ctx(acc, xhr=True)          # 用号自己的 UA/头/出口
    dc0_5 = dc0

    sig5 = sign(PATH_Q, dc0_5)
    r = request_via(ctx, "GET", "https://www.zhihu.com" + PATH_Q, cookie=ck,
                    timeout=20, headers={**hdr, "x-zse-93": ZSE93,
                                         "x-zse-96": sig5})
    print(f"[5] #5+签名 读专栏     HTTP {r.status_code}  {brief(r.text)}")

    # ---- 6. #5 零副作用探 zhuanlan 写门禁 -------------------------
    # 不存在的 draft id：不会建稿、不会发文、不会留任何对象。
    fake = "9999999999999999"
    url = f"https://zhuanlan.zhihu.com/api/articles/{fake}/publish"
    r = request_via(ctx, "PUT", url, cookie=ck, timeout=20,
                    headers={"Content-Type": "application/json",
                             "x-requested-with": "fetch",
                             "x-xsrftoken": cookie_val(ck, "_xsrf"),
                             "Referer": "https://zhuanlan.zhihu.com/write",
                             "Origin": "https://zhuanlan.zhihu.com"},
                    data=b"{}")
    print(f"[6] #5 写门禁(fake id) HTTP {r.status_code}  {brief(r.text, 220)}")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
