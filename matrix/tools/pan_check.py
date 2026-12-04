# -*- coding: utf-8 -*-
"""★ 网盘 cookie 有效性检查 —— **转存换链是变现环节**,它不通等于白采集。

M1 唯一没验证过的环节就是转存换链,卡的正是网盘 cookie。本工具在配好 cookie
之后**立刻**回答"这个 cookie 现在还能不能用",不用等到第一次转存失败才发现:

```bash
python tools/pan_check.py                 # 只查配了的(默认)
python tools/pan_check.py --kind quark    # 只查夸克
python tools/pan_check.py --list          # 顺便列根目录前 10 项(确认盘对不对)
```

★ 只读检查:**列目录 / 取 token**,不转存任何东西、不改盘里的内容。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("pan_check")


def check_quark(cookie: str, list_root: bool = False) -> tuple[bool, str]:
    """夸克:列根目录(cookie 失效会抛 `QuarkAuthError`)。"""
    from vendor.quark_transfer import QuarkTransfer

    try:
        q = QuarkTransfer(cookie)
        rows = q.list_dir("0")
        n = len(rows)
        if not list_root:
            return True, f"cookie 有效(根目录 {n} 项)"
        names = [str(r.get("file_name") or r.get("name") or "?") for r in rows[:10]]
        return True, (f"cookie 有效(根目录 {n} 项):" + ", ".join(names))
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if "Auth" in name or "登录" in str(exc) or "失效" in str(exc):
            return False, f"cookie **已失效**({name}):{str(exc)[:80]}"
        return False, f"检查失败({name}):{str(exc)[:80]}"


def check_baidu(cookie: str, list_root: bool = False) -> tuple[bool, str]:
    """百度:取本盘 bdstoken(写操作都要它)+ 可选列根目录。"""
    from vendor.baidupan_transfer import BaiduPanClient

    try:
        c = BaiduPanClient(cookie)
        tok = c.get_bdstoken()
        if not tok:
            return False, "取不到 bdstoken(多半是会话失效)"
        if not list_root:
            return True, f"cookie 有效(bdstoken {tok[:8]}…)"
        rows = c.list_dir("/")[:10]
        names = [str(r.get("server_filename") or "?") for r in rows]
        return True, (f"cookie 有效(bdstoken {tok[:8]}…);根目录前 {len(names)} 项:"
                      + ", ".join(names))
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if "Auth" in name or "失效" in str(exc):
            return False, f"cookie **已失效**({name}):{str(exc)[:80]}"
        return False, f"检查失败({name}):{str(exc)[:80]}"


def check_xunlei(cred_json: str, list_root: bool = False) -> tuple[bool, str]:
    """迅雷:查配额(走 token 刷新 + captcha,顺带把轮换的 refresh_token 写回)。"""
    from app.services.pan_accounts import _xunlei_quota

    info = _xunlei_quota(cred_json, fresh=True)
    if not info.get("ok"):
        return False, info.get("reason") or "配额查询失败(凭据可能失效,重新扫码)"
    left = int(info.get("left") or 0)
    total = int(info.get("total") or 0)
    gib = 1024 ** 3
    return True, (f"凭据有效(剩 {left / gib:.1f} GiB / 共 {total / gib:.1f} GiB)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="网盘 cookie 有效性检查")
    ap.add_argument("--kind", default="", choices=("", "quark", "baidu", "xunlei"),
                    help="只查某一家(默认三家都查)")
    ap.add_argument("--list", action="store_true", help="顺便列根目录前 10 项")
    args = ap.parse_args(argv)

    from config.settings import get_settings

    st = get_settings()
    print("\n网盘 cookie 检查")
    print("=" * 60)
    # ★ 2026-10-25(多号池):逐个号查,**不再只查 .env 那一份**。
    #   池里挂了三个百度号时,"百度 cookie 有效"这种单数结论会骗人 ——
    #   真正决定能不能转存的是"**有没有一个号还能写**",所以每个号单独报,
    #   末尾再给一句总结(与 `pan_bridge.quota_state` 同一口径)。
    from app.db.database import get_session_factory
    from app.services.pan_accounts import pool

    todo: list[tuple[str, str, str]] = []      # (盘型, 谁, cookie/凭据)
    try:
        with get_session_factory()() as db:
            for kind in (("quark", "baidu", "xunlei")
                         if not args.kind else (args.kind,)):
                for c in pool(db, kind, st):
                    todo.append((kind, c.short, c.cookie))
    except Exception as exc:  # noqa: BLE001 - 库还没建好时退回 .env
        print(f"  ! 读网盘账号池失败(只查 .env):{type(exc).__name__}: {exc}")
        if args.kind in ("", "quark"):
            todo.append(("quark", "quark/.env", st.pan_quark_cookie))
        if args.kind in ("", "baidu"):
            todo.append(("baidu", "baidu/.env", st.pan_baidu_cookie))
        if args.kind in ("", "xunlei"):
            todo.append(("xunlei", "xunlei/.env", st.pan_xunlei_cred))

    bad = 0
    ok_kinds: set[str] = set()
    for kind, who, ck in todo:
        if not ck:
            what = "凭据" if kind == "xunlei" else "cookie"
            print(f"  ! {who}:没有{what} —— 转存换链走不通"
                  f"(控制台「网盘账号池」加一个,或写进 .env)")
            bad += 1
            continue
        ok, why = (check_quark(ck, args.list) if kind == "quark"
                   else check_xunlei(ck, args.list) if kind == "xunlei"
                   else check_baidu(ck, args.list))
        print(f"  {'✓' if ok else '✗'} {who}:{why}")
        if ok:
            ok_kinds.add(kind)
        else:
            bad += 1
    for kind in ("baidu", "quark", "xunlei"):
        if args.kind and kind != args.kind:
            continue
        if kind in ok_kinds:
            continue
        if any(k == kind and c for k, _w, c in todo):
            print(f"  ! {kind}:没有一个号能用 —— 这个盘型的转存会整轮跳过")

    print("\n" + "=" * 60)
    if bad:
        print("下一步:补凭据")
        print("  夸克:浏览器登录 pan.quark.cn → F12 → 复制完整 cookie")
        print("  百度:浏览器登录 pan.baidu.com → F12 → 复制完整 cookie")
        print("  迅雷:python tools/login_capture.py --platform xunlei_pan"
              "(扫码,自动进池并验活)")
        print("  填法(二选一):控制台「网盘账号池」→ 添加;或写进 .env")
        print("  填完再跑:python tools/pan_check.py")
        return 1
    print("下一步:跑一次真实转存")
    print("  curl -X POST \"http://127.0.0.1:9006/api/pipeline/bridge?n=5\"")
    print("  (M1 产出标准:our_url 必须是**我们自己的**分享链接)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
