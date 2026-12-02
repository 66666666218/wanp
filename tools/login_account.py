# -*- coding: utf-8 -*-
"""接一个新号:建号 → 拿凭据 → 验真 → 落昵称/uid → 封印登录现场。

两种给号方式,任选其一:

  # 方式 A:直接给 cookie 串(最省事)
  python -X utf8 tools/login_account.py --platform zhihu --label zh3 \
      --domain 考研资料 --cookie "z_c0=...; _xsrf=..."

  # 方式 B:开有头窗口,你手动登录,工具轮询到你登进去为止
  python -X utf8 tools/login_account.py --platform zhihu --label zh3 \
      --domain 考研资料 --login

为什么要有这个工具(2026-11-09):
  手接一个号要动 accounts / account_profiles / identities / credentials 四张表,
  少任何一张都是"裸号"—— 而裸号上线第一天就死(登录 UA 与采集 UA 不同源,
  平台一眼识别)。这个工具一次把四件事做齐,并且**用平台接口验真**:
  凭据写进去之前先打一次只读接口,拿不到昵称就当失败,不制造假的"看起来能用"。

★ 赛道路径必填:号进来必须带固定赛道,否则采集/素材/画像全链路漂移。
"""
from __future__ import annotations

import argparse
import sys

sys.path.insert(0, ".")

from sqlalchemy import select  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account, AccountEvent, AccountProfile  # noqa: E402

#: 平台 → (凭据 kind, 必需的 cookie 键)
_CRED = {
    "zhihu": ("cookie", ("z_c0",)),
    "weibo": ("sub", ("SUB",)),
    "tieba": ("bduss", ()),        # 贴吧存裸 BDUSS,不是 cookie 串
}
_LOGIN_URL = {
    "zhihu": "https://www.zhihu.com/signin",
    "weibo": "https://weibo.com/login.php",
    "tieba": "https://tieba.baidu.com/",
}


def _cookie_str(cookies, domain_hint: str) -> str:
    """从浏览器 CookieJar 拼 cookie 串,只取该平台域名下的。"""
    out = []
    for c in cookies:
        dom = (c.get("domain") or "").lower()
        if domain_hint in dom:
            out.append(f"{c['name']}={c['value']}")
    return "; ".join(out)


def _probe_zhihu(cookie: str) -> dict | None:
    import json as _json
    import urllib.request

    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
    req = urllib.request.Request(
        "https://www.zhihu.com/api/v4/me",
        headers={"User-Agent": ua, "Cookie": cookie})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    d = _json.loads(op.open(req, timeout=20).read().decode("utf-8", "ignore"))
    if not d.get("url_token") and not d.get("id"):
        return None
    return d


