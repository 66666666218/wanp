# -*- coding: utf-8 -*-
"""抓各号在平台侧的**真实昵称**,写回 accounts.nickname。

为什么需要:label(zh1 / 贴吧主号)是我们自己起的档案名,用户打开 App
看到的是昵称。沟通与告警都用昵称才对得上人(2026-11-09 用户要求)。

三条取法(按平台特性,轻到重):
  zhihu —— /api/v4/me,纯 HTTP + cookie,最快最稳
  weibo —— 浏览器会话内发起 profile/info 请求(带 cookie+xsrf),
           非浏览器请求会被 432 挡
  tieba —— 浏览器打开首页读 DOM(BDUSS 单 cookie 打 API 返回 null)

用法:
    python tools/fetch_nicknames.py            # 抓全部并写库
    python tools/fetch_nicknames.py --dry      # 只看不写
"""
from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select                       # noqa: E402

from app.adapters.base import get_adapter           # noqa: E402
from app.db.database import get_session_factory     # noqa: E402
from app.db.models import Account                   # noqa: E402
from app.infra.browser import open_session          # noqa: E402
from app.infra.credentials import credential_of     # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def zhihu_nickname(acc: Account) -> str:
    """知乎:/api/v4/me 直取。cookie 失效会抛,交给上层兜。"""
    ck = get_adapter("zhihu")._cookie(acc)
    req = urllib.request.Request("https://www.zhihu.com/api/v4/me",
                                 headers={"User-Agent": UA, "Cookie": ck})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    return (d.get("name") or "").strip()


def weibo_nickname(acc: Account) -> str:
    """微博:会话内 APIRequestContext 请求(沿用浏览器 cookie 与头)。"""
    uid = acc.platform_uid or ""
    with open_session(acc, platform="weibo") as s:
        s.goto("https://weibo.com/")
        s.human_pause(2.0, 3.0)
        try:
            resp = s.page.context.request.get(
                f"https://weibo.com/ajax/profile/info?uid={uid}",
                headers={"Referer": "https://weibo.com/", "X-Requested-With":
                         "XMLHttpRequest", "Accept": "application/json"})
            d = resp.json()
            name = ((d.get("data") or {}).get("user") or {}).get("screen_name")
            if name:
                return str(name).strip()
        except Exception:                     # noqa: BLE001
            pass
        # 兜底:从个人页 DOM 取
        s.goto(f"https://weibo.com/u/{uid}")
        s.human_pause(2.5, 4.0)
        return (s.page.evaluate("""() => {
          const e = document.querySelector('h1, .ProfileHeader_name, '
            + 'a[usercard]');
          return e ? (e.textContent || '').trim().slice(0, 30) : '';
        }""") or "").strip()


def tieba_nickname(acc: Account) -> str:
    """贴吧:会话内请求 json_userinfo(**浏览器带全套 cookie**)。

    ⚠️ 踩坑记录(2026-11-09):
    1) 用 urllib 只带 BDUSS 打这个接口一律返回 `null`(缺 STOKEN/BAIDUID
       等配套 cookie);浏览器会话内请求能拿到完整用户对象。
    2) **别从 DOM 抓**——首页 `a[href*="/home/main"]` 命中的是导航项
       「我的」,会把昵称抓成"我的"(已实证)。
    3) 广州隧道会间歇性 TLS 断连(Page.goto 最明显),所以这里**不导航**,
       直接会话内发 API 请求,失败重试一次。
    正确字段:`data.show_nickname`(展示昵称,兜底 `data.user_name_show`)。
    """
    for _ in range(2):
        try:
            with open_session(acc, platform="tieba") as s:
                resp = s.page.context.request.get(
                    "https://tieba.baidu.com/f/user/json_userinfo",
                    headers={"Referer": "https://tieba.baidu.com/",
                             "X-Requested-With": "XMLHttpRequest"})
                data = (resp.json() or {}).get("data") or {}
                for k in ("show_nickname", "user_name_show", "user_name_weak"):
                    v = (data.get(k) or "").strip()
                    if v:
                        return v
        except Exception:                     # noqa: BLE001
            continue
    return ""


_FETCHERS = {"zhihu": zhihu_nickname, "weibo": weibo_nickname,
             "tieba": tieba_nickname}


def main() -> int:
    dry = "--dry" in sys.argv
    with get_session_factory()() as db:
        accs = db.scalars(select(Account).order_by(Account.id)).all()
        for acc in accs:
            fn = _FETCHERS.get(acc.platform)
            if fn is None:
                print(f"#{acc.id} {acc.label}: 平台 {acc.platform} 无取法,跳过")
                continue
            try:
                name = fn(acc)
            except Exception as exc:          # noqa: BLE001
                print(f"#{acc.id} {acc.label}: 取昵称失败 "
                      f"{type(exc).__name__}: {str(exc)[:80]}")
                continue
            old = acc.nickname or ""
            if not name:
                print(f"#{acc.id} {acc.label}: 没取到(登录态或选择器问题),保持 {old!r}")
                continue
            if not dry:
                acc.nickname = name
                db.add(acc)
                db.commit()
            flag = "写入" if not dry else "dry"
            print(f"#{acc.id} {acc.label}: {old!r} → {name!r} [{flag}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
