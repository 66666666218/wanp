# -*- coding: utf-8 -*-
"""★ 回帖(309731)出码后解题拿 stk、带 field 13 重发一次 —— 闭环实证工具。

## 背景(2026-11-28)
发主题帖(AddThread)的 field 13=stk 已定案(docs §20)；但养号评论走的是
**回帖(AddPost)**，此前 `build_add_post` 没有 13/14/15，出码后必 errno=5。
联网实证全量 proto `n0099/tbclient.protobuf java/AddPost/DataReq.java`：
`13=vcode / 14=vcode_md5 / 15=vcode_type / 16=vcode_tag / 18=new_vcode`
—— 与 AddThread 完全同族同号。Dilettante258 那份是 JS 裁剪版(没实现答题)
才没有 13/14/15。故本工具给回帖补上答题闭环。

## 纪律(与 tieba_capture_vcode.py 一致)
- 一发触发 + 一次拖动 + 一发重发；无论成败都不重试、不换编码连试。
- 默认只抓不重发(--resend 人工放行才重发)。
- 票据一次性、绑会话：触发后立刻开页挂 hook，中间不插别的请求。
- stk 从 BiocFacade onSuccess hook 截，兜底正则扫网络包。

用法:
    # 只触发+解题+抓 stk(不重发)
    python -m tools._reply_vcode_resend --account 4 --tid 11235719941 --content "..."
    # 确认 stk 新鲜后人工放行重发一次
    python -m tools._reply_vcode_resend --account 4 --tid 11235719941 --content "..." --resend
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, run_async  # noqa: E402

_default_logging()

from tools.tieba_capture_vcode import (  # noqa: E402
    STK_HOOK_JS, STK_READ_JS, extract_stk_from_text,
)
from tools.tieba_publish import _load_account, _reply_async  # noqa: E402


def _trigger(account_id: int, tid: int, content: str, *,
             vcode: str = "", vcode_md5: str = "", vcode_type: str = "") -> dict:
    """发一发回帖(拿票据 / 或带答案重发)，走账号绑定出口。"""
    bduss, stoken, proxy = _load_account(account_id)
    return run_async(
        _reply_async(bduss, stoken, proxy, tid=tid, content=content,
                     vcode=vcode, vcode_md5=vcode_md5, vcode_type=vcode_type),
        timeout=150,
    )


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="回帖出码解题拿 stk 并重发")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", type=int, required=True)
    ap.add_argument("--content", required=True)
    ap.add_argument("--resend", action="store_true",
                    help="抓到 stk 后当 field 13 重发一次(默认关,人工放行才开)")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session
    from app.infra.tieba_slider import solve as solve_wall

    print("① 触发回帖(一发写请求,拿一次性票据)…")
    r = _trigger(args.account, args.tid, args.content)
    print(f"   errno={r.get('errno')} reason={r.get('reason')} pid={r.get('pid')}")
    if r.get("ok"):
        print(f"✓ 直接回帖成功(无验证码) pid={r.get('pid')}")
        return 0
    v = r.get("vcode") or {}
    if not v or not v.get("pic_url"):
        print("✗ 没有取码票据(不是验证码类型)—— 停止,不重试")
        return 3
    print(f"   md5={v['vcode_md5'][:14]}… type={v['vcode_type']}")
    print(f"   pass_token(响应7)={v.get('pass_token') or '<空>'}")
    print(f"   pic_url={v['pic_url'][:120]}")

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    events: list[dict] = []
    phase = {"name": "loading"}

    def _on_request(req) -> None:
        try:
            events.append({"phase": phase["name"], "kind": "request",
                           "method": req.method, "url": req.url,
                           "post_data": (req.post_data or "")[:4000]})
        except Exception:  # noqa: BLE001
            pass

    def _on_response(resp) -> None:
        try:
            raw = resp.body()
            body = raw.decode("utf-8", "replace")[:8000] if raw else ""
            events.append({"phase": phase["name"], "kind": "response",
                           "status": resp.status, "url": resp.url, "body": body})
        except Exception:  # noqa: BLE001
            pass

    s = open_session(acc, platform="tieba", headless=True)
    stk: dict = {}
    solve_res: dict = {}
    with s:
        s.page.on("request", _on_request)
        s.page.on("response", _on_response)
        try:
            s.page.add_init_script(STK_HOOK_JS)
        except Exception as exc:  # noqa: BLE001
            print(f"   (hook 注入失败: {exc})")
        print("② 立刻打开票据页(一次性)并挂 hook…")
        if not s.goto(v["pic_url"]):
            print("✗ 票据页打不开")
            return 2
        s.human_pause(1.2, 2.0)
        try:
            s.page.wait_for_selector("img, canvas", timeout=15000)
        except Exception:  # noqa: BLE001
            print("   (15s 没等到 img/canvas)")
        s.human_pause(0.8, 1.4)

        phase["name"] = "solving"
        print("③ 解一次滑块(只拖一次)…")
        solve_res = solve_wall(s.page)
        print(f"   ok={solve_res['ok']} dx={solve_res['dx']:.0f} "
              f"conf={solve_res['confidence']:.3f} note={solve_res['note']}")
        s.human_pause(2.0, 3.0)
        phase["name"] = "settled"
        try:
            stk = s.page.evaluate(STK_READ_JS) or {}
        except Exception as exc:  # noqa: BLE001
            print(f"   (读 stk 失败: {exc})")
            stk = {}
        if not stk.get("stk"):
            for e in events:
                found = extract_stk_from_text(
                    (e.get("body", "") or "") + (e.get("post_data", "") or ""))
                if found:
                    stk = {"stk": found, "source": "network_sniff"}
                    break
        print(f"   stk={stk.get('stk', '')[:20]}… "
              f"(pass={stk.get('pass')} src={stk.get('source', 'hook')})")
        try:
            shot = s.screenshot("reply-vcode")
        except Exception:  # noqa: BLE001
            shot = ""

    out = ROOT / "data" / f"reply_vcode_{time.strftime('%m%d-%H%M%S')}.json"
    blob = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "account": args.account, "tid": args.tid, "content": args.content,
            "trigger": r, "solve": solve_res, "stk": stk,
            "shot": shot, "events": events}
    out.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n④ 落盘: {out}")
    if not stk.get("stk"):
        print("★ 没截到 stk,不重发(纪律)。")
        return 0
    if not args.resend:
        print("★ 已截到 stk。默认只抓不重发;加 --resend 人工放行重发一次。")
        return 0

    print(f"\n⑤ [--resend] 带 stk 当 field 13 重发回帖一次(一次不成就停)…")
    rr = _trigger(args.account, args.tid, args.content,
                  vcode=stk["stk"], vcode_md5=v["vcode_md5"],
                  vcode_type=v["vcode_type"])
    print(f"   errno={rr.get('errno')} reason={rr.get('reason')} pid={rr.get('pid')}")
    blob["resend"] = rr
    out.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    if rr.get("ok"):
        print(f"\n✓✓ 闭环成功!回帖 field 13 = stk 实证定案 pid={rr.get('pid')}")
        return 0
    print("\n✗ 重发未成功;按纪律停手,不换编码连试。")
    return 5


if __name__ == "__main__":
    raise SystemExit(_main())
