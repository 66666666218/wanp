"""微博转发（repost）协议验证。

已有基建：`weibo.com/ajax/*` 的 form POST + jar 里的 X-XSRF-TOKEN（`_post_json`）。
真接口（网页端"转发"按钮）：
    POST https://weibo.com/ajax/statuses/repost
    form: id=<mid> & comment=<转发语> & is_repost=1 & is_comment=0

注意与评论的区别：评论走 `ajax/comments/create` + 字段 `comment`；
转发是 `ajax/statuses/repost`，且**必须带 is_repost=1**，否则会被当成
"评论并转发"里的纯评论。

用法：
    python tools/_reverse_weibo_repost.py --account 3 --mid 5365089228032163
    python tools/_reverse_weibo_repost.py --account 3 --mid 5365089228032163 --confirm
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=3)
    ap.add_argument("--mid", required=True)
    ap.add_argument("--text", default="转发测试")
    ap.add_argument("--confirm", action="store_true")
    args = ap.parse_args()

    from app.adapters.weibo import WeiboAdapter
    from app.db.database import get_session_factory
    from app.db.models import Account

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    if acc is None:
        print(f"账号 #{args.account} 不存在")
        return 1
    ad = WeiboAdapter()
    ck = ad._cookie(acc)
    if not ck:
        print("缺 SUB cookie")
        return 1
    xsrf = ad._xsrf(ck)
    print(f"账号 #{acc.id} {acc.nickname} | xsrf={'有' if xsrf else '无'}")
    form = {"id": args.mid, "comment": args.text,
            "is_repost": "1", "is_comment": "0"}
    print(f"报文 POST https://weibo.com/ajax/statuses/repost  form={form}")
    if not args.confirm:
        print("\n（未发送。加 --confirm 实发）")
        db.close()
        return 0

    ctx = ad.ctx(acc, mobile=False, xhr=True)
    data = ad._post_json(ctx, ck, xsrf, "https://weibo.com/ajax/statuses/repost",
                         form, referer=f"https://weibo.com/detail/{args.mid}")
    print("\n响应:", (str(data)[:400] if data is not None else "<None/异常>"))
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
