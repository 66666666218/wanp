"""抓取知乎发文章的真实请求（请求被 abort，不会真的发出去）。

★ 贴吧那次的教训：**不要按猜的路径去拦**。这里拦所有 POST/PUT/PATCH，
  无论打到哪个 host —— 漏网的代价是"真的发出去一篇文章"。
★ 顺序：先装拦截，再点发布。反过来就是真发。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import json  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402

#: 探测编辑器里有哪些输入区
JS_PROBE_DOM = r"""
() => {
  const out = {titles: [], editors: [], buttons: []};
  document.querySelectorAll('input,textarea').forEach(e => {
    const ph = e.getAttribute('placeholder') || '';
    const r = e.getBoundingClientRect();
    if (ph || (r.width > 200 && r.height > 20)) {
      out.titles.push({tag: e.tagName, ph, cls: (e.className||'').toString().slice(0,60),
                       x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width)});
    }
  });
  document.querySelectorAll('[contenteditable="true"]').forEach(e => {
    const r = e.getBoundingClientRect();
    out.editors.push({cls: (e.className||'').toString().slice(0,70),
                      x: Math.round(r.x), y: Math.round(r.y),
                      w: Math.round(r.width), h: Math.round(r.height)});
  });
  document.querySelectorAll('button,a,div[role=button]').forEach(e => {
    const t = (e.innerText || '').trim();
    if (t && t.length <= 6 && /发布|发表|预览|保存/.test(t)) {
      out.buttons.push({t, cls: (e.className||'').toString().slice(0,50)});
    }
  });
  return out;
}
"""

JS_FILL_TITLE = r"""
(title) => {
  const el = document.querySelector('textarea[placeholder*="标题"]')
          || document.querySelector('input[placeholder*="标题"]')
          || document.querySelector('.WriteIndex-titleInput textarea')
          || document.querySelector('textarea');
  if (!el) return 'no title input';
  const setter = Object.getOwnPropertyDescriptor(
      el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype
                                : window.HTMLInputElement.prototype, 'value').set;
  setter.call(el, title);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return 'ok';
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=6)
    ap.add_argument("--title", default="协议探针请忽略")
    ap.add_argument("--body", default="这是一条不会发出的测试内容，仅用于抓取接口。")
    ap.add_argument("--click", action="store_true",
                    help="真的去点发布（默认只探测 DOM，不点）")
    args = ap.parse_args()

    from app.infra.browser import open_session

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 {args.account} 不存在")
            return 3

    caught: list[dict] = []
    aborted: list[str] = []

    def on_route(route) -> None:
        req = route.request
        try:
            if req.method in ("POST", "PUT", "PATCH", "DELETE"):
                url = req.url
                # 埋点/监控的批量上报放行，它们不是业务写操作
                if any(k in url for k in ("/za/logs", "apm.zhihu.com",
                                          "zhihu-web-analytics", "sc-profiler",
                                          "/zbst/events")):
                    route.continue_()
                    return
                # ★ 草稿是私密的、可撤销的，放行它才能走完"建草稿→发布"链路；
                #   但 body 里一旦出现发布意图，依旧拦下并 abort。
                body = req.post_data or ""
                risky = ("publish" in body.lower()
                         or "published" in body.lower())
                # 草稿的建/存都放行：它们私密、可撤销；发布一律拦
                # 放行：建草稿 POST /api/articles/drafts、存正文 PATCH /api/articles/{id}/draft
                # 拦截：任何带 publish/published 的请求（双保险：路径 + body）
                allow_draft = ("/api/articles/drafts" in url
                               or ("/api/articles/" in url
                                   and req.method == "PATCH"
                                   and url.rstrip("/").endswith("/draft")))
                if allow_draft and not risky:
                    caught.append({
                        "method": req.method, "url": url, "allowed": True,
                        "headers": {k: v for k, v in req.all_headers().items()
                                    if k.lower().startswith(("x-", "content-"))},
                        "post_data": body,
                    })
                    route.continue_()
                    return
                caught.append({
                    "method": req.method,
                    "url": url,
                    "headers": {k: v for k, v in req.all_headers().items()
                                if k.lower().startswith(("x-", "content-"))},
                    "post_data": req.post_data,
                })
                aborted.append(f"{req.method} {url}")
                route.abort()          # ★ 绝不出网
                return
            route.continue_()
        except Exception:                            # noqa: BLE001
            try:
                route.abort()
            except Exception:                        # noqa: BLE001
                pass

    with open_session(acc, platform="zhihu") as s:
        # ★ 先装拦截，再碰任何按钮
        s.page.route("**/*", on_route)

        s.goto("https://zhuanlan.zhihu.com/write")
        s.human_pause(4.0, 5.5)

        dom = s.page.evaluate(JS_PROBE_DOM)
        print("=== 标题输入区 ===")
        for t in dom.get("titles", [])[:5]:
            print("  ", t)
        print("=== 可编辑区 ===")
        for t in dom.get("editors", [])[:5]:
            print("  ", t)
        print("=== 发布类按钮 ===")
        for t in dom.get("buttons", [])[:8]:
            print("  ", t)

        print("\n填入标题…")
        print("  ", s.page.evaluate(JS_FILL_TITLE, args.title))
        s.human_pause(0.8, 1.6)

        print("填正文…")
        try:
            box = s.page.locator(".public-DraftEditor-content").first
            box.click(timeout=8000)
            s.human_pause(0.4, 0.9)
            s.page.keyboard.type(args.body, delay=45)
            print("  已输入", len(args.body), "字")
        except Exception as exc:                     # noqa: BLE001
            print("  正文输入失败:", type(exc).__name__, exc)

        # 草稿保存是防抖的，多等一会儿让它触发
        s.human_pause(6.0, 8.0)

        if not args.click:
            print("\n（未 --click，停在填写后）")
            print(f"捕获 {len(caught)} 个请求，拦截 {len(aborted)} 个")
            for item in caught:
                tag = "放行" if item.get("allowed") else "拦截"
                print(f"  [{tag}] {item['method']} {item['url']}")
                body = item.get("post_data") or ""
                print(f"        body({len(body)}): {body[:400]}")
                print(f"        x-*: {sorted(item['headers'])}")
            if caught:
                Path("data/tmp/zhihu_publish_caught.json").write_text(
                    json.dumps(caught, ensure_ascii=False, indent=1),
                    encoding="utf-8")
                print("\n已存 data/tmp/zhihu_publish_caught.json")
            return 0

        print("\n点发布（写请求全部会被 abort）…")
        for t in dom.get("buttons", []):
            if t["t"] == "发布":
                try:
                    s.page.get_by_text("发布", exact=True).first.click(timeout=5000)
                except Exception as exc:             # noqa: BLE001
                    print("  点击失败:", exc)
                break
        s.human_pause(3.0, 4.5)

    print(f"\n=== 捕获 {len(caught)} 个请求 ===")
    for item in caught:
        print(f"\n{item['method']} {item['url']}")
        print(f"  x-* 头: {sorted(item['headers'])}")
        body = item["post_data"] or ""
        print(f"  body({len(body)}): {body[:500]}")
    if caught:
        Path("data/tmp/zhihu_publish_caught.json").write_text(
            json.dumps(caught, ensure_ascii=False, indent=1), encoding="utf-8")
        print("\n已存 data/tmp/zhihu_publish_caught.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
