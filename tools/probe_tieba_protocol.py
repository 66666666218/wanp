# -*- coding: utf-8 -*-
"""贴吧发帖协议参数探针 —— **零风险 dump 真实请求**(2026-11-12)。

## 为什么先做这个,而不是直接逆 _BSK

纯协议发帖要过的参数不止一个:`tbs` / `_BSK` / `mouse_pwd`(三件套)/
`fp`。公开情报里 `mouse_pwd` 的算法已经很清楚,但 `_BSK` 的**输入到底
含不含动态行为**没人说清楚 —— 这决定了"逆一次就能复用"还是"每次都要
在真浏览器里现取"。

而这两条路的工程量差一个量级。所以先拿一次真实请求,把参数摊开看清楚,
再决定逆到什么程度。**别在没看清参数的情况下写逆向代码。**

## 怎么做到"真点发布但不发出去"

`page.route` 拦截 `/f/commit/thread/add`,在 handler 里把
`request.post_data` 抄下来,然后 `route.abort()` ——
请求在**离开发出阶段之前**就被掐断,服务端一条都收不到。

比"点完再删帖"安全得多:没有真实发帖,就没有真实风控记录。
抓完按 Esc 收起编辑器,页面回到吧页。

## 用法

    python tools/probe_tieba_protocol.py --account 4 --forum 考研吧

产物:`data/tieba_proto_probe.json`(完整参数) + 控制台摘要。
**这个文件含账号 cookie 派生的 fp 值,不要外发。**
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from urllib.parse import parse_qsl, quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.adapters.tieba import (  # noqa: E402
    _EDITOR_CHECK_MS, _SUBMIT_SELECTORS, _TITLE_SELECTORS, _BODY_SELECTORS,
    _ENTRY_SELECTORS, _editor_open, _slider_hit)
from app.infra.browser import first_hit, open_session  # noqa: E402

#: 发主题帖的真实接口。★ 2026-11-12 实测纠正:不是老资料里的
#: `/f/commit/thread/add`,新版是 **`/c/c/thread/add_pc`**。
#: 这个纠正的代价很大 —— 第一版探针只拦 `/f/commit/thread/add`,
#: 于是 `add_pc` 那条被"放行"了两次,两条测试帖真的发了出去。
#: 教训:**"没截到"不等于"没发出",只按猜测的路径去拦等于没拦。**
_ADD_API_HINTS = ("/c/c/thread/add_pc", "/f/commit/thread/add")

#: 抓包用的占位内容。**不发出去**,只为了通过前端校验、触发参数生成。
_TITLE = "参数探针请忽略"
_BODY = "这是一次本地参数采集,请求已在中途截断,不会出现在贴吧。"


def _dump(path: str, payload: dict) -> None:
    """写盘。权限尽量收紧 —— 里面有从 cookie 派生的指纹。"""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass                        # Windows 下 chmod 语义有限,失败不算错


def main() -> int:
    ap = argparse.ArgumentParser(description="贴吧发帖协议参数探针(不发帖)")
    ap.add_argument("--account", type=int, required=True, help="账号 id")
    ap.add_argument("--forum", required=True, help="吧名,如 考研吧")
    ap.add_argument("--out", default="data/tieba_proto_probe.json")
    ap.add_argument("--timeout", type=int, default=60,
                    help="等发布的秒数(默认 60)")
    ap.add_argument("--confirm", action="store_true",
                    help="确认要点「发布」(请求会被拦下,但必须显式声明)")
    args = ap.parse_args()

    from app.db.database import get_session_factory
    from app.db.models import Account

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 #{args.account} 不存在")
            return 2
        if acc.platform != "tieba":
            print(f"✗ 账号 #{args.account} 不是贴吧号({acc.platform})")
            return 2
        label = acc.nickname or acc.label

    caught: dict = {}
    page_tbs = ""
    #: 所有 POST 的 URL 与是否被截断 —— 用来在"没截到目标"时看清真接口。
    #: 2026-11-12 第一次跑就吃这个亏:只拦 /f/commit/thread/add,结果 60s
    #: 一无所获,分不清"路径变了"还是"前端把它拦住了"。先看见,再谈拦。
    seen_posts: list[dict] = []

    def _on_route(route) -> None:
        """只截"发布"这一条,其余请求原样放行。

        判据故意放宽到「POST 且 URL 含 commit」:贴吧主题帖的实际路径可能
        是 `/f/commit/thread/add`,也可能被前端改到别的 commit 端点。先让
        它自己暴露出来,不要预设。
        """
        try:
            req = route.request
            url = req.url
            if req.method.upper() != "POST":
                route.continue_()
                return
            if not any(h in url for h in _ADD_API_HINTS):
                seen_posts.append({"url": url, "aborted": False})
                route.continue_()
                return
            raw = req.post_data or ""
            fields = dict(parse_qsl(raw, keep_blank_values=True))
            caught.update({
                "url": url,
                "method": req.method,
                "headers": dict(req.headers),
                "post_data_raw": raw,
                "fields": fields,
                # 只记长度,不记值 —— 控制台日志别把 fp/BSK 抄进 logs/
                "field_sizes": {k: len(v) for k, v in fields.items()},
            })
            seen_posts.append({"url": url, "aborted": True})
            print(f"\n✓ 已截获 {req.method} {url.split('?')[0]}")
            print(f"  参数 {len(fields)} 个:{', '.join(fields)}")
        except Exception as exc:                     # noqa: BLE001
            caught["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            # ★ 无论抄没抄到,都必须 abort —— 这才是"零风险"的全部含义
            try:
                route.abort()
            except Exception:                        # noqa: BLE001
                pass

    print(f"账号:{label}  目标吧:{args.forum}")
    with open_session(acc, platform="tieba") as s:
        url = f"https://tieba.baidu.com/f?kw={quote(args.forum)}"
        if not s.goto(url):
            print("✗ 吧页打不开(出口/网络问题,与账号无关)")
            return 3
        s.human_pause(1.0, 2.0)
        if _slider_hit(s):
            print("✗ 被百度安全验证墙盖住 —— 先换干净出口,别在这里试")
            return 4

        # 开编辑器(与适配器同一套选择器,不另起一份)
        opened = False
        for sel in _ENTRY_SELECTORS:
            try:
                if not s.wait_for(sel, timeout=4000):
                    continue
                s.page.click(sel)
                s.human_pause(1.0, 2.0)
                if _editor_open(s, timeout=8000):
                    opened = True
                    break
            except Exception:                        # noqa: BLE001
                continue
        if not opened:
            print("✗ 编辑器没打开(今天的修复已经在判这个:没开就不要往下走)")
            s.screenshot("proto-probe-no-editor")
            return 5
        print("✓ 编辑器已开")

        # 选吧:预选模式直接过,通用模式走搜索下拉
        try:
            if s.page.is_visible("input[placeholder='选择吧']"):
                s.page.click("input[placeholder='选择吧']")
                s.human_pause(0.3, 0.8)
                s.page.fill("input[placeholder='选择吧']", args.forum)
                s.human_pause(0.8, 1.5)
                s.page.keyboard.press("Enter")
                s.human_pause(0.6, 1.2)
        except Exception as exc:                     # noqa: BLE001
            print(f"! 选吧步骤异常(可能本来就是预选模式):{exc}")

        tsel = first_hit(s, _TITLE_SELECTORS, timeout=_EDITOR_CHECK_MS)
        if not tsel:
            print("✗ 编辑器在,但标题框没命中 —— 先校准选择器,别急着逆协议")
            s.screenshot("proto-probe-no-title")
            return 6
        s.human_type(tsel, _TITLE)
        s.human_pause(0.3, 0.8)
        bsel = first_hit(s, _BODY_SELECTORS, timeout=_EDITOR_CHECK_MS)
        if bsel:
            s.human_type(bsel, _BODY)
        s.move_mouse()
        s.human_pause(0.8, 1.6)

        # ★ 先装拦截,再点发布 —— 顺序反了就是真发帖
        #   拦全部请求,只对"POST + commit"截断,其余放行:这样页面自身的
        #   校验逻辑照常运行,我们能看见它到底把请求发去了哪里。
        s.page.route("**/*", _on_route)
        # tbs 一般挂在页面全局对象上,发布前顺手取一份做对照
        try:
            page_tbs = s.page.evaluate(
                "() => (window.PageData && window.PageData.tbs) || "
                "(window.tbs) || ''")
        except Exception:                            # noqa: BLE001
            page_tbs = ""
        btn = first_hit(s, _SUBMIT_SELECTORS, timeout=3000)
        if not btn:
            print("✗ 没找到发布按钮")
            s.screenshot("proto-probe-no-submit")
            return 7
        if not args.confirm:
            # ★ 2026-11-12 立的硬保险:第一次跑这个工具时,拦截规则写错了路径,
            #   点下去的那两条请求被"放行"、帖子真的发了出去。**只靠"我拦住了"
            #   这句话是不够的**,必须让人显式确认"我现在要点发布"。
            print("\n! 已到「填好内容、停在发布按钮前」这一步。")
            print("  要真的点下去(请求仍会被截断),加 --confirm 重跑。")
            print("  默认停在这里 = 零风险。")
            s.screenshot("proto-probe-ready")
            return 0
        print("→ 点发布(请求会被截断,不会真的发出)")
        s.page.click(btn)

        t0 = time.time()
        while time.time() - t0 < args.timeout and not caught:
            s.human_pause(0.4, 0.9)
        # 没截到时把页面上的提示抄下来 —— 前端校验(选吧/内容太短)会写在红框里,
        # 那才是"为什么没发请求"的答案
        tip = ""
        if not caught:
            try:
                tip = s.page.evaluate(
                    "() => { const els = document.querySelectorAll("
                    "'[class*=error],[class*=tip],[class*=warn],.dialog-tip');"
                    " return Array.from(els).map(e => (e.textContent||'').trim())"
                    ".filter(Boolean).slice(0, 5).join(' | '); }") or ""
            except Exception:                        # noqa: BLE001
                tip = ""
            s.screenshot("proto-probe-no-request")
        # 收起编辑器,别留个半开的弹窗
        try:
            s.page.keyboard.press("Escape")
            s.human_pause(0.3, 0.8)
            s.page.keyboard.press("Escape")
        except Exception:                            # noqa: BLE001
            pass

    if not caught:
        print(f"✗ {args.timeout}s 内没截到 commit 请求")
        if tip:
            print(f"  页面前端提示:{tip}")
        if seen_posts:
            print(f"  期间发生的 POST({len(seen_posts)} 条),看清它发去了哪:")
            for it in seen_posts[:12]:
                print(f"    {it['url'][:120]}")
        else:
            print("  一条 POST 都没有 —— 前端在本地就把发布拦住了"
                  "(选吧/字数/权限校验),根本没走到网络")
        return 8

    # tbs 对照值:发布页面上取到的那份(进了拦截器就是同一个页面的)
    caught["page_tbs"] = page_tbs

    _dump(args.out, caught)
    print(f"\n✓ 已写入 {args.out}")
    print("\n--- 参数摘要 ---")
    for k, n in sorted(caught["field_sizes"].items(), key=lambda x: -x[1]):
        print(f"  {k:<20} {n:>5} 字符")
    print(f"\n请求头里值得注意的:"
          f"{[h for h in caught['headers'] if h.lower() in ('referer','x-requested-with','content-type')]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
