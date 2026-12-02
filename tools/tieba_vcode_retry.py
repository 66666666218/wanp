# -*- coding: utf-8 -*-
"""★ 发帖报文变体实验：`224011` 是不是"缺字段"引起的。

## 为什么要试这个
`AddPost`（回帖，已打通）的真机报文里有两条我们**发帖时没发**的字段：
  - `16: vcodeTag = "12"`  验证码版本位
  - `18: newVcode = "1"`   新版验证码开关
而 `build_add_thread()` 只发了 1/4/6/19/26/27/29/38/41。同一个账号、
同一个服务端，回帖能过、发帖被要验证码 —— 除了"发帖风险更高"，
还有一种更便宜的解释：**发帖报文缺了真机必带的字段**，服务端把
"不像真机"判成需要人机验证。

## 怎么判
只发一次，看 errno。`0 + tid` = 通了（那 224011 就跟滑块无关）；
仍 `224011` = 字段不是原因，得回去处理验证码。

## 纪律
- 只发**纯文字**到**个人吧**，不留垃圾；
- 一次实验一次请求，不刷（刷 = 自己在攒风险分）。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()


def _build(client, *, fid: int, kw: str, title: str, content: str,
           tbs: str, stoken: str = "", extra: str = "") -> bytes:
    from tools.tieba_publish import (_common, _f_msg, _f_str)

    fields = [
        (16, _f_str(16, "12")),      # vcodeTag（真机固定 12，见 AddPost）
        (18, _f_str(18, "1")),       # newVcode
    ]
    body = b"".join([
        _f_msg(1, _common(client, tbs=tbs, stoken=stoken)),
        _f_str(4, tbs),
        _f_str(6, "0"),
        _f_str(19, content),
        _f_str(26, fid),
        _f_str(27, kw),
        _f_str(29, "0"),
        _f_str(38, title),
        _f_str(41, "1" if title else "0"),
    ])
    if extra == "vcode":
        body += b"".join(b for _, b in fields)
    return _f_msg(1, body)


async def _run(account_id: int, forum: str, title: str, content: str,
               extra: str) -> int:
    from tools.tieba_publish import (ADD_THREAD_CMD, ADD_THREAD_PATH,
                                     _decode_response, _load_account, _send)
    from vendor._compat import aiotieba_session

    bduss, stoken, proxy_url = _load_account(account_id)
    print(f"出口: {proxy_url or '（本机直连）'}  变体: {extra or '原报文'}")
    async with aiotieba_session(bduss, stoken, proxy_url=proxy_url) as client:
        await client._Client__init_tbs()
        tbs = client.account.tbs
        fid = await client.get_fid(forum)
        payload = _build(client, fid=fid, kw=forum, title=title,
                         content=content, tbs=tbs, stoken=stoken, extra=extra)
        print(f"报文 {len(payload)} 字节")
        body = await _send(client, ADD_THREAD_PATH, ADD_THREAD_CMD, payload)
    res = _decode_response(body)
    print("响应:", {k: v for k, v in res.items() if k != "raw_len"})
    if res.get("tid") and not res.get("errno"):
        print(f"\n✓ 通了！tid={res['tid']}  https://tieba.baidu.com/p/{res['tid']}")
        print("★ 结论：224011 与验证码无关，是报文缺字段（真机字段）。")
        return 0
    print("\n✗ 仍是同一道墙 ⇒ 字段不是原因，回去处理验证码。")
    return 5


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="发帖报文变体实验")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", required=True)
    ap.add_argument("--title", default="测试")
    ap.add_argument("--content", default="测试一下通道，请忽略。")
    ap.add_argument("--extra", default="vcode", choices=("none", "vcode"))
    args = ap.parse_args(argv)
    return asyncio.run(_run(args.account, args.forum, args.title,
                            args.content, "" if args.extra == "none" else "vcode"))


if __name__ == "__main__":
    raise SystemExit(main())
