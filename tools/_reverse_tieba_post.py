# -*- coding: utf-8 -*-
"""贴吧 309731（回帖）字段号逆向验证 —— 只发一条，发在**我们自己的帖子**上。

## 逆向来源（可直接复核）
`Dilettante258/tieba.js` @db48716 `src/api/post.ts:276` + `src/generated/
AddPostReqIdl.ts`。它是**在跑的实现**，proto 由 `tbclient.protobuf` 生成的
TS 代码，字段号写死在 `writer.uint32(...)` 里，可逐字节核对。

## 逆向出的 AddPostReqIdl.DataReq 真实字段表
| 号 | 字段 | 号 | 字段 |
|---|---|---|---|
| 1  | common(msg) | 30 | kw |
| 6  | anonymous   | 31 | isBarrage |
| 7  | canNoForum  | 32 | barrageTime |
| 8  | isFeedback  | 44 | **fromFourmId** |
| 9  | takephotoNum| 45 | **tid** |
| 10 | entranceType| 51 | isAd |
| 16 | vcodeTag    | 55 | postFrom |
| 18 | newVcode    | 58 | nameShow |
| 19 | content     | 60 | isPictxt |
| 26 | fid         | 64 | showCustomFigure(varint) |
| 28 | vFid        | 67 | isShowBless(varint) |
| 29 | vFname      |    | |

## 我们错在哪（这解释 errno=300000）
`tools/tieba_publish.build_add_post` 现在发的是 `tid=16 / kw=27`：
- **16 是 `vcodeTag`**（App 端固定发 "12"）→ tid 被塞进了验证码版本位
- **27 根本不是 DataReq 的字段** → kw 落空
- **真正的 tid 在 45，且 `fromFourmId=44` 从来没发过** → 服务端拿不到
  "回哪个帖"，只能回 300000

所以此前"tid 放 16/17 都试过"注定失败：两个位置都不对，试多少次都是
同一个噪声。

## 判据
`errno` 消失（proto3 不编码 0）且拿到 `pid`。缺一不算通。

用法：
    # 先看报文（不发）
    env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 \
        tools/_reverse_tieba_post.py --account 4 --tid 11198522902
    # 真发（发在我们自己的帖子上，验证完可人工删）
    ... --confirm
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.tieba_publish import (  # noqa: E402
    ADD_POST_CMD, ADD_POST_PATH, _common, _decode_response, _f_int, _f_msg,
    _f_str, _load_account, _send, plain_text,
)

#: 真机 App 在 309731 上固定带的"非内容"字段（tieba.js 同款）
#: 少这几个服务端也能认，但带上才是真 App 的形态。
_APP_FIXED = [
    ("canNoForum", "7", "0"),
    ("isFeedback", "8", "0"),
    ("takephotoNum", "9", "0"),
    ("entranceType", "10", "0"),
    ("vcodeTag", "16", "12"),      # ★ 这里以前被我们当成 tid
    ("newVcode", "18", "1"),
    ("isBarrage", "31", "0"),
    ("postFrom", "55", "3"),
    ("isPictxt", "60", "0"),
]


def build_add_post_v2(client, *, fid: int, kw: str, tid: int,
                      content: str, tbs: str) -> bytes:
    """按逆向出的字段表重建 AddPostReqIdl（tid=45 / kw=30 / fromFourmId=44）。"""
    parts = [
        _f_msg(1, _common(client, tbs=tbs)),
        _f_str(6, "0"),                      # anonymous
    ]
    for _name, fno, val in _APP_FIXED:
        parts.append(_f_str(int(fno), val))
    parts += [
        _f_str(19, content),                 # content
        _f_str(26, fid),                     # fid（string）
        _f_str(30, kw),                      # kw   ★ 不是 27
        _f_str(44, fid),                     # fromFourmId ★ 以前完全没发
        _f_str(45, tid),                     # tid  ★ 不是 16/17
        _f_int(64, 0),                       # showCustomFigure
        _f_int(67, 0),                       # isShowBless
    ]
    return _f_msg(1, b"".join(parts))


async def _run(bduss: str, stoken: str, proxy_url: str, tid: int,
               content: str, send: bool) -> int:
    import aiotieba
    from vendor._compat import aiotieba_proxy

    async with aiotieba.Client(bduss, stoken,
                               proxy=aiotieba_proxy(proxy_url)) as client:
        await client._Client__init_tbs()
        tbs = client.account.tbs
        print(f"tbs = {tbs[:8]}… (len={len(tbs)})")
        if not tbs:
            print("✗ 拿不到 tbs（登录态可能已失效）")
            return 3

        posts = await client.get_posts(tid, rn=1)
        fid = int(getattr(posts.forum, "fid", 0) or 0)
        kw = getattr(posts.forum, "fname", "") or ""
        print(f"目标帖 tid={tid}  fid={fid}  kw={kw}")
        if not fid:
            print("✗ 反查不到所属吧")
            return 4

        payload = build_add_post_v2(client, fid=fid, kw=kw, tid=tid,
                                    content=content, tbs=tbs)
        print(f"payload = {len(payload)} 字节  hex[:64]={payload[:32].hex()}")
        if not send:
            print("（未 --confirm：只构造报文，没有发出）")
            return 0

        raw = await _send(client, ADD_POST_PATH, ADD_POST_CMD, payload)
        res = _decode_response(raw)
        print(f"响应 {len(raw)} 字节 → {res}")
        errno = res.get("errno", 0)
        pid = res.get("pid") or res.get("tid") or ""
        if not errno and pid:
            print(f"✓ 通了：pid={pid}  url=https://tieba.baidu.com/p/{tid}")
            return 0
        print(f"✗ 仍然失败：errno={errno} msg={res.get('errmsg', '')!r}")
        return 6


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=4)
    ap.add_argument("--tid", default="11198522902",
                    help="要回的帖子（默认发在我们自己的帖子上）")
    ap.add_argument("--content", default="补充一点，后面有新资料我会继续更新。")
    ap.add_argument("--confirm", action="store_true")
    a = ap.parse_args()

    content = plain_text(a.content)
    if not content:
        print("✗ 内容净化后为空")
        return 2
    bduss, stoken, proxy_url = _load_account(a.account)
    if not bduss:
        print("✗ 账号没有 bduss 凭据")
        return 2
    print(f"账号 #{a.account}  出口={'代理' if proxy_url else '本机'}  "
          f"content={content[:30]!r}")
    from vendor._compat import run_async

    return run_async(_run(bduss, stoken, proxy_url, int(a.tid), content,
                          a.confirm), timeout=180)


if __name__ == "__main__":
    sys.exit(main())
