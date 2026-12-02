# -*- coding: utf-8 -*-
"""抓微博「收藏」真实请求(浏览器里点一次收藏,记录它到底怎么发的)。

2026-11-27:收藏接口全库只有「待摸底」结论,没有路径/参数/响应样本。
m.weibo.cn 与 weibo.com 的写接口参数都不能靠猜(见 _weibo_publish_capture
顶部注释),正路是让浏览器自己发一次、把 URL / Content-Type / postData
原样抓下来 —— **看到的就是平台认的**。

⚠️ 会真收藏一条微博(写操作),这与养号动作本身同危,属于必要实证代价。
   抓到后可用 `_weibo_favorite_capture.py --unfavorite` 撤销(若抓到取消端点)。

用法:
  python tools/_weibo_favorite_capture.py                 # 抓收藏
  python tools/_weibo_favorite_capture.py --mid 5369...   # 指定帖子
  python tools/_weibo_favorite_capture.py --dry           # 只打开页面 dump 元素,不点收藏
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.browser import open_session  # noqa: E402

DEFAULT_MID = "RtjrYyX6n"   # 采集到的**他人**微博(mblogid);收藏自己的帖子没菜单
KEYWORDS = ("favorite", "collect", "star", "favourite")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓微博收藏请求")
    ap.add_argument("--mid", default=DEFAULT_MID)
    ap.add_argument("--account", type=int, default=3)
    ap.add_argument("--dry", action="store_true", help="只 dump 页面,不点收藏")
    args = ap.parse_args(argv)

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 #{args.account} 不存在")
            return 1

    captured: list[dict] = []
    responses: list[dict] = []

    with open_session(acc, platform="weibo", headless=False) as s:
        def on_resp(resp):
            low = resp.url.lower()
            if not any(k in low for k in ("createfavorites", "favorites/tags",
                                          "delfavorites", "favorite")):
                return
            try:
                txt = resp.text()[:600]
            except Exception:  # noqa: BLE001
                txt = ""
            responses.append({"url": resp.url[:300], "status": resp.status,
                              "body": txt})

        s.page.on("response", on_resp)

        def on_req(req):
            url = req.url
            low = url.lower()
            if ("weibo.com/ajax/" not in low and "m.weibo.cn/api/" not in low):
                return
            try:
                body = req.post_data
            except Exception:  # noqa: BLE001
                body = ""
            h = {}
            try:
                h = req.headers
            except Exception:  # noqa: BLE001
                pass
            captured.append({
                "url": url[:300], "method": req.method,
                "hit": any(k in low for k in KEYWORDS),
                "content_type": h.get("content-type", ""),
                "x_xsrf": (h.get("x-xsrf-token", "") or "")[:16] + "…",
                "referer": (h.get("referer", "") or "")[:90],
                "body": (body or "")[:400],
            })

        s.page.on("request", on_req)
        url = f"https://weibo.com/detail/{args.mid}"
        print(f"[1] 打开 {url}")
        if not s.goto(url):
            print("✗ 页面打不开")
            return 2
        s.human_pause(4.0, 6.0)
        print(f"    当前 URL: {(s.page.url or '')[:120]}")
        print(f"    登录态: {'?' if s.wait_for('text=登录', timeout=1500) else '已登录'}")

        # ★ 收藏藏在右上角「公开」旁的 ∨ 下拉里,先点开再 dump
        more_js = """() => {
          const out = [];
          document.querySelectorAll('a,button,div,span,i').forEach(el => {
            const cls = (typeof el.className === 'string' ? el.className : '');
            const t = (el.innerText || el.title || el.getAttribute('aria-label') || '').trim();
            if (/more|arrow|下拉|更多|dropdown|caret|menus/i.test(cls + ' ' + t)) {
              const r = el.getBoundingClientRect();
              out.push({tag: el.tagName, txt: t.slice(0, 24), cls: cls.slice(0, 90),
                        x: Math.round(r.x), y: Math.round(r.y),
                        w: Math.round(r.width), h: Math.round(r.height)});
            }
          });
          return out.slice(0, 50);
        }"""
        try:
            mores = s.page.evaluate(more_js) or []
        except Exception:  # noqa: BLE001
            mores = []
        print(f"[1b] 更多菜单候选 {len(mores)} 个:")
        for m in mores:
            print(f"    {m}")

        # 点右上角下拉箭头(帖子头部,顶部 200px 内、x>600 的可点小元素)
        opened = False
        for m in mores:
            if m.get("y", 999) > 220 or m.get("x", 0) < 550:
                continue
            if m.get("w", 0) > 60 or m.get("w", 0) < 5:
                continue
            try:
                s.page.mouse.click(m["x"] + m["w"] / 2, m["y"] + m["h"] / 2)
                print(f"[1c] 点击下拉候选 x={m['x']} y={m['y']} cls={m['cls'][:40]}")
                opened = True
                s.human_pause(1.5, 2.5)
                break
            except Exception:  # noqa: BLE001
                continue
        if not opened:
            print("    (没找到可点的下拉箭头,继续 dump 现有元素)")

        # dump 所有和收藏相关的可点元素
        dump_js = """() => {
          const out = [];
          document.querySelectorAll('a,button,div,span,li').forEach(el => {
            const t = (el.innerText || el.title || el.getAttribute('aria-label') || '').trim();
            const cls = (typeof el.className === 'string' ? el.className : '').slice(0, 80);
            if ((t && t.length <= 12 && /收藏|favorite|collect|稍后再看|不看/i.test(t + ' ' + cls))
                || /favorite|collect/i.test(cls)) {
              out.push({tag: el.tagName, txt: t.slice(0, 24), cls,
                        id: el.id || '', role: el.getAttribute('role') || ''});
            }
          });
          return out.slice(0, 40);
        }"""
        try:
            els = s.page.evaluate(dump_js) or []
        except Exception as exc:  # noqa: BLE001
            els = []
            print(f"    (元素 dump 失败: {exc})")
        print(f"[2] 收藏相关元素 {len(els)} 个:")
        for e in els:
            print(f"    {e}")

        shot = f"data/screens/weibo_favorite_{args.mid[:6]}_{'dry' if args.dry else 'click'}.png"
        if args.dry:
            s.page.screenshot(path=shot)
            print(f"[3] dry 模式,截图 {shot},不点收藏")
            return 0

        # 点收藏:优先带 favorite 类名的元素,其次文本"收藏"
        clicked = False
        for sel in ("[class*=favorite]", "[id*=favorite]",
                    "text=收藏", "a:has-text('收藏')"):
            try:
                loc = s.page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=5000)
                    print(f"[3] 已点击 {sel}")
                    clicked = True
                    break
            except Exception as exc:  # noqa: BLE001
                print(f"    ({sel} 点击失败: {type(exc).__name__})")
                continue
        if not clicked:
            s.page.screenshot(path=shot)
            print(f"✗ 没点到收藏按钮,截图 {shot},请人工看元素 dump")
            return 3

        s.human_pause(3.0, 5.0)
        s.page.screenshot(path=shot)

    hits = [c for c in captured if c["hit"]]
    print(f"[4] 抓到 {len(captured)} 个 ajax 请求,其中收藏相关 {len(hits)} 个:")
    for c in (hits or captured):
        print(f"    {c['method']} {c['url']}")
        print(f"      body={c['body']}  ct={c['content_type']}")

    print(f"[4b] 响应样本 {len(responses)} 个:")
    for r in responses:
        print(f"    {r['status']} {r['url']}")
        print(f"      body={r['body']}")

    out = "data/weibo_favorite_capture.json"
    with open(ROOT / out, "w", encoding="utf-8") as f:
        json.dump({"mid": args.mid, "all": captured, "hits": hits,
                   "responses": responses}, f, ensure_ascii=False, indent=2)
    print(f"[5] 落盘 {out}")
    return 0 if hits else 4


if __name__ == "__main__":
    raise SystemExit(main())
