# -*- coding: utf-8 -*-
"""受控实验：一次触发 + 一次解题，验证 field 13 的封装格式。

## 背景（2026-11-28）

已排除：stk 本身有效（pass:true + objc:jsAiCodeBack 实证）；字段号正确
（官方 proto 13=vcode/14=vcode_md5/15=vcode_type）；会话同源（同一 Client
触发+重发仍 errno=5）；dx 像素串已证伪。剩下唯一未实证的是**封装格式**：
真机原生层收到 `objc:jsAiCodeBack({"pass":true,"v":"1","stk":"..."})`
后，交给 AddPost.vcode 的究竟是裸 stk 还是整个 tokenInfo。

## 纪律

- 一次触发 + 一次拖动；重发最多 3 发（固定变体，不临时加码）。
- 必须显式 `--confirm`；每个变体之间停 3s。
- 成功立刻停，不再试后续变体。全部落盘 `data/reply_vcode_variants_*.json`。

用法:
    python -m tools._reply_vcode_variants --account 4 --tid 11235719941 \
        --content "..." --confirm
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

from tools._reply_closed_loop import _solve_in_browser  # noqa: E402
from tools.tieba_publish import (  # noqa: E402
    ADD_POST_CMD, ADD_POST_PATH, _decode_response, _load_account, _send,
    build_add_post,
)


def _variants(stk: str, v: str) -> list[dict]:
    """候选封装。裸 stk 已证伪，这里只列未试过的三种。"""
    token = json.dumps({"pass": True, "v": v, "stk": stk},
                       separators=(",", ":"))
    return [
        {"name": "full_token_json", "vcode": token, "vtype": "6",
         "why": "原生层可能把 objc 回调的整个 tokenInfo 当 vcode 交回"},
        {"name": "stk_pipe_v", "vcode": f"{stk}|{v}", "vtype": "6",
         "why": "百度 AFD jt 常见 payload|len|md5 拼接形态"},
        {"name": "stk_with_v1", "vcode": stk, "vtype": v,
         "why": "tokenInfo.v 可能才是 vcode_type，而非 PostAntiInfo 的 6"},
    ]


async def _run(bduss: str, stoken: str, proxy: str, *,
               account_id: int, tid: int, content: str) -> dict:
    from vendor._compat import aiotieba_session, aiotieba_ua

    out: dict = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "account": account_id, "tid": tid, "content": content,
                 "variants": []}
    async with aiotieba_session(bduss, stoken, proxy_url=proxy) as client:
        aiotieba_ua(client)
        await client._Client__init_tbs()
        tbs = client.account.tbs
        posts = await client.get_posts(tid, rn=2)
        fid = getattr(posts.forum, "fid", 0)
        kw = getattr(posts.forum, "fname", "") or ""
        if not tbs or not fid:
            raise RuntimeError(f"拿不到 tbs/fid (tbs={tbs!r} fid={fid})")

        def _payload(vcode: str = "", md5: str = "", vtype: str = "") -> bytes:
            return build_add_post(client, fid=fid, kw=kw, tid=tid,
                                  content=content, tbs=tbs, stoken=stoken,
                                  vcode=vcode, vcode_md5=md5, vcode_type=vtype)

        raw = await _send(client, ADD_POST_PATH, ADD_POST_CMD, _payload())
        out["trigger"] = _decode_response(raw)
        v = out["trigger"].get("vcode") or {}
        print(f"① 触发 errno={out['trigger'].get('errno')} "
              f"md5={v.get('vcode_md5', '')[:14]}…")
        if not v.get("pic_url"):
            out["note"] = "没有票据，停手"
            return out

        tok = await asyncio.to_thread(_solve_in_browser, account_id, v["pic_url"])
        stk = tok.get("stk") or ""
        vval = str(tok.get("v") or "1")
        out["captcha"] = {k: val for k, val in tok.items() if k != "urls"}
        print(f"② 解题 pass={tok.get('pass')} stk={stk[:20]}… v={vval}")
        if not stk:
            out["note"] = "没拿到 stk，停手"
            return out

        for i, spec in enumerate(_variants(stk, vval)):
            await asyncio.sleep(3)
            raw2 = await _send(client, ADD_POST_PATH, ADD_POST_CMD,
                               _payload(spec["vcode"], v["vcode_md5"], spec["vtype"]))
            res = _decode_response(raw2)
            rec = {"name": spec["name"], "why": spec["why"],
                   "vcode_head": spec["vcode"][:36], "vtype": spec["vtype"],
                   "errno": res.get("errno"), "pid": res.get("pid"),
                   "errmsg": res.get("errmsg")}
            out["variants"].append(rec)
            print(f"③.{i+1} {spec['name']}: errno={res.get('errno')} "
                  f"pid={res.get('pid')} {res.get('errmsg', '')}")
            if res.get("pid") and not res.get("errno"):
                out["ok"] = True
                out["winner"] = spec["name"]
                break
        return out


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="field13 封装格式受控实验")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", type=int, required=True)
    ap.add_argument("--content", required=True)
    ap.add_argument("--confirm", action="store_true", help="显式放行写请求")
    args = ap.parse_args(argv)
    if not args.confirm:
        print("✗ 这是会发真实写请求的实验，必须显式 --confirm")
        return 3

    bduss, stoken, proxy = _load_account(args.account)
    out = asyncio.run(_run(bduss, stoken, proxy, account_id=args.account,
                           tid=args.tid, content=args.content))
    path = ROOT / "data" / f"reply_vcode_variants_{time.strftime('%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"④ 落盘 {path}")
    return 0 if out.get("ok") else 5


if __name__ == "__main__":
    raise SystemExit(_main())
