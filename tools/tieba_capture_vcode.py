# -*- coding: utf-8 -*-
"""★ 抓 aiCode 票据页「过关瞬间」的网络回包，找 AddThread field 13 的真实答案。

## 为什么这么抓（2026-11-26）

field 13 = dx 像素串已证伪（重发回新 md5）；候选 ③ vcode_extra 查 proto 原文
（`VcodeExtra.proto` 只有 textimg/slideimg/endpoint/successimg/slideendpoint 五个
图片/接口地址）也不是答案 ⇒ 只剩 ② `pass_token`（响应 7 = 过关后服务端回包里的票据）。

真机（App 内嵌 WebView）打开的就是 `vcode_pic_url` 指向的 aiCode H5 页，验证码
逻辑是同一套 JS、收同一份服务端回包 —— 所以在浏览器票据页挂网络监听，抓到的是
真机 WebView 那一份数据，不需要手机/Charles/证书。

## ★ 2026-11-26 定案（docs §20）：field 13 `vcode` = BiocFacade 过关 token `stk`

百度官方 AFD：BiocFacade 过关 `onSuccess(tokenInfo)` 回传 `{pass, stk, v}`，
`stk` 一次性、交回业务验签 —— 与 `vcode`(String) 类型/语义/一次性完全吻合。
dx 已证伪、vcode_extra 已排除。所以本工具除了被动抓网络包，还**主动注入 hook**
截 onSuccess 的 stk（stk 可能不再发明文请求，只靠抓包会漏）。

## 纪律

- 一次触发（一发写请求）+ 一次拖动，无论成败不重试。
- **默认只抓不重发**；重发必须显式 `--resend` 人工放行，且一次不成就停。
- 响应体只落盘、不解读；只看现场证据，不做语义猜测。
- 票据一次性、绑会话：触发后**立刻**开页挂监听，中间不插别的请求。

## 用法

    python tools/tieba_capture_vcode.py --account 4 --forum 飞鱼知州
    # 确认票据新鲜、要验证 field 13 闭环时（人工放行）：
    python tools/tieba_capture_vcode.py --account 4 --forum 飞鱼知州 --resend
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("tieba_capture")


#: ★ 注入脚本（docs §20）：在 aiCode H5 页里 hook `BiocFacade.createCaptcha`
#: 返回的实例的 `onSuccess`，把百度官方 Token `{pass, stk, v}` 截到全局。
#: 为什么必须 hook 而非只抓网络包：stk 由前端onSuccess回调交付业务代码，
#: 可能不再发一次明文请求（尤其客户端容灾时本地生成），被动抓包会漏。
#: `BiocFacade` 是外部 script 赋到 window 上的，用 setter 拦截赋值时再 wrap，
#: 保证在页面 JS 之前注入也能生效。
STK_HOOK_JS = r"""(() => {
  window.__stk_capture = null;
  let _facade = null;
  function wrap(facade) {
    if (!facade || typeof facade.createCaptcha !== 'function') return;
    const origCreate = facade.createCaptcha;
    facade.createCaptcha = function() {
      const inst = origCreate.apply(this, arguments);
      if (inst && typeof inst.onSuccess === 'function') {
        const origOn = inst.onSuccess;
        inst.onSuccess = function(cb) {
          return origOn.call(inst, function(token) {
            try { window.__stk_capture = token; } catch (e) {}
            return cb ? cb(token) : undefined;
          });
        };
      }
      return inst;
    };
  }
  try {
    Object.defineProperty(window, 'BiocFacade', {
      configurable: true,
      get() { return _facade; },
      set(v) { _facade = v; wrap(v); }
    });
    if (window.BiocFacade) wrap(window.BiocFacade);
  } catch (e) {}
})()"""

#: 过关后读 hook 截到的 stk（返回 dict 或 None）
STK_READ_JS = r"""() => {
  const t = window.__stk_capture;
  if (!t) {
    // 兜底：有的版本把 token 挂在其他全局键上，扫一遍可疑键
    for (const k of Object.keys(window)) {
      if (/stk|token|bioc|captcha/i.test(k)) {
        const v = window[k];
        if (v && typeof v === 'object' && typeof v.stk === 'string') return v;
      }
    }
    return null;
  }
  if (typeof t === 'string') return {stk: t};
  return {pass: t.pass, stk: t.stk || '', v: t.v || ''};
}"""


def extract_stk_from_text(text: str) -> str:
    """从网络包 body / post_data 里正则找 stk（纯函数，可单测）。

    兼容三种常见形态：JSON `"stk":"xxx"`、表单 `stk=xxx`、proto 文本 `stk: xxx`。
    只取第一个非空值；找不到返回空串。不做语义猜测，只搬运。
    """
    import re
    if not text:
        return ""
    for pat in (
        r'"stk"\s*:\s*"([^"]+)"',
        r"\bstk\s*=\s*([&\s\"]?)([^&\s\"]+)",
        r"\bstk\s*[:=]\s*([A-Za-z0-9_\-]{16,})",
    ):
        m = re.search(pat, text, re.I)
        if m:
            val = (m.group(2) if m.lastindex and m.lastindex >= 2 else m.group(1)) or ""
            if val:
                return val
    return ""


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓 aiCode 票据页过关时的网络回包")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", required=True)
    ap.add_argument("--title", default="发帖通道自检")
    ap.add_argument("--content", default="测试一下通道，请忽略。")
    ap.add_argument("--resend", action="store_true",
                    help="抓到 stk 后当 field 13 重发一次（默认关；人工放行才开）")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session
    from app.infra.tieba_slider import solve as solve_wall
    from tools.tieba_slide_solve import _trigger

    print("① 触发（一次写请求，拿一次性票据）…")
    r = _trigger(args.account, args.forum, args.title, args.content)
    print(f"   errno={r['errno']} tid={r['tid']}")
    v = r.get("vcode") or {}
    if not v:
        print("✗ 没有票据（不是验证码类型）—— 停止，不做任何重试")
        return 3
    print(f"   md5={v['vcode_md5'][:14]}… type={v['vcode_type']}")
    print(f"   pass_token(响应7)={v.get('pass_token') or '<空>'}")
    print(f"   vcode_extra(响应13)={json.dumps(v.get('vcode_extra'), ensure_ascii=False)[:120] if v.get('vcode_extra') else '<空>'}")

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    events: list[dict] = []
    phase = {"name": "loading"}

    def _on_request(req) -> None:
        try:
            events.append({
                "t": time.strftime("%H:%M:%S"), "phase": phase["name"],
                "kind": "request", "method": req.method, "url": req.url,
                "rtype": req.resource_type,
                "headers": dict(req.headers),
                "post_data": (req.post_data or "")[:4000],
            })
        except Exception:  # noqa: BLE001
            pass

    def _on_response(resp) -> None:
        try:
            body = ""
            try:
                raw = resp.body()
                body = raw.decode("utf-8", "replace")[:8000] if raw else ""
            except Exception as exc:  # noqa: BLE001
                body = f"<body 读取失败: {exc}>"
            events.append({
                "t": time.strftime("%H:%M:%S"), "phase": phase["name"],
                "kind": "response", "status": resp.status, "url": resp.url,
                "rtype": resp.request.resource_type,
                "headers": dict(resp.headers),
                "body": body,
            })
        except Exception:  # noqa: BLE001
            pass

    s = open_session(acc, platform="tieba", headless=True)
    stk: dict = {}
    with s:
        s.page.on("request", _on_request)
        s.page.on("response", _on_response)
        # ★ 在页面 JS 之前注入 hook（docs §20）：主动截 BiocFacade onSuccess 的 stk
        try:
            s.page.add_init_script(STK_HOOK_JS)
        except Exception as exc:  # noqa: BLE001
            print(f"   (hook 注入失败，退回只抓网络包: {exc})")
        print("② 立刻打开票据页（一次性）并挂网络监听 + stk hook…")
        if not s.goto(v["pic_url"]):
            print("✗ 票据页打不开")
            return 2
        s.human_pause(1.2, 2.0)
        try:
            s.page.wait_for_selector("img, canvas", timeout=15000)
        except Exception:  # noqa: BLE001
            print("   (15s 没等到 img/canvas)")
        s.human_pause(0.8, 1.4)

        phase["name"] = "before-drag"
        print("③ 解一次滑块（只拖一次）…")
        phase["name"] = "solving"
        res = solve_wall(s.page)
        phase["name"] = "after-drag"
        print(f"   ok={res['ok']} dx={res['dx']:.0f} conf={res['confidence']:.3f} "
              f"note={res['note']}")
        s.human_pause(2.0, 3.0)  # 给过关回包一点落网时间
        phase["name"] = "settled"
        # ★ 主动读 hook 截到的 stk（docs §20 定案：field 13 = stk）
        try:
            stk = s.page.evaluate(STK_READ_JS) or {}
        except Exception as exc:  # noqa: BLE001
            print(f"   (读 stk 失败: {exc})")
            stk = {}
        # 兜底：hook 没截到就从抓到的网络包里正则找
        if not stk.get("stk"):
            for e in events:
                blob_text = (e.get("body", "") or "") + (e.get("post_data", "") or "")
                found = extract_stk_from_text(blob_text)
                if found:
                    stk = {"stk": found, "source": "network_sniff"}
                    break
        if stk.get("stk"):
            print(f"   ★ 截到 stk={stk['stk'][:20]}… "
                  f"(pass={stk.get('pass')} src={stk.get('source', 'hook')})")
        else:
            print("   (未截到 stk —— 过关可能没走 onSuccess，或没出验证码)")
        try:
            shot = s.screenshot("vcode-capture")
        except Exception:  # noqa: BLE001
            shot = ""

    out = ROOT / "data" / f"vcode_capture_{time.strftime('%m%d-%H%M%S')}.json"
    blob = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "account": args.account, "forum": args.forum,
        "trigger": {"errno": r["errno"], "tid": r["tid"], **v},
        "solve": res, "stk": stk, "shot": shot, "events": events,
    }
    out.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n④ 抓包落盘: {out}")
    print(f"   事件 {len(events)} 条；关键词命中：")
    for e in events:
        text = e.get("url", "") + e.get("body", "") + e.get("post_data", "")
        hits = [k for k in ("token", "vcode", "validate", "captcha", "pass", "success") if k.lower() in text.lower()]
        if hits:
            print(f"   [{e['phase']}/{e['kind']}] {e.get('status', '')} "
                  f"{e['url'][:110]}  ← {','.join(hits)}")
    if not stk.get("stk"):
        print("\n★ 没截到 stk，无法重发；只抓不重发（纪律）。")
        return 0

    if not args.resend:
        print(f"\n★ 已截到 stk（field 13 的答案 —— docs §20 定案）。默认只抓不重发。")
        print("  确认票据新鲜、要验证闭环时，加 --resend 用这枚 stk 重发一次。")
        return 0

    # ★ 人工放行（--resend）：把 stk 当 field 13 重发一次，一次不成就停
    from tools.tieba_slide_solve import _trigger
    print(f"\n⑤ [--resend] 用 stk 当 field 13 重发一次（一次不成就停）…")
    rr = _trigger(args.account, args.forum, args.title, args.content,
                  vcode=stk["stk"], vcode_md5=v["vcode_md5"],
                  vcode_type=v["vcode_type"])
    print(f"   errno={rr['errno']} tid={rr['tid']}")
    if rr.get("vcode"):
        print(f"   新票据: {json.dumps(rr['vcode'], ensure_ascii=False)[:160]}")
    if rr["errno"] == 0 and rr["tid"]:
        print(f"\n✓✓ 闭环成功！field 13 = stk 实证定案 https://tieba.baidu.com/p/{rr['tid']}")
        blob["resend"] = rr
        out.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
        return 0
    print("\n✗ 重发未成功；按纪律停手，不换编码连试。")
    blob["resend"] = rr
    out.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    return 5


if __name__ == "__main__":
    raise SystemExit(_main())
