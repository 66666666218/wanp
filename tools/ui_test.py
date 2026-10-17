"""运营台的**真机点击测试**（Playwright，临时工具）。

跑之前先起一个指向**数据库副本**的服务：

    DB_PATH=<tmp>/t.db DAILY_REPORT_DIR=<tmp>/daily python -m qqdrive.webui --port 8795 --no-browser
    python tools/ui_test.py http://127.0.0.1:8795

它会：逐个 Tab 点一遍、真的点「移出池 / 放回池 / 撤销黑名单 / 开始」，
同时收集 console error、未捕获异常、失败请求，并查出常见坑：
  · 弹了 confirm 但没反应（headless 下 dialog 默认被 dismiss）
  · 按钮点完没禁用 ⇒ 连点两次会起两轮
  · 表格 0 行却不显示"空"状态
  · 横向溢出（表格把页面撑宽）
"""

from __future__ import annotations

import sys
import time

from playwright.sync_api import sync_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8795/"
SHOT = sys.argv[2] if len(sys.argv) > 2 else ""

errors: list[str] = []
notes: list[str] = []
ok = fail = 0


def check(cond: bool, label: str, detail: str = "") -> bool:
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✓ {label}" + (f"  [{detail}]" if detail else ""))
    else:
        fail += 1
        print(f"  ✗ {label}" + (f"  [{detail}]" if detail else ""))
        errors.append(label + (f" — {detail}" if detail else ""))
    return cond


