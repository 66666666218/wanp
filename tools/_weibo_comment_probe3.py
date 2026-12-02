# -*- coding: utf-8 -*-
"""确认「会话 jar 里的 XSRF」是唯一正确来源,并顺带验发布端点(仍零副作用)。

probe2 结论:
  - 库里的 24 字 XSRF        → PC 评论接口回 `invalid csrf token`(403)
  - 会话 jar 里的 XSRF       → 回 `参数错误:评论内容不能为空！`(400)= 鉴权通过
所以**不是接口错,是令牌来源错**。而且这同时意味着:发布接口现在也会被同一
个旧令牌拦下(库值已漂移),只是队列里没任务、还没暴露。

本轮要确认三件事:
  1. jar 里到底有几个 XSRF-TOKEN、各自属于哪个域(别用错域的那个)
  2. 用 jar 值打发布端点(空 content)→ 若回"内容不能为空"类业务错,说明发布
     也认这个令牌,修一行 header 就能把两条路一起救活
  3. jar 值能不能被"重新读一次"稳定拿到(修复要可重复,不能靠运气)
"""
from __future__ import annotations

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.credentials import credential_of
from app.infra.http import request_via, session_for

TID = "5363634697930875"


def dump_jar(s) -> list[tuple[str, str, str]]:
    """列出 jar 里所有 XSRF-TOKEN:(domain, path, value)。"""
    out = []
    try:
        for c in s.cookies:
            if getattr(c, "name", "") == "XSRF-TOKEN":
                out.append((getattr(c, "domain", "?"),
                            getattr(c, "path", "?"),
                            getattr(c, "value", "")))
    except Exception as exc:  # noqa: BLE001
        print(f"  遍历 jar 失败:{exc}")
    return out


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)
        ck = credential_of(acc, "sub")
        from app.adapters.weibo import WeiboAdapter

        a = WeiboAdapter()
        print(f"[库] XSRF = {a._xsrf(ck)}  ({len(a._xsrf(ck))} 字)")

        ctx = a.ctx(acc, mobile=False, xhr=True)
        s = session_for(ctx, ck)
        request_via(ctx, "GET", "https://weibo.com/", cookie=ck,
                    headers={"Referer": "https://weibo.com/"})

        entries = dump_jar(s)
        print(f"[jar] 共 {len(entries)} 个 XSRF-TOKEN:")
        for dom, path, val in entries:
            print(f"    domain={dom:22} path={path:10} value={val} ({len(val)} 字)")

        # 有值的候选:优先取 weibo.com 顶层(浏览器就是拿这个当前端 CSRF 头)
        cands = [v for d, p, v in entries if v]
        cands = sorted(set(cands), key=len, reverse=True)
        print(f"[候选] {[c[:12] + '…' for c in cands]}")

        for i, tok in enumerate(cands, 1):
            for label, url, form in (
                ("评论", "https://weibo.com/ajax/comments/create",
                 {"id": TID, "comment": "", "is_repost": "0"}),
                ("发布", "https://weibo.com/ajax/statuses/update",
                 {"content": "", "visible": "0", "share_id": "", "vote": "", "media": ""}),
            ):
                try:
                    r = request_via(ctx, "POST", url, cookie=ck, data=form,
                                    headers={"X-XSRF-TOKEN": tok,
                                             "Referer": "https://weibo.com/"})
                    j = r.json() if r.status_code < 500 else {}
                    print(f"[tok{i}] {label} HTTP {r.status_code} "
                          f"ok={j.get('ok')} msg={str(j.get('msg') or j.get('message') or '')[:40]} "
                          f"{'' if r.status_code < 500 else str(r.text)[:60]}")
                except Exception as exc:  # noqa: BLE001
                    print(f"[tok{i}] {label} 异常:{str(exc)[:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
