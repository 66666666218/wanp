# -*- coding: utf-8 -*-
"""★ 知乎**人工验证**通道(need_verify 解封工具)—— 风控墙只能人来过。

## 背景(2026-11-05/06 实测)

知乎给号打上**账号级风控标记**后,冷却到期再发照样弹
「你的弱网络环境或行为异常,请进行安全验证」—— 系统侧自救(养号/换指纹/等待)
全部无效,唯一出路是**人在真实会话里完成一次验证**。

## 本工具的解法(参照 tools/_tieba_web_login.py 的持久化档案思路)

用 `open_session`(账号持久化档案 + 绑定代理 + 存档 UA)打开知乎首页,
**人在弹出的窗口里完成验证**:
1. 每 10 秒把 storage_state 落盘一次 —— **你随时关窗口都不丢进度**;
2. 检测到 `z_c0`(知乎登录令牌)就把**整串 cookie 回写凭据库**
   (协议路/网页路同一现场);
3. 结束时 `seal_login` 封印 UA + 出口 IP(与运行时同源);
4. z_c0 在场 ⇒ `note_relogin` 自动解除 need_verify 标记(冷却清零)。

用法:
    python tools/_zhihu_manual_verify.py --account 2
    python tools/_zhihu_manual_verify.py --account 1 --timeout 1800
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
log = get_logger("zhihu_manual_verify")

HOME = "https://www.zhihu.com/"


def _z_c0(ctx) -> str:
    try:
        return next((c["value"] for c in ctx.cookies("https://www.zhihu.com")
                     if c["name"] == "z_c0"), "")
    except Exception:  # noqa: BLE001
        return ""


def _cookie_string(ctx) -> str:
    try:
        return "; ".join(f"{c['name']}={c['value']}" for c in
                         ctx.cookies("https://www.zhihu.com") if c.get("value"))
    except Exception:  # noqa: BLE001
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="知乎人工验证(need_verify 解封)")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--timeout", type=int, default=1800,
                    help="等人操作的秒数(默认 1800 = 30 分钟)")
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
        print(f"账号 #{acc.id} {acc.platform}/{acc.label} "
              f"state={acc.state} 冷却至 {acc.cooldown_until}")
        print(f"档案: data/browser_state/{acc.platform}-{acc.id}.json")
        print("\n" + "=" * 60)
        print("请在弹出的浏览器窗口里完成知乎的安全验证(滑块/短信等)。")
        print("· 完成后不用做任何操作,工具自动检测并收尾")
        print("· 想提前结束直接关掉窗口,进度每 10 秒自动保存")
        print("=" * 60 + "\n")

        s = open_session(acc, platform="zhihu", headless=False)
        latest_cookie = credential_of(acc, "cookie")
        saved_n = 0
        closed = False
        with s:
            try:
                s.goto(HOME, timeout=60_000)
            except Exception as exc:  # noqa: BLE001
                print(f"⚠ 首页打开异常(继续等):{exc}")
            deadline = time.time() + max(60, args.timeout)
            while time.time() < deadline:
                # ① 周期落盘:人在验证中途关窗口也不丢
                try:
                    s._ctx.storage_state(path=s.state_path)
                    saved_n += 1
                except Exception:  # noqa: BLE001
                    closed = True
                    break
                # ② 快照登录令牌(有 z_c0 才更新,避免未登录串覆盖)
                z = _z_c0(s._ctx)
                if z:
                    cs = _cookie_string(s._ctx)
                    if cs and "z_c0=" in cs:
                        latest_cookie = cs
                # ③ 窗口被人关了?
                try:
                    if s.page.is_closed():
                        closed = True
                        break
                except Exception:  # noqa: BLE001
                    closed = True
                    break
                time.sleep(10.0)
            else:
                print("⏱ 等待超时,按最后快照收尾")
            print(f"      档案已周期落盘 {saved_n} 次"
                  f"{'(窗口被关闭)' if closed else ''}")

            alive = not closed
            z = _z_c0(s._ctx) if alive else ""
            if z and alive:
                cs = _cookie_string(s._ctx)
                if cs and "z_c0=" in cs:
                    latest_cookie = cs

            ua = ""
            if alive:
                try:
                    ua = str(s.page.evaluate("() => navigator.userAgent") or "")
                except Exception:  # noqa: BLE001
                    pass
        # --- 会话已结束(正常退出或人关窗),下面全是纯 DB 操作 ---

        if latest_cookie and "z_c0=" in latest_cookie:
            try:
                old = credential_of(acc, "cookie")
                if latest_cookie != old:
                    set_credential(db, acc.id, "cookie", latest_cookie)
                    db.commit()
                    print("      知乎 cookie 已更新入库(z_c0 在场)")
                else:
                    print("      cookie 与库里一致,不重写")
            except Exception as exc:  # noqa: BLE001
                print(f"      ⚠ cookie 回写失败:{exc}")
            try:
                sealed = seal_login(db, acc.id, ua=ua)
                print(f"      登录现场已封印:UA={sealed.get('ua', '')[:48]}… "
                      f"IP={sealed.get('ip', '')}")
            except Exception as exc:  # noqa: BLE001
                print(f"      ⚠ 封印失败(不影响验证):{exc}")
            # z_c0 在场 = 人在真实会话里过了关 ⇒ 清 need_verify 标记
            try:
                from app.services.account_hub import AccountHub
                AccountHub(db).note_relogin(acc)
                db.refresh(acc)
                print(f"      ✓ need_verify 已解除,账号状态={acc.state},"
                      f"冷却已清零 —— 发帖调度自动恢复")
            except Exception as exc:  # noqa: BLE001
                print(f"      ⚠ 解除标记失败:{exc}(可手动 POST "
                      f"/api/accounts/{acc.id}/relogin)")
            return 0
        print("✗ 会话结束时没拿到 z_c0(未登录成功)—— 什么都没改,"
              "需要重新登录:python tools/login_capture.py --platform zhihu "
              f"--account {acc.id}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
