"""探查 mp 后台「新建图文」编辑器页面结构（只读，不保存任何东西）。

用途: 建草稿接口 operate_appmsg 的字段组合没有公开文档, 各版本差异极大。
     靠猜只会浪费时间, 正确做法是打开真实编辑器页面, 看它长什么样、
     再用它自己发出的请求去对齐字段。

本工具不做保存动作, 只:
  1) 用已登录的 cookie 打开编辑器页
  2) 打印最终 URL(判断有没有被踢回登录页)
  3) 列出候选输入元素(标题输入框 / 正文可编辑区 / 隐藏 textarea)
  4) 把页面 HTML 存到 logs/ 供离线分析

用法:
    python tools/probe_editor.py [--headless]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from publishers.mp_session import MP, UA, session_from  # noqa: E402
from publishers import mp_store  # noqa: E402

# 编辑器页面的几种历史形态, 逐个试, 谁能打开算谁
EDITOR_URLS = [
    "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10",
    "/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&isNew=1&type=10",
    "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10&new_type=1",
]

# 这些选择器覆盖 UEditor / ProseMirror / 普通表单三种实现
WATCH = {
    "inputs": "input[type=text], input[type=hidden][id*=title]",
    "textareas": "textarea",
    "editable": "[contenteditable=true]",
    "iframes": "iframe",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", default="")
    ap.add_argument("--headless", action="store_true")
    a = ap.parse_args()

    acct = mp_store.get(a.account) if a.account else mp_store.default()
    if acct is None:
        print("  ✗ 没有可用号, 先 mplogin")
        return 1
    print(f"== 探查编辑器页面 ==  号: {acct.label}  bizuin={acct.bizuin}")

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print(f"  ✗ 需要 playwright: {e}")
        return 1

    os.makedirs("logs", exist_ok=True)
    out: dict = {"account": acct.name, "tries": []}

    with sync_playwright() as p:
        b = p.chromium.launch(headless=a.headless)
        ctx = b.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
        # 只给 mp.weixin.qq.com 注入 cookie
        ctx.add_cookies([
            {"name": k, "value": v, "domain": ".qq.com", "path": "/"}
            for k, v in acct.cookies.items()
        ])
        pg = ctx.new_page()

        # 顺手记录页面上所有往 operate_appmsg 的请求(哪怕只是页面自动发的)
        hits: list[dict] = []

        def on_req(req):
            if "operate_appmsg" in req.url or "appmsg_edit" in req.url:
                hits.append({
                    "method": req.method,
                    "url": req.url,
                    "post": (req.post_data or "")[:4000],
                    "ctype": req.headers.get("content-type", ""),
                })
        pg.on("request", on_req)

        for path in EDITOR_URLS:
            url = MP + path + f"&token={acct.token}&lang=zh_CN"
            item = {"path": path}
            try:
                resp = pg.goto(url, wait_until="domcontentloaded", timeout=45000)
                pg.wait_for_timeout(2500)
            except Exception as e:
                item["error"] = f"{type(e).__name__}: {e}"
                out["tries"].append(item)
                continue
            item["status"] = resp.status if resp else None
            item["final_url"] = pg.url
            item["title"] = pg.title()
            body = pg.content()
            item["login_page"] = ("action=login" in pg.url
                                  or "/cgi-bin/loginpage" in pg.url
                                  or "请登录" in body[:3000])
            item["html_len"] = len(body)
            # 结构统计
            for label, sel in WATCH.items():
                try:
                    els = pg.query_selector_all(sel)
                except Exception:
                    els = []
                brief = []
                for el in els[:12]:
                    try:
                        brief.append({
                            "tag": el.evaluate("e=>e.tagName.toLowerCase()"),
                            "id": el.get_attribute("id") or "",
                            "name": el.get_attribute("name") or "",
                            "cls": (el.get_attribute("class") or "")[:70],
                            "ph": el.get_attribute("placeholder") or "",
                            "vis": el.is_visible(),
                        })
                    except Exception:
                        pass
                item[label] = brief
            # 编辑器页偶有 iframe 承载正文, 单独挖一层
            if item.get("iframes"):
                item["frame_urls"] = [f.url for f in pg.frames][:8]
            out["tries"].append(item)
            if not item["login_page"] and item["html_len"] > 8000:
                # 这个形态能打开, 存一份完整 HTML 供离线分析, 不再试其它形态
                hp = f"logs/mp_editor_{int(time.time())}.html"
                with open(hp, "w", encoding="utf-8") as f:
                    f.write(body)
                item["saved_html"] = hp
                pg.screenshot(path=hp.replace(".html", ".png"), full_page=False)
                item["saved_png"] = hp.replace(".html", ".png")
                break

        out["captured_requests"] = hits
        b.close()

    p = f"logs/mp_editor_probe_{int(time.time())}.json"
    with open(p, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    for it in out["tries"]:
        print(f"\n-- {it['path']}")
        print(f"   status={it.get('status')} login={it.get('login_page')} "
              f"html={it.get('html_len')} err={it.get('error','')}")
        print(f"   final={str(it.get('final_url'))[:110]}")
        for label in ("inputs", "textareas", "editable", "iframes"):
            v = it.get(label) or []
            if v:
                print(f"   {label}({len(v)}): " + ", ".join(
                    f"{x['tag']}#{x['id'] or x['cls'][:16]}" for x in v[:6]))
        if it.get("saved_html"):
            print(f"   ★ 已存 {it['saved_html']} / {it.get('saved_png')}")
    print(f"\n探查结果: {p}")
    if out["captured_requests"]:
        print(f"抓到 {len(out['captured_requests'])} 条 appmsg 相关请求(见 json)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