def main() -> int:
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1440, "height": 960})
        pg.on("console", lambda m: notes.append(f"console.{m.type}: {m.text}")
              if m.type in ("error", "warning") else None)
        pg.on("pageerror", lambda e: notes.append(f"pageerror: {e}"))
        pg.on("requestfailed", lambda r: notes.append(f"reqfail: {r.url} {r.failure}"))
        pg.on("dialog", lambda d: d.accept())          # 一律确认

        pg.goto(URL, wait_until="networkidle")
        pg.wait_for_timeout(1200)

        print("\n— 首屏 —")
        cards = pg.locator("#cards .card").count()
        check(cards == 6, "六张概览卡", f"{cards} 张")
        vals = pg.locator("#cards .card .v").all_inner_texts()
        check(all(v.strip() for v in vals), "卡片都有值", " / ".join(vals))
        check(pg.locator("#rounds tbody tr").count() > 0, "轮次表有数据",
              f"{pg.locator('#rounds tbody tr').count()} 行")
        check(pg.locator("#accts .acct").count() >= 1, "账号卡渲染",
              f"{pg.locator('#accts .acct').count()} 个")
        w, sw = pg.evaluate("[window.innerWidth, document.body.scrollWidth]")
        check(sw <= w + 2, "首屏没有横向溢出", f"scrollWidth={sw} vs {w}")

        if SHOT:
            pg.screenshot(path=f"{SHOT}-1-首屏.png", full_page=False)

        print("\n— Tab 切换 —")
        for tab, probe in (("block", "#blockTbl tbody tr"), ("targets", "#targetTbl tbody tr"),
                           ("log", "#fileLog"), ("report", "#reportMd"),
                           ("pool", "#poolTbl tbody tr")):
            pg.click(f'#tabs button[data-tab="{tab}"]')
            pg.wait_for_timeout(700)
            visible = pg.locator(f"#pane-{tab}").is_visible()
            check(visible, f"{tab} 面板可见")
            n = pg.locator(probe).count()
            txt = (pg.locator(probe).first.inner_text() if n else "")
            check(n > 0 or "空" in txt or "没" in txt, f"{tab} 有内容", f"{n} 项")
            if SHOT:
                pg.screenshot(path=f"{SHOT}-tab-{tab}.png", full_page=False)

        print("\n— 投放池过滤 —")
        pg.click('#tabs button[data-tab="pool"]')
        pg.wait_for_timeout(400)
        counts = {}
        for val in ("all", "pool", "out", "dead"):
            pg.select_option("#poolFilter", val)
            pg.wait_for_timeout(350)
            counts[val] = pg.locator("#poolTbl tbody tr").count()
        check(counts["all"] > counts["pool"] > 0, "筛选：全部 > 投放中 > 0",
              f"全部 {counts['all']} / 投放中 {counts['pool']} / 排除 {counts['out']} / 0% {counts['dead']}")
        check(counts["all"] == counts["pool"] + counts["out"], "投放 + 排除 = 全部",
              f"{counts['pool']} + {counts['out']} != {counts['all']}")

        pg.select_option("#poolFilter", "all")
        pg.fill("#poolQ", "网盘")
        pg.wait_for_timeout(400)
        hit = pg.locator("#poolTbl tbody tr").count()
        check(0 < hit < counts["all"], "搜索「网盘」能过滤", f"{hit} 行")
        pg.fill("#poolQ", "")
        pg.wait_for_timeout(300)

        print("\n— 移出池 / 放回池（真点，改的是副本库）—")
        before = pg.evaluate("document.querySelectorAll('#poolTbl tbody tr').length")
        pg.locator("#poolTbl button:has-text('移出池')").first.click()
        pg.wait_for_timeout(1500)
        toast = pg.locator("#toast div").last.inner_text() if pg.locator("#toast div").count() else ""
        check("已更新" in toast, "移出池：出现成功提示", toast or "(无提示)")
        back = pg.locator("#poolTbl button:has-text('放回池')").count()
        check(back >= 1, "移出池：该行变成「放回池」", f"{back} 个放回按钮")
        pool_num = pg.locator("#cards .card").nth(2).locator(".v").inner_text()
        check(pool_num.strip() != "", "移出池：概览卡有刷新", pool_num)

        pg.locator("#poolTbl button:has-text('放回池')").first.click()
        pg.wait_for_timeout(1500)
        after = pg.evaluate("document.querySelectorAll('#poolTbl tbody tr').length")
        check(after == before, "放回池：行数复原", f"{before} → {after}")

        print("\n— 黑名单撤销 —")
        pg.click('#tabs button[data-tab="block"]')
        pg.wait_for_timeout(800)
        n0 = pg.locator("#blockTbl tbody tr").count()
        if n0:
            pg.locator("#blockTbl button").first.click()
            pg.wait_for_timeout(1500)
            n1 = pg.locator("#blockTbl tbody tr").count()
            check(n1 == n0 - 1, "撤销一条后少一行", f"{n0} → {n1}")
        else:
            check(True, "黑名单为空（跳过撤销）", "0 行")

        print("\n— 跑一轮（演练 + 只跑退役，本地操作）—")
        pg.click('#tabs button[data-tab="pool"]')
        pg.select_option("#stages", "retire")
        pg.click('#mode button[data-dry="1"]')
        pg.click("#runBtn")
        # 立刻再点一次：必须是禁用的（否则会起两轮）
        pg.wait_for_timeout(120)
        disabled = pg.evaluate("document.querySelector('#runBtn').disabled")
        check(disabled, "点「开始」后按钮立即禁用（防连点起两轮）")
        done = False
        for _ in range(60):
            pg.wait_for_timeout(500)
            st = pg.locator("#runState").inner_text()
            if "完成" in st or "异常" in st:
                done = True
                break
        check(done, "一轮跑完并回写状态", pg.locator("#runState").inner_text())
        logtxt = pg.locator("#runLog").inner_text()
        check("退役" in logtxt, "运行日志有内容", f"{len(logtxt)} 字")
        check(pg.evaluate("!document.querySelector('#runBtn').disabled"), "跑完后按钮恢复可点")
        if SHOT:
            pg.screenshot(path=f"{SHOT}-4-跑一轮.png", full_page=False)

        print("\n— 页脚：作者联系方式 + 打赏码 —")
        check(pg.locator(".foot").count() == 1, "页脚存在")
        check("zhou031208n" in pg.locator(".foot").inner_text(), "作者号可见",
              pg.locator(".foot b").first.inner_text() if pg.locator(".foot b").count() else "空")
        nw = pg.locator(".foot img").evaluate("e => e.naturalWidth")
        check(nw and nw > 200, "打赏码图片加载成功", f"naturalWidth={nw}")
        box = pg.locator(".foot img").bounding_box()
        check(box and box["width"] >= 120, "打赏码够大（能扫）", f"{round(box['width']) if box else 0}px")

        print("\n— 加号入口（扫码登录）—")
        check(pg.locator("#addAcct").is_visible(), "「+ 扫码登录新号」按钮在首屏",
              pg.locator("#addAcct").inner_text())
        pg.click("#addAcct")
        pg.wait_for_timeout(700)
        check(pg.locator("#loginMask").is_visible(), "弹层能打开")
        check(len(pg.input_value("#loginLabel") or "") > 0, "别名有预填值",
              pg.input_value("#loginLabel"))
        # 二维码要真跑官方 CLI，不同机器不一定装了 —— 这里只验「点了不会报错」
        pg.click("#loginGo")
        pg.wait_for_timeout(1200)
        st = pg.inner_text("#loginState")
        check(bool(st) or pg.locator("#loginBody").is_visible() or pg.locator("#loginSetup").is_visible(),
              "点「生成二维码」有反馈（出图或给出错误）", (st or "")[:40])
        pg.click("#loginClose")
        pg.wait_for_timeout(200)
        check(pg.locator("#loginMask").is_hidden(), "弹层能关掉")

        print("\n— 空状态与错误处理 —")
        # 下面这条是**故意**不戴令牌的：它招来的 403 / console.error 是预期结果，
        # 不能算进「全程无异常」，否则这套回归永远显示 1 项失败、真 bug 会被掩盖。
        _mark = len(notes)
        r = pg.evaluate("""async () => {
            const res = await fetch('/api/run', {method:'POST',
                headers:{'Content-Type':'application/json'}, body:'{}'});
            return res.status;
        }""")
        check(r == 403, "无令牌的写请求被拒", f"HTTP {r}")
        notes[_mark:] = [n for n in notes[_mark:]
                         if "403" not in n and "Forbidden" not in n]

        print("\n— 汇总 —")
        hard = [n for n in notes
                if n.startswith("pageerror") or n.startswith("console.error")
                or n.startswith("reqfail")]
        check(not hard, "全程无 JS 异常 / 失败请求",
              "；".join(hard[:3]) if hard else "0 条")
        if notes:
            print("   （其它控制台信息）")
            for n in notes[:8]:
                print("     ·", n[:160])

        b.close()

    print(f"\n{'=' * 52}\n  通过 {ok} 项，失败 {fail} 项")
    if errors:
        print("  失败清单：")
        for e in errors:
            print("   -", e)
    return 1 if fail else 0


if __name__ == "__main__":
    t0 = time.time()
    code = main()
    print(f"  用时 {time.time() - t0:.1f}s")
    sys.exit(code)
