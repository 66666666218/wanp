# -*- coding: utf-8 -*-
"""判别实验：在**解题的同一个浏览器上下文**里带完整 cookie 重发回帖。

## 为什么做这个（2026-11-28）

已排除 stk 无效、字段号、会话漂移、vcode 封装格式。现在只剩一个变量：
stk 验签可能绑定**浏览器侧累积的百度 cookie**（BAIDUID / STOKEN / PTOKEN /
st_data / seccaptcha 会话），而协议 client 只带 BDUSS + protobuf 里的 stoken。

如果浏览器带自己 cookie 发出的 AddPost 成功 ⇒ 根因是 cookie 隔离，下一步把
浏览器 cookie 注入协议出口即可；如果浏览器也失败 ⇒ cookie 不是根因，
stk 本身不是答案（docs §20 静态定案需要推翻）。

## 纪律

- 一次触发（协议）+ 一次拖动 + **一次**浏览器重发；不重试。
- 必须 `--confirm`。全量落盘 `data/reply_browser_resend_*.json`。

用法:
    python -m tools._reply_browser_resend --account 4 --tid 11235719941 \
        --content "..." --confirm
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

from tools.tieba_publish import (  # noqa: E402
    ADD_POST_CMD, _decode_response, _load_account,
    build_add_post as _build,
)
from vendor._compat import APP_UA as UA  # noqa: E402


async def _trigger(bduss: str, stoken: str, proxy: str, *, tid: int,
                   content: str) -> tuple[dict, dict]:
    from vendor._compat import aiotieba_session, aiotieba_ua

    async with aiotieba_session(bduss, stoken, proxy_url=proxy) as client:
        aiotieba_ua(client)
        await client._Client__init_tbs()
        tbs = client.account.tbs
        posts = await client.get_posts(tid, rn=2)
        fid = getattr(posts.forum, "fid", 0)
        kw = getattr(posts.forum, "fname", "") or ""
        from tools.tieba_publish import ADD_POST_PATH, _send
        raw = await _send(client, ADD_POST_PATH, ADD_POST_CMD,
                          _build(client, fid=fid, kw=kw, tid=tid,
                                 content=content, tbs=tbs, stoken=stoken))
        res = _decode_response(raw)
        return res, {"tbs": tbs, "fid": fid, "kw": kw}


def _browser_roundtrip(account_id: int, pic_url: str, *, bduss: str,
                       stoken: str, tid: int, content: str, tbs: str,
                       fid: int, kw: str, vcode_md5: str, vcode_type: str,
                       resend: bool) -> dict:
    """开浏览器解题；同一个 context 里可选再发一发 AddPost。"""
    from aiotieba.helper.crypto import APP_SALT, sign
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session
    from app.infra.tieba_slider import solve as solve_wall
    from tools._reply_closed_loop import _token_from_url
    from tools.tieba_capture_vcode import extract_stk_from_text
    from urllib.parse import urlencode

    db = get_session_factory()()
    acc = db.get(Account, account_id)
    out: dict = {"urls": [], "bodies": []}
    with open_session(acc, platform="tieba", headless=True) as s:
        page = s.page
        page.on("request", lambda req: out["urls"].append(req.url))

        def _on_response(resp) -> None:
            try:
                raw = resp.body()
                if raw:
                    out["bodies"].append(raw.decode("utf-8", "replace")[:8000])
            except Exception:  # noqa: BLE001
                pass

        page.on("response", _on_response)
        if not page.goto(pic_url):
            out["note"] = "票据页打不开"
            return out
        s.human_pause(1.2, 2.0)
        try:
            page.wait_for_selector("img, canvas", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        s.human_pause(0.8, 1.4)
        out["solve"] = solve_wall(page)
        s.human_pause(2.0, 3.0)
        for url in reversed(out["urls"]):
            tok = _token_from_url(url)
            if tok.get("stk"):
                out.update(tok)
                out["source"] = "objc_scheme"
                break
        if not out.get("stk"):
            for body in reversed(out["bodies"]):
                found = extract_stk_from_text(body)
                if found:
                    out.update({"stk": found, "source": "network_sniff"})
                    break
        if not out.get("stk") or not resend:
            out["note"] = "没 stk 或未放行" if not out.get("stk") else "只抓不重发"
            return out

        # 用真实 Account 造一个"只提供 account"的 client 壳给 build_add_post
        import aiotieba
        fake = SimpleNamespace(account=aiotieba.Account(bduss, stoken))
        payload = _build(fake, fid=fid, kw=kw, tid=tid, content=content,
                         tbs=tbs, stoken=stoken, vcode=out["stk"],
                         vcode_md5=vcode_md5, vcode_type=vcode_type)
        q = urlencode(sign([("cmd", ADD_POST_CMD), ("format", "protobuf")],
                           salt=APP_SALT))
        url = f"https://tiebac.baidu.com/c/c/post/add?{q}"
        # ★ 浏览器 context 自带 BAIDUID/STOKEN/PTOKEN/seccaptcha 会话 cookie
        resp = s._ctx.request.post(
            url,
            headers={"User-Agent": UA, "Accept": "*/*"},
            multipart={"data": {"name": "file", "mimeType": "",
                                "buffer": payload}},
            timeout=30000,
        )
        out["resend_status"] = resp.status
        out["resend"] = _decode_response(resp.body())
        out["resend_url"] = url
        return out


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="浏览器内带 cookie 重发回帖")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", type=int, required=True)
    ap.add_argument("--content", required=True)
    ap.add_argument("--confirm", action="store_true")
    args = ap.parse_args(argv)
    if not args.confirm:
        print("✗ 会发真实写请求，必须显式 --confirm")
        return 3

    bduss, stoken, proxy = _load_account(args.account)
    trigger, ctx = asyncio.run(_trigger(bduss, stoken, proxy,
                                        tid=args.tid, content=args.content))
    print(f"① 触发 errno={trigger.get('errno')}")
    v = trigger.get("vcode") or {}
    if not v.get("pic_url"):
        print("✗ 没有票据，停手")
        return 3
    br = _browser_roundtrip(args.account, v["pic_url"], bduss=bduss,
                            stoken=stoken, tid=args.tid, content=args.content,
                            tbs=ctx["tbs"], fid=ctx["fid"], kw=ctx["kw"],
                            vcode_md5=v["vcode_md5"],
                            vcode_type=v.get("vcode_type", "6"),
                            resend=True)
    print(f"② 解题 pass={br.get('pass')} stk={str(br.get('stk',''))[:20]}… "
          f"status={br.get('resend_status')}")
    print(f"③ 浏览器重发 {json.dumps(br.get('resend'), ensure_ascii=False)[:300]}")
    path = ROOT / "data" / f"reply_browser_resend_{time.strftime('%m%d-%H%M%S')}.json"
    path.write_text(json.dumps({"trigger": trigger, "ctx": ctx, "browser": br},
                               ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"④ 落盘 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
