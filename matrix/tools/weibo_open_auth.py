# -*- coding: utf-8 -*-
"""微博开放平台 OAuth2 授权助手。

## 为什么必须有这个工具
开放接口的 token 只能靠**人在浏览器里点一次授权**拿到(微博没有 client_credentials
模式给你发自己账号的内容)。所以"自动化"在这条路上只到"发"为止,
"授权"这一步天然要人参与 —— 这不是缺陷,是平台设计。

## 用法(三步)

```bash
# 1. 生成授权链接,浏览器打开,用**要发帖的那个号**登录并授权
python -X utf8 tools/weibo_open_auth.py --url

# 2. 从跳转后的地址里把 code 抄出来(5 分钟有效,一次性)
python -X utf8 tools/weibo_open_auth.py --account 3 --code xxxxxx

# 3. 核验:token 归属对不对(防止挂到别人名下)
python -X utf8 tools/weibo_open_auth.py --account 3 --whoami
```

## 前置
`.env` 里要有:
```
WEIBO_OPEN_APP_KEY=...
WEIBO_OPEN_APP_SECRET=...
WEIBO_OPEN_REDIRECT_URI=https://localhost/weibo/callback
```
回调地址必须与开放平台后台「授权回调页」**逐字一致**。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# 直接 `python tools/xxx.py` 跑时 sys.path[0] 是 tools/,补回仓库根
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.channels import weibo_open  # noqa: E402
from app.channels.base import get_channel  # noqa: E402
from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from config.settings import get_settings  # noqa: E402


def _need(test: str, hint: str) -> str:
    if not test:
        print(f"缺少配置:{hint}", file=sys.stderr)
        raise SystemExit(2)
    return test


def main() -> int:
    ap = argparse.ArgumentParser(description="微博开放平台授权")
    ap.add_argument("--account", type=int, default=0, help="本地账号 id")
    ap.add_argument("--url", action="store_true", help="打印授权链接")
    ap.add_argument("--code", default="", help="回调地址里的 code")
    ap.add_argument("--whoami", action="store_true", help="核验 token 归属")
    args = ap.parse_args()

    st = get_settings()
    key = _need(st.weibo_open_app_key, "WEIBO_OPEN_APP_KEY(open.weibo.com → 我的应用)")
    secret = _need(st.weibo_open_app_secret, "WEIBO_OPEN_APP_SECRET")
    redirect = _need(st.weibo_open_redirect_uri, "WEIBO_OPEN_REDIRECT_URI")

    if args.url:
        print(weibo_open.build_auth_url(key, redirect))
        print("\n用【要发帖的那个号】登录授权,跳转后从地址栏取 code=")
        return 0

    if not args.account:
        print("请用 --account 指定本地账号 id", file=sys.stderr)
        return 2

    factory = get_session_factory()
    with factory() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"账号 {args.account} 不存在", file=sys.stderr)
            return 2

        if args.code:
            bundle = weibo_open.exchange_code(key, secret, redirect, args.code)
            weibo_open.save_token(db, acc.id, bundle)
            days = ((bundle.expires_at - time.time()) / 86400
                    if bundle.expires_at else 0)
            print(f"已保存 token:uid={bundle.uid} 有效期≈{days:.1f} 天")
            if days and days < 1:
                print("⚠️ 有效期不足 1 天,检查应用是否在测试模式")
            return 0

        if args.whoami:
            out = get_channel("weibo").whoami(acc)
            print(f"ok={out['ok']} uid={out['uid'] or '—'} {out['why']}")
            return 0 if out["ok"] else 1

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
