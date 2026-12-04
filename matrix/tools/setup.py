# -*- coding: utf-8 -*-
"""一键初始化:生成 `.env`(含加密密钥)+ 建库 + 装浏览器依赖提示。

账号到手那天第一件事就是跑它:

    python tools/setup.py

★ 唯一危险点是 `SECRET_KEY`:**换了它,库里所有加密凭据全部解不开**
(等于全部重新登录)。所以本脚本:
- 已有 `.env` 且 `SECRET_KEY` 非空 → **一个字都不改**(只补缺的其它项);
- 只有 `--force` 才重新生成,且会**先警告再动手**,并把旧值备份成
  `SECRET_KEY_OLD_时间戳`(真要作废也得留个后悔药)。
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _gen_key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


def _read_env(path: Path) -> dict[str, str]:
    """读 `.env` 成 dict(保留注释由 `_write_env` 负责,这里只取键值)。"""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _write_env(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="一键初始化 .env + 建库")
    ap.add_argument("--force", action="store_true",
                    help="强制重新生成 SECRET_KEY(**会作废库里所有凭据**)")
    ap.add_argument("--no-browser", action="store_true",
                    help="跳过 Playwright/chromium 检查")
    args = ap.parse_args(argv)

    env_path = ROOT / ".env"
    tpl_path = ROOT / ".env.example"
    print("\n网盘资源矩阵系统 · 初始化")
    print("=" * 60)

    # ---- 1 .env ----
    if not env_path.exists():
        if not tpl_path.exists():
            print("✗ 缺 .env.example,无从复制")
            return 1
        text = tpl_path.read_text(encoding="utf-8")
        key = _gen_key()
        text = text.replace("SECRET_KEY=", f"SECRET_KEY={key}", 1)
        _write_env(env_path, text)
        print("  ✓ 已生成 .env(SECRET_KEY 已自动填好)")
        print("    ⚠ 把这个 key 抄一份到别处:丢了它库里的凭据全废")
    else:
        cur = _read_env(env_path)
        if not cur.get("SECRET_KEY") or args.force:
            if args.force and cur.get("SECRET_KEY"):
                print("  ⚠ --force:旧 SECRET_KEY 作废后,库里现有凭据**全部解不开**")
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                text = env_path.read_text(encoding="utf-8")
                _write_env(env_path, text + f"\n# 旧密钥备份({stamp})\n"
                                            f"# SECRET_KEY_OLD_{stamp}={cur['SECRET_KEY']}\n")
                print(f"    旧值已注释备份为 SECRET_KEY_OLD_{stamp}")
            text = env_path.read_text(encoding="utf-8")
            if "SECRET_KEY=" in text:
                text = text.replace("SECRET_KEY=", f"SECRET_KEY={_gen_key()}", 1)
            else:
                text += f"\nSECRET_KEY={_gen_key()}\n"
            _write_env(env_path, text)
            print("  ✓ SECRET_KEY 已写入 .env")
        else:
            print("  · .env 已存在且 SECRET_KEY 非空 —— 不动它(换了凭据全废)")

    # ---- 2 建库 ----
    from app.db.database import init_db

    try:
        p = init_db()
        print(f"  ✓ 数据库已建表:{p}")
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ 建库失败:{exc}")
        return 1

    # ---- 3 浏览器发布通道(贴吧/知乎发帖要用) ----
    if not args.no_browser:
        from importlib.util import find_spec

        if find_spec("playwright") is None:
            print("  ! 未装 Playwright —— 贴吧/知乎发帖走浏览器通道,装不了发不出去:")
            print("      pip install playwright && python -m playwright install chromium")
        else:
            print("  ✓ Playwright 已装(浏览器发布通道可用)")
            print("    chromium 二进制若缺失:python -m playwright install chromium")

    # ---- 4 下一步 ----
    print("\n" + "=" * 60)
    print("下一步:")
    print("  1) 把网盘 cookie 填进 .env(PAN_QUARK_COOKIE / PAN_BAIDU_COOKIE)")
    print("     —— 转存换链是变现环节,没有它采集再多也白搭")
    print("  2) 登记账号并用真浏览器登录抓凭据(先绑代理再登录!):")
    print("     python tools/login_capture.py --platform tieba --label tb1 \\")
    print("         --domain 考研资料 --proxy http://user:pass@ip:port --apply")
    print("  3) python tools/doctor.py       # 逐项体检,只看它给的『下一步』")
    return 0


if __name__ == "__main__":
    sys.exit(main())
