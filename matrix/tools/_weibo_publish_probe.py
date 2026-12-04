# -*- coding: utf-8 -*-
"""微博发帖 100006 只读诊断(不发帖)。

100006「请求非法」可能是三种完全不同的病,处置完全不同:
  A. 登录态没了       → 要人重新扫码
  B. XSRF 与 SUB 不配套 → cookie_sync 抄一次浏览器档案就行
  C. 发帖接口参数/风控  → 改代码
先用只读接口把 A/B 排除掉,再谈 C。
"""
from __future__ import annotations

import sys

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.credentials import credential_of


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)
        ck = credential_of(acc, "sub")
        print(f"[0] #{acc.id} {acc.nickname} state={acc.state} cookie {len(ck)} 字")
        for k in ("SUB", "SUBP", "XSRF-TOKEN", "SCF", "ALF", "M_WEIBOCN_PARAMS"):
            print(f"    {k:20} {'有' if k + '=' in ck else '缺'}")
        if not ck:
            print("✗ 没有 cookie")
            return 2

        from app.adapters.weibo import WeiboAdapter
        from app.infra.http import request_via

        a = WeiboAdapter()
        ctx = a.ctx(acc, mobile=True, xhr=True)
        try:
            r = request_via(ctx, "GET", "https://m.weibo.cn/api/config",
                            cookie=ck, headers={"MWeibo-Pwa": "1",
                                                "Referer": "https://m.weibo.cn/"})
            j = r.json()
            d = j.get("data") or {}
            print(f"[1] /api/config ok={j.get('ok')} login={d.get('login')} "
                  f"uid={d.get('uid')} st={str(d.get('st'))[:12]}")
        except Exception as exc:  # noqa: BLE001
            print(f"[1] /api/config 异常:{type(exc).__name__}: {exc}")

        # 平台当前认可的 st(和 cookie 里那个对比:不一致就是"漂移")
        local_st = a._xsrf(ck)
        print(f"[2] cookie 内 XSRF-TOKEN:{local_st[:16]}…({len(local_st)} 字)")
        if local_st:
            try:
                r2 = request_via(ctx, "GET", "https://m.weibo.cn/api/config",
                                 cookie=ck, headers={"MWeibo-Pwa": "1",
                                                     "Referer": "https://m.weibo.cn/"})
                plat_st = str((r2.json().get("data") or {}).get("st") or "")
                print(f"[3] 平台下发 st:{plat_st[:16]}…({len(plat_st)} 字) "
                      f"→ {'一致' if plat_st == local_st else '★ 不一致(就是 100006 的典型成因)'}")
            except Exception as exc:  # noqa: BLE001
                print(f"[3] 读平台 st 失败:{exc}")

        # 能不能读到自己主页(证明 SUB 本身有效)
        uid = a.uid_of(acc) if hasattr(a, "uid_of") else ""
        print(f"[4] 存档 uid:{uid or '(空)'}")
        if uid:
            try:
                r3 = request_via(ctx, "GET",
                                 f"https://m.weibo.cn/api/container/getIndex?type=uid&value={uid}",
                                 cookie=ck, headers={"MWeibo-Pwa": "1",
                                                     "Referer": f"https://m.weibo.cn/u/{uid}"})
                j3 = r3.json()
                d3 = (j3.get("data") or {}).get("userInfo") or {}
                print(f"[5] 主页读取 ok={j3.get('ok')} 昵称={d3.get('screen_name')} "
                      f"微博数={d3.get('statuses_count')}")
            except Exception as exc:  # noqa: BLE001
                print(f"[5] 主页读取异常:{exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
