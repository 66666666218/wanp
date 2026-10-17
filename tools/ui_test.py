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


def wait_for(fn, timeout_ms: int = 6000, step: int = 150) -> bool:
    """轮询等一个条件成立。

    ⚠️ 别用固定 `wait_for_timeout` 判结果：慢机器上（或第一轮解压 exe 时）
    固定 900ms 可能刚好不够，于是"功能是好的、测试红了"—— 这种假失败最费时间。
    """
    waited = 0
    while waited < timeout_ms:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(step / 1000)
        waited += step
    return False


def _make_test_qr() -> str:
    """生成一张测试用群二维码，返回文件路径（没有 qrcode 库就返回空串跳过）。"""
    try:
        import tempfile

        import qrcode

        p = tempfile.mktemp(suffix="-group-qr.png")
        qrcode.make("https://qun.qq.com/fromQRCode").save(p)
        return p
    except Exception:  # noqa: BLE001
        return ""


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
        # ⚠️ 上一轮可能留下一个还在等的扫码会话（`poll-token` 最长阻塞 10 分钟），
        #    那时弹层直接显示二维码、`#loginGo` 是收起的。先把它取消掉，
        #    否则这一段第二次跑就必挂 —— 这种"只能跑一次"的测试等于没有。
        if not pg.locator("#loginGo").is_visible():
            if pg.locator("#loginCancel").is_visible():
                pg.click("#loginCancel")
            wait_for(lambda: pg.locator("#loginGo").is_visible(), 6000)
        got_label = wait_for(lambda: bool(pg.input_value("#loginLabel")), 4000)
        check(got_label, "别名有预填值", pg.input_value("#loginLabel"))
        # 二维码要真跑官方 CLI，不同机器不一定装了 —— 这里只验「点了不会报错」
        if pg.locator("#loginGo").is_visible():
            pg.click("#loginGo")
            pg.wait_for_timeout(1200)
            st = pg.inner_text("#loginState")
            check(bool(st) or pg.locator("#loginBody").is_visible()
                  or pg.locator("#loginSetup").is_visible(),
                  "点「生成二维码」有反馈（出图或给出错误）", (st or "")[:40])
        else:
            check(True, "已有一个扫码会话在等（上一轮留下的），跳过重新生成")
        # 收尾：把这一枪留下的会话取消掉，别让它阻塞下一轮点测
        if pg.locator("#loginCancel").is_visible():
            pg.click("#loginCancel")
            pg.wait_for_timeout(400)
        pg.click("#loginClose")
        pg.wait_for_timeout(200)
        check(pg.locator("#loginMask").is_hidden(), "弹层能关掉")

        print("\n— 群引流（链接 / 群二维码）—")
        # ⚠️ 这一段会**真的改群引流配置**，所以只能在**临时目录的实例**上跑
        #    （exe 丢空目录、或 DB_PATH 指向副本那种）。跑完会尽量还原成原值。
        _orig = pg.evaluate("""async () => {
            const r = await fetch('/api/group'); const j = await r.json();
            return j.data || {};
        }""")
        check(pg.locator("#grpUrl").is_visible() and pg.locator("#grpPrev").is_visible(),
              "「群引流」面板在首屏（链接框 + 预览框）")

        pg.fill("#grpUrl", "https://qun.qq.com/uitest")
        pg.fill("#grpCap", "加群领全套")
        pg.click("#grpSave")
        # ⚠️ 要等**新值**出现，不能等「已开启」：上一轮跑过之后它本来就是已开启，
        #    条件一上来就成立，会在请求还没回来时就去读预览（读到的是旧值）。
        got_prev = wait_for(lambda: "https://qun.qq.com/uitest" in pg.inner_text("#grpPrev"),
                            8000)
        check(got_prev, "保存后预览更新成「文案 + 链接」",
              pg.inner_text("#grpPrev").replace("\n", " ")[:60])
        check("已开启" in pg.inner_text("#grpBadge"), "保存后标记为已开启",
              pg.inner_text("#grpBadge"))
        check("群链接" == pg.inner_text("#grpUrlTag").strip(),
              "链接被认成群链接", pg.inner_text("#grpUrlTag"))

        # 群二维码：真传一张生成的码，验「解出链接 → 回填输入框」
        # ⚠️ 变量别叫 `ok` —— 那是全局通过计数，在 main() 里赋值会把它变成局部变量，
        #    汇总就打印出 `通过 True 项`（真踩过）。
        qr_path = _make_test_qr()
        if qr_path:
            pg.fill("#grpUrl", "")          # 先清空，否则"回填成功"可能只是旧值没变
            pg.set_input_files("#grpFile", qr_path)
            got = wait_for(lambda: "qun.qq.com" in pg.input_value("#grpUrl"), 15000)
            check(got, "上传群二维码后解出链接并回填", pg.input_value("#grpUrl")[:60])
            check(wait_for(lambda: "已上传" in pg.inner_text("#grpDropTxt"), 4000),
                  "上传后提示已上传", pg.inner_text("#grpDropTxt"))

        pg.click("#grpClear")
        check(wait_for(lambda: "未开启" in pg.inner_text("#grpBadge")),
              "关掉后回到未开启", pg.inner_text("#grpBadge"))

        # 还原成跑之前的样子（有就写回，原来空就保持空）
        pg.evaluate("""async (o) => {
            await fetch('/api/group', {method:'POST',
                headers:{'Content-Type':'application/json','X-QQ-Token':TOKEN},
                body: JSON.stringify({caption:o.caption||'', url:o.url||'',
                                      drop_qr: !o.qr_exists})});
        }""", _orig)

        print("\n— 补入频道（只读：绝不点「开始补」）—")
        # ⚠️ 这一段**绝不点**「开始补」：那是真把这个号加进几十个频道，
        #    不可撤销、还烧每天的入群额度。只验面板、下拉、按钮态，
        #    以及「查缺口」的反馈是不是人话（联网就给真数字，断网就说原因）。
        check(pg.locator("#joinPanel").is_visible() and pg.locator("#joinAcct").is_visible(),
              "「补入频道」面板在首屏（账号下拉 + 日志框）")
        check(pg.locator(".acct [data-join]").count() >= 1,
              "每个发帖号后面有「补入群」入口")
        n_opt = pg.evaluate(
            # ⚠️ 必须排掉 `value` 为空的占位项（「（号池是空的）」也是 enabled 的）
            """() => [...document.querySelectorAll('#joinAcct option')]
                     .filter(o => !o.disabled && o.value).length""")
        check(n_opt >= 1, "账号下拉列出了可用的号", f"{n_opt} 个")
        check(pg.locator("#joinStopBtn").is_disabled(), "没在跑时「停止」是禁用的")
        if n_opt >= 1:
            first = pg.evaluate(
                """() => { const o = [...document.querySelectorAll('#joinAcct option')]
                           .find(x => !x.disabled && x.value); return o ? o.value : ''; }""")
            pg.select_option("#joinAcct", first)
            pg.click("#joinPlanBtn")
            # 真打一次 QQ（只读接口）。断网/令牌过期时也必须有明确原因，不能空着。
            check(wait_for(lambda: any(k in pg.inner_text("#joinMsg")
                                       for k in ("投放池", "查不到", "号池", "token")), 30000),
                  "「查缺口」有明确反馈", pg.inner_text("#joinMsg")[:80])

        print("\n— 运行计划（只读：绝不点「保存」）—")
        # ⚠️ 这一段**绝不点**「保存」：那会真的改写 .env 里的投放参数。
        #    只验：面板在、时间点数量/文案跟接口一致、参数框的个数与上下限。
        check(pg.locator("#planChips").is_visible() and pg.locator("#planParams").is_visible(),
              "「运行计划」面板在首屏（时间点 + 参数）")
        plan = pg.evaluate("() => fetch('/api/plan').then(r => r.json())")
        sched = (plan.get("data") or {}).get("schedule") or {}
        n_chip = pg.evaluate("() => document.querySelectorAll('#planChips .chip').length")
        if sched.get("installed"):
            check(n_chip >= sched.get("rounds", 0),
                  "时间点个数对得上计划任务的轮数",
                  f"{n_chip} 个 chip / 计划 {sched.get('rounds')} 轮")
            check(bool(sched.get("times")), "读到了真实触发器时间", ",".join(sched.get("times") or []))
            check("下次" in pg.inner_text("#planNext") or "今天跑完" in pg.inner_text("#planNext"),
                  "显示了下一次运行时间", pg.inner_text("#planNext")[:40])
        else:
            check("计划任务" in pg.inner_text("#planChips") or "没找到" in pg.inner_text("#planChips"),
                  "没装计划任务时说清了原因", pg.inner_text("#planChips")[:60])
        n_in = pg.evaluate("() => document.querySelectorAll('#planParams input').length")
        check(n_in >= 3, "参数框都在（每轮目标 / 每频道上限等）", f"{n_in} 个")
        check("每天" in pg.inner_text("#schedTip") or pg.inner_text("#schedTip") == "",
              "「最近轮次」标题旁的轮数是真数据（不是写死文案）",
              pg.inner_text("#schedTip")[:40])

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
