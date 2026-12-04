# -*- coding: utf-8 -*-
"""CSRF 头矩阵探测(零副作用:内容留空)。

probe3 发现会话 jar 里其实有**两套** CSRF 令牌:
    XSRF-TOKEN   = 9b2384                              (6 字, 残缺/占位)
    X-CSRF-TOKEN = CK-YcoI-CaEoCoF-…=                   (52 字, 形如真令牌)
而库里 cookie 串里那份是 24 字 `Se2H0VX…`(m.weibo.cn 那套)。

微博 PC 端实际发的头名很可能是 `X-CSRF-TOKEN`(而不是移动端的
`X-XSRF-TOKEN`)—— 发布当初能用 24 字值成功,是因为那一刻它与服务端一致;
现在已漂移,于是「invalid csrf token」。

所以要做的是**头名 × 令牌值**的矩阵,而不是继续猜:
    头名 ∈ {X-XSRF-TOKEN, X-CSRF-TOKEN}
    值   ∈ {库24字, jar XSRF 6字, jar X-CSRF 52字}
判据:命中「评论内容不能为空 / 内容不能为空」= CSRF 通过(业务校验才轮到),
      `invalid csrf token` = 这组不对。两组都要测,不能只看评论通过就收工。
"""
from __future__ import annotations

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.credentials import credential_of
from app.infra.http import request_via, session_for

TID = "5363634697930875"
ENDPOINTS = (
    ("评论", "https://weibo.com/ajax/comments/create",
     {"id": TID, "comment": "", "is_repost": "0"}),
    ("发布", "https://weibo.com/ajax/statuses/update",
     {"content": "", "visible": "0", "share_id": "", "vote": "", "media": ""}),
)


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)
        ck = credential_of(acc, "sub")
        from app.adapters.weibo import WeiboAdapter

        a = WeiboAdapter()
        ctx = a.ctx(acc, mobile=False, xhr=True)
        s = session_for(ctx, ck)
        request_via(ctx, "GET", "https://weibo.com/", cookie=ck,
                    headers={"Referer": "https://weibo.com/"})
        jar = s.cookies.get_dict()

        tokens = {
            "库24字": a._xsrf(ck),
            "jar_XSRF": jar.get("XSRF-TOKEN", ""),
            "jar_CSRF": jar.get("X-CSRF-TOKEN", ""),
        }
        for k, v in tokens.items():
            print(f"[令牌] {k:9} = {v[:26]}{'…' if len(v) > 26 else ''} ({len(v)} 字)")

        for hname in ("X-CSRF-TOKEN", "X-XSRF-TOKEN"):
            for tname, tok in tokens.items():
                if not tok:
                    continue
                for label, url, form in ENDPOINTS:
                    try:
                        r = request_via(ctx, "POST", url, cookie=ck, data=form,
                                        headers={hname: tok,
                                                 "Referer": "https://weibo.com/"})
                        try:
                            j = r.json()
                        except Exception:  # noqa: BLE001
                            print(f"[{hname:12}|{tname:9}|{label}] HTTP {r.status_code} "
                                  f"非JSON {str(r.text)[:60]}")
                            continue
                        msg = str(j.get("msg") or j.get("message") or "")
                        mark = "✓" if ("不能为空" in msg or "内容为空" in msg) else " "
                        print(f"{mark}[{hname:12}|{tname:9}|{label}] HTTP {r.status_code} "
                              f"ok={j.get('ok')} errno={j.get('errno')} msg={msg[:36]}")
                    except Exception as exc:  # noqa: BLE001
                        print(f"[{hname:12}|{tname:9}|{label}] 异常:{str(exc)[:70]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
