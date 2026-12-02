# -*- coding: utf-8 -*-
"""微博评论接口探测(**零副作用**:内容留空,不会真的发出评论)。

背景:2026-11-10 12:22 Auto-Bump 报 `请求非法(errno=100006)` —— 与发布
失败时一模一样的码。发布那条路已经证明 100006 的真因是**打错域/打错接口**
(m.weibo.cn 认不出 weibo.com 的会话),不是登录、不是限流。评论走的是
同一个 `m.weibo.cn/api/comments/create`,所以八成同病。

判据设计(关键):空内容时
  - 接口**存在且已通过鉴权** → 平台回"评论内容为空/不能为空"这类业务错误
  - 接口**不对/域不对** → 回 100006(或 ok=0 + 空 msg)
两者是完全不同的码,不需要真发一条评论就能区分。**先只读,确认了再动手。**
"""
from __future__ import annotations

import sys

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.credentials import credential_of
from app.infra.http import request_via

TID = "5363634697930875"   # 2026-11-10 09:20 试水帖,自己发的,拿来当靶子

CANDIDATES = [
    # (说明, URL, 表单, 是否移动域)
    ("PC ajax/comments/create(id+comment)",
     "https://weibo.com/ajax/comments/create",
     {"id": TID, "comment": "", "is_repost": "0", "is_comment": "0"}, False),
    ("PC ajax/comments/create(id+content)",
     "https://weibo.com/ajax/comments/create",
     {"id": TID, "content": "", "is_repost": "0"}, False),
    ("PC ajax/statuses/comment",
     "https://weibo.com/ajax/statuses/comment",
     {"id": TID, "comment": ""}, False),
    ("旧移动 comments/create(现状)",
     "https://m.weibo.cn/api/comments/create",
     {"id": TID, "mid": TID, "content": "", "is_repost": "0"}, True),
]


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)
        ck = credential_of(acc, "sub")
        print(f"[账号] #{acc.id} {acc.nickname} state={acc.state} cookie {len(ck)} 字")
        if not ck:
            print("✗ 没有 cookie")
            return 2

        from app.adapters.weibo import WeiboAdapter

        a = WeiboAdapter()
        xsrf = a._xsrf(ck)
        print(f"[XSRF] {xsrf[:16]}…({len(xsrf)} 字)\n")

        for desc, url, form, mobile in CANDIDATES:
            ctx = a.ctx(acc, mobile=mobile, xhr=True)
            ref = "https://weibo.com/" if not mobile else f"https://m.weibo.cn/{TID}"
            try:
                r = request_via(ctx, "POST", url, cookie=ck, data=form, headers={
                    "MWeibo-Pwa": "1", "X-XSRF-TOKEN": xsrf, "Referer": ref,
                })
                code = int(getattr(r, "status_code", 0) or 0)
                try:
                    j = r.json()
                except Exception:  # noqa: BLE001
                    print(f"[{desc}] HTTP {code} 非 JSON:{str(r.text)[:120]}")
                    continue
                print(f"[{desc}] HTTP {code} ok={j.get('ok')} "
                      f"errno={j.get('errno') or j.get('retcode')} "
                      f"msg={str(j.get('msg') or j.get('message'))[:60]}")
                d = j.get("data")
                if isinstance(d, dict):
                    print(f"    data keys={list(d)[:8]}")
            except Exception as exc:  # noqa: BLE001
                print(f"[{desc}] 异常:{type(exc).__name__}: {str(exc)[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
