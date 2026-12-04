#!/usr/bin/env python3
"""协议预检(_precheck)真号验证(2026-11-04)。

背景:发布通道改判为"协议预检 + 浏览器落笔"——凭据失效/目标吧不存在
这类硬前提,进浏览器前用 aiotieba 一次 GET 挡下(#14 实证:被封的号
走完浏览器全程才知道,白折腾 40s 还吃滑块墙)。

验证四件事:
1. 真号 + 真吧:get_self_info + get_fid 双查通过 → None(放行进浏览器)
2. 真号 + 不存在的吧:fid=0 被显式判掉 → 预检挡下(错误串含 fid=0)
3. 假 BDUSS:get_self_info 的 .err 抛出,错误串保留服务端原文
   (给 AccountHub.from_error 的关键词映射用,如 -100/登录 → expired)
4. publish() 接线冒烟:预检挡下时返回 needs_human=True 且不开浏览器

自包含(不依赖 Web 服务在跑):本地直连 DB。
用法:py -X utf8 tools/_tieba_precheck_test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    from app.adapters.base import get_adapter
    from app.db.database import get_session_factory
    from app.db.models import Account

    db = get_session_factory()()
    acc = db.get(Account, 4)
    if acc is None:
        print("!! 账号 #4 不存在")
        return 1
    ad = get_adapter("tieba")

    fails = 0

    # ① 真号 + 真吧(考研)→ 放行
    err = ad._precheck(acc, "考研")
    ok1 = err is None
    print(f"[1] 真号+考研吧:    {'PASS 放行进浏览器' if ok1 else 'FAIL ' + err}")
    fails += 0 if ok1 else 1

    # ② 真号 + 不存在的吧 → 挡下,错误串含 fid=0
    err = ad._precheck(acc, "这个吧不存在xyz123")
    ok2 = err is not None and "fid=0" in err
    print(f"[2] 真号+假吧名:    "
          f"{'PASS 预检挡下' if ok2 else 'FAIL ' + str(err)}")
    fails += 0 if ok2 else 1

    # ③ 假 BDUSS(直测 async 核心)→ 抛出且保留服务端原文
    #   ★ aiotieba 客户端就校验 BDUSS 长度(192 字符),太短根本到不了
    #     服务端 —— 用合法长度的假值打真服务端路径
    from vendor._compat import run_async

    try:
        run_async(ad._precheck_async("A" * 192, ""), timeout=40)
        print("[3] 假BDUSS:        FAIL 竟然通过了")
        fails += 1
    except Exception as exc:  # noqa: BLE001
        txt = f"{type(exc).__name__}:{exc}"
        ok3 = "-100" in txt or "登录" in txt or "login" in txt.lower()
        print(f"[3] 假BDUSS:        "
              f"{'PASS 挡下,服务端原文可被 ERROR_MAP 匹配' if ok3 else 'WARN 原因未知'}"
              f" → {txt[:100]}")
        fails += 0 if ok3 else 1

    # ④ publish() 接线:假吧名时预检挡下、不开浏览器、needs_human=True
    res = ad.publish(acc, "标题", "正文", "这个吧不存在xyz123")
    ok4 = (not res.ok) and res.needs_human and "fid=0" in (res.error or "")
    print(f"[4] publish 接线:   "
          f"{'PASS 预检挡下且 needs_human' if ok4 else 'FAIL ' + str(res.error)}")
    fails += 0 if ok4 else 1

    print(f"\n结果:{'ALL PASS' if fails == 0 else f'{fails} 项 FAIL'}")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
