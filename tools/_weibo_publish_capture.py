# -*- coding: utf-8 -*-
"""抓微博真实发布请求(浏览器里发一条,记录它到底怎么发的)。

为什么不再猜参数(2026-11-10):
  m.weibo.cn 的 update 接口对任何内容都回 `errno=100006 请求非法`,
  PC 域 `weibo.com/ajax/statuses/update` 又报 `invalid csrf token` ——
  而同样的 cookie 下两个 token 表现还不一样。继续猜下去只会越猜越远。

  正路:让浏览器自己发一条,把 URL / Content-Type / postData / headers
  原样抓下来。**看到的就是平台认的**。

⚠️ 这个脚本会真发一条微博(内容写死在中性短句里),不是只读工具。
"""
from __future__ import annotations

import json
import sys

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

TEXT = "跨考的资料越整越多,慢慢来吧。"


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)

    captured: list[dict] = []

    with open_session(acc, platform="weibo", headless=False) as s:
        def on_req(req):
            if "statuses/update" in req.url or "statuses/upload" in req.url:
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
                    "url": req.url, "method": req.method,
                    "content_type": h.get("content-type", ""),
                    "x_xsrf": h.get("x-xsrf-token", "")[:16] + "…",
                    "referer": h.get("referer", "")[:70],
                    "body": (body or "")[:300],
                })

        s.page.on("request", on_req)
        if not s.goto("https://weibo.com/"):
            print("✗ 首页打不开")
            return 2
        s.human_pause(4.0, 5.0)

        # 发布框:PC 首页顶部的 textarea(placeholder 随版本变,按标签取第一个可见的)
        try:
            box = s.page.locator("textarea").first
            box.click(timeout=8000)
            s.human_pause(0.6, 1.0)
            box.type(TEXT, delay=60)
            print(f"[1] 已填入:{TEXT}")
        except Exception as exc:  # noqa: BLE001
            print(f"✗ 找不到发布框:{type(exc).__name__} {str(exc)[:100]}")
            s.page.screenshot(path="data/screens/weibo_compose_fail.png")
            return 3

        s.human_pause(1.2, 1.8)
        sent = False
        for label in ("发送", "发布", "评论"):
            try:
                btn = s.page.get_by_text(label, exact=True).first
                if btn.count():
                    btn.click(timeout=6000)
                    print(f"[2] 已点击「{label}」")
                    sent = True
                    break
            except Exception:  # noqa: BLE001
                continue
        if not sent:
            print("✗ 没找到发送按钮")
            s.page.screenshot(path="data/screens/weibo_compose_fail.png")
            return 4

        s.human_pause(5.0, 6.0)
        s.page.screenshot(path="data/screens/weibo_publish_after.png")

    if not captured:
        print("✗ 没抓到 statuses/update 请求(可能没发出去)")
        return 5
    print(f"[3] 抓到 {len(captured)} 个发布请求:")
    for i, c in enumerate(captured, 1):
        print(f"  --- #{i}")
        for k, v in c.items():
            print(f"      {k}: {v}")
    with open("data/weibo_publish_capture.json", "w", encoding="utf-8") as f:
        json.dump(captured, f, ensure_ascii=False, indent=2)
    print("[4] 落盘 data/weibo_publish_capture.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
