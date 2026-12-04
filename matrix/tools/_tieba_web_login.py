# -*- coding: utf-8 -*-
"""★ 贴吧**网页层**登录(持久化档案版)—— 一次性扫码,档案长期生效。

## 为什么 login_capture 不够(2026-11-04 首帖实测)

`login_capture` 抓 BDUSS 值入库,协议路(aiotieba)够用;但贴吧**新版网页**
不再认"光杆 BDUSS":全新无痕上下文里注入 BDUSS,吧页照常渲染未登录,
点「发贴」弹扫码框 —— 网页层把登录态和**整套 cookie 组(BAIDUID/STOKEN/
PTOKEN…)+ 设备指纹**绑在一起看。

## 本工具的解法

用 `open_session`(带账号的持久化档案 + 绑定代理 + 存档 UA)打开 passport
登录页,**人扫码登录发生在档案会话里**:
1. 登录成功 → 检测 STOKEN 出现(网页登录态的标志,BDUSS 平时就在);
2. BDUSS 值顺手回写凭据表(协议路/网页路同一现场,不会再漂);
3. `seal_login` 封印 UA + 出口 IP(与运行时同源);
4. 会话关闭时 `storage_state` 自动落盘 → 以后每次会话都是"回头客"。

用法:
    python tools/_tieba_web_login.py --account 4
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("tieba_web_login")

LOGIN_URL = ("https://passport.baidu.com/v2/?login"
             "&u=https%3A%2F%2Ftieba.baidu.com%2F")


def main() -> int:
    ap = argparse.ArgumentParser(description="贴吧网页层登录(持久化档案)")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--timeout", type=int, default=300,
                    help="等人扫码的秒数(默认 300)")
    args = ap.parse_args()

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session
    from app.infra.credentials import credential_of, set_credential
    from app.infra.egress import seal_login

    db = get_session_factory()()
    try:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 #{args.account} 不存在")
            return 1
        old_bduss = credential_of(acc, "bduss")
        print(f"账号 #{acc.id} {acc.platform}/{acc.label}")
        print(f"档案: data/browser_state/{acc.platform}-{acc.id}.json")
        print("\n[1/2] 打开登录页 —— 请在弹出的浏览器窗口里完成登录"
              "(扫码或账密),成功后本工具自动继续\n")

        # headless 显式 False:登录必须给人看真窗口
        s = open_session(acc, platform="tieba", headless=False)
        with s:
            try:
                s.goto(LOGIN_URL, timeout=60_000)
            except Exception as exc:  # noqa: BLE001
                print(f"✗ 登录页打不开:{exc}")
                return 1

            deadline = time.time() + max(30, args.timeout)
            logged = False
            while time.time() < deadline:
                try:
                    names = {c["name"] for c in
                             s._ctx.cookies("https://tieba.baidu.com")}
                except Exception:  # noqa: BLE001
                    names = set()
                if "STOKEN" in names and "BDUSS" in names:
                    logged = True
                    break
                time.sleep(2.0)
            if not logged:
                print("✗ [超时] 没等到网页登录态(STOKEN 未出现),什么都没写")
                return 1

            print("      检测到登录成功(STOKEN 已下发),回 tieba 验一下登录态")
            s.human_pause(1.5, 3.0)
            s.goto("https://tieba.baidu.com/", timeout=45_000)
            s.human_pause(2.0, 3.5)
            has_login_btn = s.wait_for("text=登录", timeout=2500)
            shot = s.screenshot("web-login-done")
            print(f"      贴吧首页{'仍有登录按钮' if has_login_btn else '已登录 ✓'}"
                  f"(截图 {shot})")

            # BDUSS 回写(可能同值,幂等):协议路/网页路同一现场
            try:
                bd = next((c["value"] for c in
                           s._ctx.cookies("https://tieba.baidu.com")
                           if c["name"] == "BDUSS"), "")
                if bd and bd != old_bduss:
                    set_credential(db, acc.id, "bduss", bd)
                    db.commit()
                    print(f"      BDUSS 已更新入库(旧 …{old_bduss[-4:]}"
                          f" → 新 …{bd[-4:]})")
                else:
                    print("      BDUSS 与库里一致,不重写")
            except Exception as exc:  # noqa: BLE001
                print(f"      ⚠ BDUSS 回写失败:{exc}")

            ua = ""
            try:
                ua = str(s.page.evaluate("() => navigator.userAgent") or "")
            except Exception:  # noqa: BLE001
                pass
            sealed = seal_login(db, acc.id, ua=ua)
            print(f"      登录现场已封印:UA={sealed.get('ua', '')[:48]}… "
                  f"IP={sealed.get('ip', '')}")
            # 会话退出时 storage_state 自动落盘(browser.__exit__)
        print("\n[2/2] 档案已保存 —— 以后这个号的浏览器会话都带着这套登录态")
        print("下一步: python tools/browser_probe.py --platform tieba "
              f"--account {acc.id} --forum <吧名>   # 验证发帖入口")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
