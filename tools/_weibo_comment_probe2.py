# -*- coding: utf-8 -*-
"""评论 403「invalid csrf token」二次诊断(仍然零副作用:内容留空)。

上一轮(probe1)结论:PC 域评论接口**存在**(回的是 csrf 错误而不是 404/100006),
但 `X-XSRF-TOKEN` 头被拒。两种可能:
  A. 头里用的是**库里那份旧 cookie** 里的 XSRF,而服务端在会话里已经轮换过
     (Set-Cookie 只进 jar,不回写库)→ 头与 jar 不配套
  B. PC 域要的不是 cookie 里那个 24 字 XSRF(可能是别的来源)

判据:把 **会话 jar 里实际的 XSRF** 读出来,和库里的比。
  - 不等 → A 成立,修法是"头取 jar 值"(而不是取库字符串)
  - 相等仍 403 → B,继续找真实来源
"""
from __future__ import annotations

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.credentials import credential_of
from app.infra.http import request_via, session_for

TID = "5363634697930875"


def _jar_xsrf(s) -> str:
    """从会话 cookie jar 里取 XSRF-TOKEN(可能有多个域,取第一个非空)。"""
    try:
        ck = s.cookies
        vals = []
        if hasattr(ck, "get_dict"):
            vals = [v for k, v in ck.get_dict().items() if k == "XSRF-TOKEN"]
        else:
            vals = [c.value for c in ck if getattr(c, "name", "") == "XSRF-TOKEN"]
        vals = [v for v in vals if v]
        return vals[0] if vals else ""
    except Exception as exc:  # noqa: BLE001
        print(f"    读 jar 失败:{exc}")
        return ""


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 5 if False else 3)
        ck = credential_of(acc, "sub")
        from app.adapters.weibo import WeiboAdapter

        a = WeiboAdapter()
        stored = a._xsrf(ck)
        print(f"[库] XSRF-TOKEN = {stored[:20]}…({len(stored)} 字)")

        ctx = a.ctx(acc, mobile=False, xhr=True)
        s = session_for(ctx, ck)
        jar_before = _jar_xsrf(s)
        print(f"[jar 初始] {jar_before[:20]}…({len(jar_before)} 字) "
              f"→ {'一致' if jar_before == stored else '★ 已漂移'}")

        # 访问一次首页:让服务端按需下发 Set-Cookie
        try:
            r0 = request_via(ctx, "GET", "https://weibo.com/",
                             cookie=ck, headers={"Referer": "https://weibo.com/"})
            print(f"[首页] HTTP {r0.status_code}")
        except Exception as exc:  # noqa: BLE001
            print(f"[首页] 异常:{str(exc)[:100]}")
        jar_after = _jar_xsrf(s)
        print(f"[jar 之后] {jar_after[:20]}…({len(jar_after)} 字)")

        for label, tok in (("库值", stored), ("jar 值", jar_after or jar_before)):
            if not tok:
                continue
            try:
                r = request_via(ctx, "POST", "https://weibo.com/ajax/comments/create",
                                cookie=ck,
                                data={"id": TID, "comment": "", "is_repost": "0"},
                                headers={"X-XSRF-TOKEN": tok,
                                         "Referer": f"https://weibo.com/at/weibo?uid="})
                j = r.json() if r.status_code == 200 else {}
                print(f"[{label}] HTTP {r.status_code} ok={j.get('ok')} "
                      f"msg={str(j.get('msg') or '')[:50]} "
                      f"body={'' if r.status_code==200 else str(r.text)[:80]}")
            except Exception as exc:  # noqa: BLE001
                print(f"[{label}] 异常:{str(exc)[:100]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
