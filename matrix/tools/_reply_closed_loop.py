# -*- coding: utf-8 -*-
"""★ 回帖出码闭环：同一 aiotieba 会话内「触发 → 解题 → 带 stk 重发」。

## 为什么要同会话（2026-11-28）

`tools/_reply_vcode_resend.py` 的两发写请求分属两个独立 aiotieba Client：

    触发：Client A（tbs / cuid / zId / 出口）
    解题：Playwright 浏览器（另一套 cookie）
    重发：Client B（新建，设备指纹/出口可能漂）

真机 App 是**同一个进程、同一个 Client** 走完三步 —— stk 是一次性验签票据，
绑定的正是那一份会话上下文。客户端一旦换了，验签就对不上，表现为
`errno=5 验证码不正确` 且换新 md5（11-28 两次抓包实证）。

本工具把触发与重收发在**同一个 `async with aiotieba_session()`** 里，
浏览器只负责解题取 stk（从 `objc:jsAiCodeBack(JSON)` 直接读，不靠 UI 文案）。

## 纪律

- 一发触发 + 一次拖动 + 一发重发；无论成败都不重试、不换编码连试。
- 默认只触发取 stk，不重发；`--resend` 人工放行才打第二发。
- 完整现场（票据、stk、两发响应）落盘 `data/reply_closed_loop_*.json`。

用法:
    python -m tools._reply_closed_loop --account 4 --tid 11235719941 --content "..."
    python -m tools._reply_closed_loop --account 4 --tid 11235719941 --content "..." --resend
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

from tools.tieba_publish import (  # noqa: E402
    ADD_POST_CMD, ADD_POST_PATH, _decode_response, _load_account, _send,
    build_add_post,
)


#: 从 objc scheme 的 URL 里取 tokenInfo。前端 aiCode.585e8f09.js 明文：
#: u.onSuccess(e => window.location.replace("objc:jsAiCodeBack(" + JSON.stringify(e) + ")"))
#: 真机 WebView 靠这个 URL scheme 把 {pass,v,stk} 交回原生层 —— 这是最贴近
#: 真机的一条证据链，比 UI 文案/网络 body 都直接。
_BACK_RE = re.compile(r"jsAiCodeBack\((.+?)\)", re.S)


def _token_from_url(url: str) -> dict:
    m = _BACK_RE.search(url or "")
    if not m:
        return {}
    raw = m.group(1).strip()
    if raw in ("", "0"):
        return {}
    try:
        tok = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}
    return tok if isinstance(tok, dict) else {}


def _solve_in_browser(account_id: int, pic_url: str, *, direct: bool = False) -> dict:
    """开一次浏览器解一次题，返回 `{pass, v, stk, solve, urls}`。

    取 stk 两条路，都不依赖 UI 文案（11-28 实证过关时页面仍显示「请完成
    下方验证」）：
      1. `objc:jsAiCodeBack(JSON)` —— aiCode.js 明文的 onSuccess 回传通道；
      2. `verify/p_puzzle` 响应体 `{data:{pass,v,stk}}` —— 同一枚 token，
         兜底用（objc scheme 在 Playwright 里不一定发 request 事件）。
    """
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session
    from app.infra.tieba_slider import solve as solve_wall
    from tools.tieba_capture_vcode import extract_stk_from_text

    db = get_session_factory()()
    acc = db.get(Account, account_id)
    urls: list[str] = []
    bodies: list[str] = []
    out: dict = {"urls": urls, "solve": {}}
    # ★ direct=True = 浏览器也走本机固定 IP（与协议触发/重发同 IP），
    #   用于验证「stk 签发 IP ≠ 验签 IP」这个假设。发布链路绝不用。
    with open_session(acc, platform="tieba", headless=True, direct=direct) as s:
        s.page.on("request", lambda req: urls.append(req.url))

        def _on_response(resp) -> None:
            try:
                raw = resp.body()
                if raw:
                    bodies.append(raw.decode("utf-8", "replace")[:8000])
            except Exception:  # noqa: BLE001
                pass

        s.page.on("response", _on_response)
        if not s.goto(pic_url):
            out["note"] = "票据页打不开"
            return out
        s.human_pause(1.2, 2.0)
        try:
            s.page.wait_for_selector("img, canvas", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        s.human_pause(0.8, 1.4)
        out["solve"] = solve_wall(s.page)
        s.human_pause(2.0, 3.0)
        # ① 过关回调：倒序找最后一个带 token 的 objc scheme
        for url in reversed(urls):
            tok = _token_from_url(url)
            if tok.get("stk"):
                out.update(tok)
                out["source"] = "objc_scheme"
                break
        # ② 兜底：verify/p_puzzle 回包里的 stk
        if not out.get("stk"):
            for body in reversed(bodies):
                found = extract_stk_from_text(body)
                if found:
                    out.update({"stk": found, "source": "network_sniff"})
                    break
        out["response_count"] = len(bodies)
        try:
            out["shot"] = s.screenshot("reply-closed-loop")
        except Exception:  # noqa: BLE001
            pass
    return out


async def _closed_loop(bduss: str, stoken: str, proxy: str, *,
                       account_id: int, tid: int, content: str,
                       resend: bool, direct: bool = False) -> dict:
    from vendor._compat import aiotieba_session, aiotieba_ua

    out: dict = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "account": account_id, "tid": tid, "content": content}
    async with aiotieba_session(bduss, stoken, proxy_url=proxy) as client:
        aiotieba_ua(client)
        await client._Client__init_tbs()
        tbs = client.account.tbs
        posts = await client.get_posts(tid, rn=2)
        fid = getattr(posts.forum, "fid", 0)
        kw = getattr(posts.forum, "fname", "") or ""
        if not tbs or not fid:
            raise RuntimeError(f"拿不到 tbs/fid (tbs={tbs!r} fid={fid})")
        out["session"] = {
            "tbs": tbs[:8] + "…", "fid": fid, "kw": kw,
            "cuid": (getattr(client.account, "cuid", "") or "")[:16],
            "zid": (getattr(client.account, "zid", "") or "")[:16],
            "c3_aid": (getattr(client.account, "c3_aid", "") or "")[:16],
        }

        def _payload(vcode: str = "", md5: str = "", vtype: str = "") -> bytes:
            return build_add_post(client, fid=fid, kw=kw, tid=tid,
                                  content=content, tbs=tbs, stoken=stoken,
                                  vcode=vcode, vcode_md5=md5, vcode_type=vtype)

        # ① 同一 Client 触发拿票据
        raw = await _send(client, ADD_POST_PATH, ADD_POST_CMD, _payload())
        out["trigger"] = _decode_response(raw)
        print(f"① 触发 errno={out['trigger'].get('errno')} "
              f"reason={out['trigger'].get('reason')}")
        v = out["trigger"].get("vcode") or {}
        if not v.get("pic_url"):
            out["note"] = "没有取码票据，停手"
            return out
        print(f"   md5={v['vcode_md5'][:14]}… type={v.get('vcode_type')}")

        # ② 浏览器只解题（同账号 cookie / 同出口），从 objc scheme 读 stk
        tok = await asyncio.to_thread(_solve_in_browser, account_id, v["pic_url"],
                                      direct=direct)
        out["captcha"] = {k: val for k, val in tok.items() if k != "urls"}
        out["captcha"]["url_count"] = len(tok.get("urls", []))
        stk = tok.get("stk") or ""
        print(f"② 解题 solve.ok={tok.get('solve', {}).get('ok')} "
              f"pass={tok.get('pass')} stk={stk[:20]}…")
        if not stk:
            out["note"] = "没拿到 stk，不重发"
            return out
        if not resend:
            out["note"] = "只抓不重发（加 --resend 放行）"
            return out

        # ③ ★ 同一 Client 重发 —— 与触发共享 tbs/cuid/zId/连接池
        raw2 = await _send(client, ADD_POST_PATH, ADD_POST_CMD,
                           _payload(stk, v["vcode_md5"], v.get("vcode_type", "")))
        out["resend"] = _decode_response(raw2)
        print(f"③ 重发 errno={out['resend'].get('errno')} "
              f"pid={out['resend'].get('pid')} errmsg={out['resend'].get('errmsg')}")
        out["ok"] = bool(out["resend"].get("pid")) and not out["resend"].get("errno")
        return out


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="回帖同会话闭环（触发→解题→重发）")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", type=int, required=True)
    ap.add_argument("--content", required=True)
    ap.add_argument("--resend", action="store_true", help="人工放行第二发写请求")
    ap.add_argument("--direct", action="store_true",
                    help="对照实验：浏览器和协议都走本机固定 IP（试验用，不是发布路径）")
    args = ap.parse_args(argv)

    bduss, stoken, proxy = _load_account(args.account, direct=args.direct)
    if not bduss:
        print("✗ 账号没有 bduss")
        return 3
    out = asyncio.run(_closed_loop(bduss, stoken, proxy,
                                   account_id=args.account, tid=args.tid,
                                   content=args.content, resend=args.resend,
                                   direct=args.direct))
    path = ROOT / "data" / f"reply_closed_loop_{time.strftime('%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"④ 落盘 {path}")
    if out.get("ok"):
        print(f"✓✓ 同会话闭环成功！pid={out['resend'].get('pid')}")
        return 0
    print(f"✗ 未闭环: {out.get('note') or out.get('resend', {}).get('errmsg', '')}")
    return 5


if __name__ == "__main__":
    raise SystemExit(_main())