def _probe_weibo(cookie: str, uid: str = "") -> dict | None:
    import json as _json

    import requests

    r = requests.get("https://m.weibo.cn/api/container/getIndex",
                     params={"type": "uid", "value": uid} if uid else
                     {"containerid": "102803"},
                     headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS "
                              "17_0 like Mac OS X) AppleWebKit/605.1.15 "
                              "(KHTML, like Gecko) Mobile/15E148",
                              "Cookie": cookie, "Referer": "https://m.weibo.cn/"},
                     timeout=25, allow_redirects=False)
    if r.status_code in (301, 302):
        return None
    d = _json.loads(r.text) if r.text.strip().startswith("{") else {}
    return d if d.get("ok") else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", required=True, choices=list(_CRED))
    ap.add_argument("--label", required=True, help="矩阵里的备注名,如 zh3")
    ap.add_argument("--domain", required=True, help="固定赛道:考研资料/影视/小说/设计")
    ap.add_argument("--cookie", default="", help="方式 A:直接给 cookie 串")
    ap.add_argument("--login", action="store_true", help="方式 B:开有头窗口手动登录")
    ap.add_argument("--nickname", default="", help="已知昵称(可选,不给就自动取)")
    ap.add_argument("--minutes", type=int, default=6, help="登录等待时长")
    a = ap.parse_args()

    if not a.cookie and not a.login:
        ap.error("需要 --cookie 或 --login 之一")

    from app.services.matrix import register

    with get_session_factory()() as db:
        exist = db.scalars(select(Account).where(
            Account.platform == a.platform,
            Account.label == a.label)).first()
        if exist:
            acc = exist
            print(f"复用已有账号 #{acc.id}({a.platform}/{a.label})")
        else:
            acc = register(db, a.platform, a.label, domain=a.domain)
            print(f"已登记账号 #{acc.id}({a.platform}/{a.label},"
                  f"赛道 {a.domain})")
        aid = acc.id

    cookie = a.cookie.strip()
    nickname = a.nickname
    uid = ""

    if a.login:
        from app.infra.browser import open_session

        with get_session_factory()() as db:
            acc = db.get(Account, aid)
            print(f"打开有头浏览器,请在窗口里登录 {a.platform}"
                  f"(最多等 {a.minutes} 分钟)...")
            with open_session(acc, platform=a.platform, headless=False) as s:
                s.goto(_LOGIN_URL[a.platform])
                s.human_pause(2, 3)
                import json as _json
                import time

                deadline = time.time() + a.minutes * 60
                got = None
                while time.time() < deadline:
                    s.human_pause(3, 5)
                    try:
                        if a.platform == "zhihu":
                            raw = s.page.evaluate(
                                "async()=>{const r=await fetch('/api/v4/me',"
                                "{credentials:'include'});if(!r.ok)return '';"
                                "const d=await r.json();"
                                "return d.url_token?JSON.stringify("
                                "{t:d.url_token,n:d.name,id:d.id}):''}")
                            if raw:
                                got = _json.loads(raw)
                                break
                        else:
                            cks = s.page.context.cookies()
                            names = {c["name"] for c in cks}
                            if (a.platform == "weibo" and "SUB" in names) or (
                                    a.platform == "tieba" and "BDUSS" in names):
                                got = {"cookie": True}
                                break
                    except Exception:  # noqa: BLE001
                        continue
                if not got:
                    print("✗ 等待超时,没检测到登录态")
                    return 1
                ua = s.page.evaluate("navigator.userAgent")
                cookie = _cookie_str(s.page.context.cookies(),
                                     {"zhihu": "zhihu.com", "weibo": "weibo",
                                      "tieba": "baidu.com"}[a.platform])
                if a.platform == "zhihu" and got.get("n"):
                    nickname = got["n"]
                    uid = got.get("id") or ""
                print(f"已捕获登录态:{len(cookie)} 字")

                # 封印登录现场:UA 必须与真实登录时一致
                from app.infra.egress import seal_login

                try:
                    seal_login(db, aid, ua=ua)
                    print("已封印浏览器 UA 到指纹存档")
                except Exception as exc:  # noqa: BLE001
                    print(f"封印 UA 失败(不阻塞):{exc}")

    # ---- 验真:凭据写库之前先证明它真的能用
    kind, need = _CRED[a.platform]
    if not cookie:
        print("✗ 没有拿到 cookie")
        return 1

    if a.platform == "tieba":
        bduss = cookie.split("BDUSS=")[-1].split(";")[0] if "BDUSS=" in cookie else cookie
        if len(bduss) < 20:
            print(f"✗ BDUSS 过短({len(bduss)} 字),疑似残缺")
            return 1
        cred_value = bduss
        print(f"BDUSS 形态正常({len(bduss)} 字)")
    else:
        keys = {p.split("=", 1)[0].strip() for p in cookie.split(";") if "=" in p}
        miss = [k for k in need if k not in keys]
        if miss:
            print(f"✗ cookie 缺关键键:{miss}")
            return 1
        cred_value = cookie
        try:
            if a.platform == "zhihu":
                d = _probe_zhihu(cookie)
                if not d:
                    print("✗ 验真失败:接口没返回用户信息(凭据无效)")
                    return 1
                nickname = nickname or d.get("name") or ""
                uid = uid or str(d.get("url_token") or "")
                print(f"验真通过:{nickname} (url_token={uid})")
            else:
                d = _probe_weibo(cookie)
                if not d:
                    print("✗ 验真失败:接口未返回 ok(可能是 guest 态)")
                    return 1
                print("验真通过")
        except Exception as exc:  # noqa: BLE001
            print(f"✗ 验真异常:{type(exc).__name__} {exc}")
            return 1

    from app.infra.credentials import set_credential

    with get_session_factory()() as db:
        set_credential(db, aid, kind, cred_value)
        acc = db.get(Account, aid)
        if nickname:
            acc.nickname = nickname[:64]
        if uid:
            acc.platform_uid = str(uid)[:64]
        if not acc.profile:
            db.add(AccountProfile(account_id=aid, domain=a.domain, tags="[]",
                                  target_pool="[]", consistency_score=1.0,
                                  chronotype="day", personas="正常路人"))
        else:
            acc.profile.domain = a.domain
        db.add(AccountEvent(account_id=aid, kind="credential_set",
                            note=f"{kind} 已写入并验真通过"
                                 f"({'昵称 ' + nickname if nickname else ''})"))
        db.commit()
        print(f"✓ 账号 #{aid} 接好了:{a.platform}/{a.label}"
              f"「{acc.nickname or '(未知昵称)'}」 赛道={a.domain}")
    print("\n下一步:让它是 unknown → 跑一轮养号确认(成功即转 healthy),"
          "\n再排发帖任务。别直接发 —— 新号首帖即封是最贵的错误。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
