"""运营台的**边界与常见坑**探测（临时工具）。

    python tools/ui_test2.py http://127.0.0.1:8795/

专挑"平时不点、出事很难查"的地方：
  窄屏横向溢出 / 连点撤销 / 刷新后能否接上正在跑的一轮 /
  第二个标签页同时启动一轮 / 日报选择是否被 tab 切换重置 /
  空库时的空状态 / 日志暂停是否真的停。
"""

from __future__ import annotations

import sys

from playwright.sync_api import sync_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8795/"
ok = fail = 0
bad: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> bool:
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✓ {label}" + (f"  [{detail}]" if detail else ""))
    else:
        fail += 1
        print(f"  ✗ {label}" + (f"  [{detail}]" if detail else ""))
        bad.append(label + (f" — {detail}" if detail else ""))
    return cond


def main() -> int:
    with sync_playwright() as p:
        b = p.chromium.launch()

        print("\n— 窄屏（900px）横向溢出 —")
        pg = b.new_page(viewport={"width": 900, "height": 900})
        pg.on("dialog", lambda d: d.accept())
        pg.goto(URL, wait_until="networkidle")
        pg.wait_for_timeout(1000)
        w, sw = pg.evaluate("[window.innerWidth, document.body.scrollWidth]")
        check(sw <= w + 2, "900px 下页面不横向溢出", f"scrollWidth={sw} vs {w}")
        for tab, pane in (("pool", "#poolTbl"), ("block", "#blockTbl"), ("targets", "#targetTbl")):
            pg.click(f'#tabs button[data-tab="{tab}"]')
            pg.wait_for_timeout(600)
            pw = pg.evaluate(f"document.querySelector('{pane}').scrollWidth")
            cw = pg.evaluate(f"document.querySelector('{pane}').clientWidth")
            check(pw <= cw + 2 or pg.evaluate(f"getComputedStyle(document.querySelector('{pane}').parentElement).overflow") in ("auto", "scroll"),
                  f"{tab} 表格不把页面撑宽", f"{pw} vs {cw}")
        pg.close()

        print("\n— 连点「撤销」两次 —")
        pg = b.new_page(viewport={"width": 1440, "height": 960})
        errs: list[str] = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("dialog", lambda d: d.accept())
        pg.goto(URL, wait_until="networkidle")
        pg.click('#tabs button[data-tab="block"]')
        pg.wait_for_timeout(700)
        n0 = pg.locator("#blockTbl tbody tr").count()
        btn = pg.locator("#blockTbl button").first
        btn.click()
        try:
            btn.click(timeout=1500)          # 第二次：元素可能已经没了
        except Exception:
            pass                              # 拿不到元素是**正常**的
        pg.wait_for_timeout(1500)
        n1 = pg.locator("#blockTbl tbody tr").count()
        check(n1 == n0 - 1, "连点只删一条（幂等）", f"{n0} → {n1}")
        check(not errs, "连点无未捕获异常", "；".join(errs[:2]) if errs else "0 条")

        print("\n— 日报：切 tab 后选择是否保留 —")
        pg.click('#tabs button[data-tab="report"]')
        pg.wait_for_timeout(800)
        opts = pg.locator("#repPick option").count()
        if opts >= 2:
            second = pg.locator("#repPick option").nth(1).get_attribute("value")
            pg.select_option("#repPick", second)
            pg.wait_for_timeout(600)
            shown = pg.locator("#repPick").input_value()
            pg.click('#tabs button[data-tab="pool"]')
            pg.wait_for_timeout(300)
            pg.click('#tabs button[data-tab="report"]')
            pg.wait_for_timeout(800)
            after = pg.locator("#repPick").input_value()
            check(after == shown, "切 tab 回来仍停在原来那份日报", f"{shown} → {after}")
        else:
            check(True, "只有一份日报（跳过）", f"{opts} 份")

        print("\n— 日志：暂停是否真的停 —")
        pg.click('#tabs button[data-tab="log"]')
        pg.wait_for_timeout(900)
        pg.click("#logPause")
        t1 = pg.locator("#fileLog").inner_text()[:200]
        pg.wait_for_timeout(5000)
        t2 = pg.locator("#fileLog").inner_text()[:200]
        check(t1 == t2, "暂停后内容不再增长")
        check(pg.locator("#logPause").inner_text() == "继续", "按钮文案切成「继续」")

        print("\n— 第二个标签页同时启动一轮 —")
        p2 = b.new_page(viewport={"width": 1200, "height": 800})
        p2.on("dialog", lambda d: d.accept())
        p2.goto(URL, wait_until="networkidle")
        p2.select_option("#stages", "retire")
        p2.click("#runBtn")
        p2.wait_for_timeout(300)
        tok = p2.evaluate("TOKEN")
        # ⚠️ 必须**同时**打两枪，不能"点完等 300ms 再打第二枪"：
        #    只跑 retire 的一轮本身可能几十毫秒就结束了（旧版环境里跑得慢、
        #    干净环境里快得多）⇒ 那一枪撞上的是"已结束"，返回 200 完全正确，
        #    却会被判成"并发没拦住"。同时打两枪才是在测**护栏**而不是测**速度**。
        r1 = p2.evaluate("""async (t) => {
            const post = () => fetch('/api/run', {method:'POST',
                headers:{'Content-Type':'application/json','X-QQ-Token':t},
                body: JSON.stringify({dry_run:true, stages:'retire'})});
            const rs = await Promise.all([post(), post()]);
            return rs.map(r => r.status).sort();
        }""", tok)
        codes = r1
        check(409 in codes and codes.count(200) <= 1,
              "并发启动只放行一个（另一个 409）", f"HTTP {codes}")
        # 等它跑完
        for _ in range(40):
            p2.wait_for_timeout(500)
            if "完成" in p2.locator("#runState").inner_text():
                break

        print("\n— 概览接口在库为空时的形状 —")
        shape = p2.evaluate("""async () => {
            const r = await fetch('/api/overview'); const j = await r.json();
            return Object.keys(j.data || {}).sort();
        }""")
        check("today" in shape and "pool" in shape, "overview 结构完整", ",".join(shape))

        b.close()

    print(f"\n{'=' * 52}\n  通过 {ok} 项，失败 {fail} 项")
    for x in bad:
        print("   -", x)
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
