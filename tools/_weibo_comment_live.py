# -*- coding: utf-8 -*-
"""评论链路真发验证 —— **只发一条**(顶帖本来就是发一条,别发两条)。

靶子:2026-11-10 09:20 自己发的试水帖 tid=5363634697930875。
发完立刻用只读接口读回评论列表,确认平台侧真的存在这条 —— 不看返回值
自证,因为 `ok=1` 只代表平台收下了请求,不代表评论活着。
"""
from __future__ import annotations

from app.db.database import get_session_factory
from app.db.models import Account
from app.services.publisher import BUMP_POOL
from app.infra.credentials import credential_of

TID = "5363634697930875"


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)
        print(f"[账号] #{acc.id} {acc.nickname} state={acc.state} "
              f"cookie {len(credential_of(acc, 'sub'))} 字")

        from app.adapters.weibo import WeiboAdapter
        from app.infra.http import request_via

        a = WeiboAdapter()
        text = BUMP_POOL[0]
        print(f"[发评论] tid={TID} text={text!r}")
        res = a.comment(acc, TID, text)
        print(f"[结果] ok={res.ok} tid={res.tid!r} url={res.url!r} "
              f"error={res.error!r} needs_human={res.needs_human}")

        # 只读回验:平台侧的评论列表里有没有这句话
        ctx = a.ctx(acc, mobile=True, xhr=True)
        try:
            r = request_via(ctx, "GET", "https://m.weibo.cn/comments/hotflow",
                            cookie=a._cookie(acc),
                            params={"id": TID, "mid": TID, "max_id_type": "0"},
                            headers={"MWeibo-Pwa": "1", "Referer": f"https://m.weibo.cn/detail/{TID}"})
            j = r.json() or {}
            hit = text in str(j)
            n = len(((j.get("data") or {}).get("data")) or [])
            print(f"[回验] HTTP {r.status_code} ok={j.get('ok')} 本页评论 {n} 条 "
                  f"→ 命中我这条:{'是' if hit else '否'}")
            if not hit and n:
                for c in ((j.get("data") or {}).get("data") or [])[:3]:
                    print("    ", str(c.get("text"))[:60], "|", (c.get("user") or {}).get("screen_name"))
        except Exception as exc:  # noqa: BLE001
            print(f"[回验] 失败(不影响发帖结论):{str(exc)[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
