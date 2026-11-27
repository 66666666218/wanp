"""摸清「发表 / 群发」两个按钮的真实行为, 并把提交请求留档。

为什么需要它:
    草稿箱里点「发表」和「群发」到底发什么请求、弹什么确认框、成功后怎么提示,
    代码里**一个字节都没有抓过** —— 唯一抓过的是建草稿的 operate_appmsg
    (见 tools/capture_save.py)。自动发表功能必须先把这一步摸清楚,
    否则选择器和判定全靠猜, 猜错就是"点了不确定有没有发出去"。

安全默认:
    **不加 --go 就绝不点提交**, 只打开编辑器、等按钮出现、截图、导出 DOM 快照。
    只有显式 `--go --i-understand` 才会真的点一次(会真的发表/群发!)。

用法:
    # 只看(默认): 打开真实草稿, 打到「按钮可见」即停
    python tools/probe_publish.py --account 1 --appmsgid 100000123 --mode publish
    # 真的点一次(确认标题无误后再执行)
    python tools/probe_publish.py --account 1 --appmsgid 100000123 --mode mass --go --i-understand

探确认窗（新）:
    # 点发表 → 抓确认窗 DOM（含「群发通知」控件）→ 立刻关页，**绝不点确认**
    python tools/probe_publish.py --account 1 --appmsgid 100000123 \
        --mode publish --click-and-probe

产出:
    logs/publish_probe_<ts>.json  —— DOM 快照 / 按钮状态 / cgiData / 预检 / 抓到的请求
    logs/publish_probe_<ts>.png   —— 点击前后的页面截图
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from publishers import mp_draft, mp_store  # noqa: E402
from publishers.mp_session import (  # noqa: E402
    MP,
    UA,
    browser_profile,
    chromium_proxy,
    profile_init_script,
    session_from,
)

EDITOR = "/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&isMul=0"

#: 编辑器里的两个真实提交按钮(证据见 logs/appmsg_edit_v2_gray_fe.js)。
SEL_PUBLISH = "#js_publish_freely"
SEL_SEND = "#js_send"

#: 抓包关注的端点 —— 预检 / 群发提交 / 发表提交
_WATCH = ("/cgi-bin/masssend", "/cgi-bin/appmsgpublish", "freepublish")

#: 页面状态快照。★ 只读, 不做任何点击。
INFO_JS = """
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const btn = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return {exists: false};
    return {
      exists: true,
      visible: vis(el),
      disabled: !!el.disabled,
      text: (el.innerText || el.value || '').trim().slice(0, 40),
    };
  };
  const cgi = (window.wx && window.wx.cgiData) || {};
  const keys = [
    'isFreePublish', 'can_use_new_publish', 'is_force_not_masssend',
    'service_type', 'massSendAppmsgType', 'appmsgid', 'appmsg_type',
    'is_only_publish_content', 'send_all', 'nickname', 'is_need_profile_complete',
    'has_profile_complete', 'open_publish_page', 'user_name', 'token',
    'maxMsgLength', 'is_mul', 'isMul', 'use_breakpoint',
  ];
  const snapshot = {};
  for (const k of keys) {
    const v = cgi[k];
    snapshot[k] = (v === undefined || v === null) ? null
      : (typeof v === 'object' ? '[object]' : String(v).slice(0, 80));
  }
  const dialogs = [];
  const cands = document.querySelectorAll(
    '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
    '[role="dialog"], .dialog, .modal, .masssend_dialog');
  for (const el of cands) {
    if (!vis(el)) continue;
    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300);
    if (!txt) continue;
    const buttons = [...el.querySelectorAll('button, a.weui-desktop-btn, .weui-desktop-btn')]
      .filter(vis)
      .map((b) => ({text: (b.innerText || '').trim().slice(0, 20),
                    cls: String(b.className || '').slice(0, 60)}));
    dialogs.push({text: txt, buttons});
  }
  const titleEl = document.querySelector('.title-editor__input .ProseMirror');
  const bodyEl = document.querySelector('.rich_media_content .ProseMirror');
  return {
    url: location.href,
    buttons: {
      publish: btn('#js_publish_freely'),
      send: btn('#js_send'),
      save: btn('#js_submit button') || btn('#js_submit'),
    },
    cgiData: snapshot,
    dialogs,
    title: titleEl ? titleEl.innerText.trim() : '',
    body_len: bodyEl ? bodyEl.innerText.trim().length : 0,
    title_editor_found: !!titleEl,
    body_editor_found: !!bodyEl,
  };
}
"""


#: 确认窗采集（`--click-and-probe` 专用）。点发表后不确认，只看 DOM 就关窗：
#:   * 所有可见 checkbox / radio / switch 的勾选状态与邻近文案
#:   * 所有可见按钮的文案（判断哪个是「确定」、有没有「群发通知」）
#: 这是唯一能拿到「群发通知」控件的地方 —— 本地抓包里 0 命中，模板在远端。
CONFIRM_DOM_JS = """
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const near = (el) => {
    let p = el;
    for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
      const t = (p.innerText || '').replace(/\\s+/g, ' ').trim();
      if (t) return t.slice(0, 120);
    }
    return '';
  };
  const controls = [];
  for (const el of document.querySelectorAll(
      'input[type="checkbox"], input[type="radio"], ' +
      '.weui-desktop-switch, [role="switch"], [role="checkbox"]')) {
    if (!vis(el)) continue;
    controls.push({
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || '',
      cls: String(el.className || '').slice(0, 80),
      id: el.id || '',
      name: el.getAttribute('name') || '',
      aria_checked: el.getAttribute('aria-checked'),
      checked: (el.tagName === 'INPUT') ? !!el.checked : null,
      on: (el.tagName === 'INPUT') ? null
          : (el.getAttribute('aria-checked') === 'true'
             || el.classList.contains('weui-desktop-switch__checked')),
      near: near(el),
    });
  }
  const dlgSel = '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
                 '[role="dialog"], .dialog, .modal';
  const dialogs = [...document.querySelectorAll(dlgSel)].filter(vis)
    .map((el) => {
      const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 500);
      const btns = [...el.querySelectorAll(
        'button, a.weui-desktop-btn, .weui-desktop-btn, input[type="button"]')]
        .filter(vis).map((b) => ({
          text: (b.innerText || b.value || '').trim().slice(0, 30),
          cls: String(b.className || '').slice(0, 80),
        }));
      return {text: txt, buttons: btns};
    });
  const hasNotifyWord = /群发通知|通知粉丝|推送通知|发送通知/.test(
    document.body ? document.body.innerText : '');
  return {controls: controls, dialogs: dialogs, has_notify_word: hasNotifyWord,
          url: location.href};
}
"""


def _http_precheck(acct, appmsgid: str) -> dict:
    """发一次预检(不会发布), 把原始响应留档。

    端点与字段来自 appmsg_edit_v2 前端 JS:
        POST /cgi-bin/masssend?t=ajax-response&for_check=1&is_release_publish_page=1
        form {appmsgid}
    """
    out: dict = {"endpoint": "masssend?for_check=1"}
    try:
        s = session_from(acct)
        r = s.post(
            MP + "/cgi-bin/masssend",
            params={"t": "ajax-response", "for_check": "1",
                    "is_release_publish_page": "1",
                    "token": acct.token, "lang": "zh_CN"},
            data={"appmsgid": str(appmsgid)}, timeout=40,
        )
        out["status"] = r.status_code
        out["body"] = r.text[:2000]
        out["json"] = mp_draft._safe_json(r.text)
    except Exception as e:  # noqa: BLE001 - 探针失败只记录, 不中断
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", default="", help="mp 号 id(留空=默认号)")
    ap.add_argument("--appmsgid", required=True, help="草稿箱里的 appmsgid")
    ap.add_argument("--mode", choices=("publish", "mass"), default="publish")
    ap.add_argument("--go", action="store_true", help="真的点提交(会发出去!)")
    ap.add_argument("--i-understand", action="store_true",
                    help="与 --go 同时给, 表示确认要真的发出去")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--wait", type=int, default=12, help="点击后等待秒数")
    ap.add_argument("--click-and-probe", dest="click_and_probe",
                    action="store_true",
                    help="点发表按钮 → 抓确认窗 DOM（含「群发通知」）→ 立刻关页，"
                         "绝不点确认、不会真的发出去")
    a = ap.parse_args()
    if a.click_and_probe and a.go:
        print("  ✗ --click-and-probe 与 --go 不能同时给（前者只探测确认窗）")
        return 1

    acct = mp_store.get(a.account) if a.account else mp_store.default()
    if acct is None:
        print("  ✗ 没有可用号, 先 mplogin")
        return 1
    appmsgid = str(a.appmsgid).strip()
    if not appmsgid:
        print("  ✗ appmsgid 为空")
        return 1
    go = a.go and a.i_understand
    if a.go and not a.i_understand:
        print("  ✗ 真点要同时给 --go 和 --i-understand")
        return 1

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print(f"  ✗ 需要 playwright: {e}")
        return 1

    # 1) 先确认草稿还在, 并拿到真实标题(后面按钮核对用)
    item = mp_draft.get_draft_item(acct, appmsgid)
    if not item:
        print(f"  ✗ 草稿 {appmsgid} 读不到(可能已发表/删除), 换一条再试")
        return 1
    title = str(item.get("title") or "")
    print(f"== 探针 ==  号: {acct.label}  appmsgid={appmsgid}  模式={a.mode}")
    print(f"  草稿标题: {title}")

    # 2) HTTP 预检(不会发布) —— 记录在案的第一个证据
    pre = _http_precheck(acct, appmsgid)
    ret = ((pre.get("json") or {}).get("base_resp") or {}).get("ret")
    print(f"  预检: HTTP {pre.get('status')} ret={ret} {pre.get('error', '')}")

    # 3) 浏览器: 身份三件套(UA/代理/指纹) 与登录时保持一致
    try:
        prof = json.loads(acct.browser_profile or "{}")
    except Exception:  # noqa: BLE001
        prof = {}
    seed = acct.bizuin or acct.name or "probe"
    group = acct.proxy_group or ""
    if not prof:
        prof = browser_profile(seed, group)
    ua = acct.ua or prof.get("ua") or UA
    proxy = acct.proxy or prof.get("proxy") or ""
    vp = prof.get("viewport") or {"width": 1500, "height": 950}

    os.makedirs("logs", exist_ok=True)
    ts = int(time.time())
    caps: list[dict] = []
    dialogs: list[str] = []
    clicks: list[dict] = []

    with sync_playwright() as p:
        launch_kw: dict = {"headless": a.headless}
        cproxy = chromium_proxy(proxy) if proxy else None
        if cproxy:
            launch_kw["proxy"] = cproxy
        b = p.chromium.launch(**launch_kw)
        ctx = b.new_context(
            user_agent=ua, viewport=vp,
            device_scale_factor=float(prof.get("device_scale_factor") or 1.0),
            locale=prof.get("locale", "zh-CN"),
            timezone_id=prof.get("timezone_id", "Asia/Shanghai"),
        )
        try:
            ctx.add_init_script(profile_init_script(seed, group))
        except Exception:  # noqa: BLE001
            pass
        ctx.add_cookies([{"name": k, "value": v, "domain": ".qq.com", "path": "/"}
                         for k, v in acct.cookies.items()])
        pg = ctx.new_page()

        def on_dialog(d):
            dialogs.append(f"{d.type}:{d.message}")
            d.accept()

        def on_req(req):
            if req.method == "POST" and any(w in req.url for w in _WATCH):
                caps.append({"kind": "request", "url": req.url[:300],
                             "ctype": req.headers.get("content-type", ""),
                             "post": (req.post_data or "")[:4000]})

        def on_resp(resp):
            if any(w in resp.url for w in _WATCH):
                body = ""
                try:
                    body = resp.text()[:4000]
                except Exception:  # noqa: BLE001
                    pass
                caps.append({"kind": "response", "status": resp.status,
                             "url": resp.url[:300], "body": body})

        pg.on("dialog", on_dialog)
        pg.on("request", on_req)
        pg.on("response", on_resp)

        url = f"{MP}{EDITOR}&appmsgid={appmsgid}&token={acct.token}&lang=zh_CN"
        pg.goto(url, wait_until="domcontentloaded", timeout=60000)
        pg.wait_for_timeout(4000)
        if "action=login" in pg.url:
            print("  ✗ cookie 已失效, 重新扫码: python main.py mplogin")
            b.close()
            return 1

        before = pg.evaluate(INFO_JS)
        pg.screenshot(path=f"logs/publish_probe_{ts}_before.png")
        print(f"  打开: {before['url'][:100]}")
        print(f"  标题框: {before['title'][:40]!r} / 正文 {before['body_len']} 字")
        for name, st in before["buttons"].items():
            print(f"  按钮 {name}: exists={st.get('exists')} visible={st.get('visible')} "
                  f"disabled={st.get('disabled')} text={st.get('text')!r}")
        print(f"  cgiData: {json.dumps(before['cgiData'], ensure_ascii=False)[:400]}")

        # 4) 默认到此为止: 绝不点按钮
        clicked = False
        after = {}
        confirm_dom: dict = {}
        if a.click_and_probe:
            # 点主按钮 → 只读确认窗 → 立刻关浏览器（不点任何确认按钮）
            # 2026-11-27 实测: 新版编辑器 #js_publish_freely 已消失,
            # 「发表」= #js_send 内层的 button.mass_send(文案=发表)。
            cands = ([SEL_PUBLISH, "#js_send button.mass_send", SEL_SEND]
                     if a.mode == "publish" else [SEL_SEND, "#js_send button.mass_send"])
            el = None
            sel = None
            for c in cands:
                e = pg.query_selector(c)
                if e is not None and e.is_visible():
                    el, sel = e, c
                    break
            if el is None:
                print(f"  ✗ 这些候选都不可用: {cands}")
                b.close()
                return 1
            if sel != cands[0]:
                print(f"  → 旧 selector 不可用, 改用 {sel}")
            print(f"  → 点击 {sel} 打开确认窗（只探测，不确认）…")
            el.click()
            pg.wait_for_timeout(1800)
            confirm_dom = pg.evaluate(CONFIRM_DOM_JS)
            pg.screenshot(path=f"logs/publish_probe_{ts}_confirm.png")
            print(f"  确认窗: {len(confirm_dom.get('dialogs') or [])} 个 / "
                  f"控件 {len(confirm_dom.get('controls') or [])} 个 / "
                  f"页面有「群发通知」字样={confirm_dom.get('has_notify_word')}")
            for c in (confirm_dom.get("controls") or [])[:20]:
                print(f"    · {c['tag']}/{c['type'] or c['cls'][:30]} "
                      f"checked={c['checked']} on={c['on']} near={c['near'][:60]!r}")
            for d in (confirm_dom.get("dialogs") or [])[:5]:
                print(f"    弹窗: {d['text'][:150]!r} 按钮={[x['text'] for x in d['buttons']]}")
            clicks.append({"selector": sel, "probe_only": True})
            b.close()
            out = {
                "account": acct.name, "account_id": int(acct.id or 0),
                "appmsgid": appmsgid, "title": title, "mode": a.mode,
                "clicked": False, "click_and_probe": True, "precheck": pre,
                "before": before, "confirm_dom": confirm_dom,
                "clicks": clicks, "dialogs": dialogs, "captures": caps,
            }
            fp = f"logs/publish_probe_{ts}.json"
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
            print(f"\n完整留档: {fp}")
            print("  ★ 没有点任何确认按钮，不会发出去。把上面控制台里带"
                  "「通知」字样的那条 near 文案贴回来，即可定稿 selector。")
            return 0
        if not go:
            print("\n  (未点提交。确认标题无误后加 --go --i-understand 才会真发)")
        else:
            sel = SEL_PUBLISH if a.mode == "publish" else SEL_SEND
            el = pg.query_selector(sel)
            if el is None:
                print(f"  ✗ 找不到按钮 {sel}")
                b.close()
                return 1
            print(f"  → 点击 {sel} …")
            el.click()
            clicked = True
            pg.wait_for_timeout(int(a.wait) * 1000)
            after = pg.evaluate(INFO_JS)
            clicks.append({"selector": sel, "url_after": pg.url})
            pg.screenshot(path=f"logs/publish_probe_{ts}_after.png")

        b.close()

    out = {
        "account": acct.name, "account_id": int(acct.id or 0),
        "appmsgid": appmsgid, "title": title, "mode": a.mode,
        "clicked": clicked, "precheck": pre, "before": before, "after": after,
        "clicks": clicks, "dialogs": dialogs, "captures": caps,
    }
    fp = f"logs/publish_probe_{ts}.json"
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    print(f"\n== 抓到 {len(caps)} 条 masssend/appmsgpublish 记录 ==")
    for c in caps:
        print(f"  [{c['kind']}] {c.get('status', '')} {c['url'][:110]}")
        if c["kind"] == "request":
            keys = [kv.split("=", 1)[0] for kv in c["post"].split("&") if kv]
            print(f"    字段: {', '.join(keys[:20])}")
        else:
            print(f"    body: {c['body'][:200]}")
    if dialogs:
        print(f"  页面弹窗: {dialogs}")
    print(f"\n完整留档: {fp}")
    if not clicked:
        print("  ↑ 这是只读探针。要抓真实提交请求, 请确认标题后重新运行并加 "
              "--go --i-understand")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
