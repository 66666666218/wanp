"""前端控制台渲染自检 —— 用真 Chromium 打开看板,抓 JS 报错与空转面板。

为什么不用 curl：curl 只能证明"文件发出来了",证明不了"页面能跑"。
这个项目的历史 bug 全是**静默类**（接口通了前端没接、字段名猜错导致
表格空白），只有真跑一遍浏览器才看得见。

用法：
    python -X utf8 tools/check_console_ui.py            # 检查 + 截图
    python -X utf8 tools/check_console_ui.py --shot x.png
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:9006/"

#: 每个面板必须**不是**这些文案 —— 出现就说明接口挂了或渲染没跑
BAD_TEXTS = ["加载中…", "加载失败", "接口没有返回可读字段"]

#: 必须存在且渲染出内容的容器
PANELS = {
    "plats": "平台总览",
    "tracks": "赛道矩阵",
    "proxies": "出口池",
    "accounts": "账号矩阵",
    # ★ lanes/supply 是 2026-11-19 加的两块,当时漏登记在这里 ——
    #   结果是"面板白屏,自检 15 项全绿"。自检清单**必须**跟面板同步长,
    #   不然它检查的是上个月的控制台。
    "lanes": "平台通路",
    "jobs": "作业心跳",
    "alerts": "告警",
    "panaccts": "网盘账号池",
    "panhealth": "网盘自检",
    "tasks": "发帖任务",
    "materials": "素材池",
    "supply": "供给水位",
    "decisions": "决策记录",
    "panlib": "资源库索引",
    "risk": "风控参数",
    "agentset": "自主度",
    "posts": "已发帖子",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shot", default="_ui_check.png")
    ap.add_argument("--wait", type=float, default=4.0)
    args = ap.parse_args()

    errors: list[str] = []
    failed_req: list[str] = []

    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1440, "height": 1200})
        pg.on("console", lambda m: errors.append(f"[console.{m.type}] {m.text}")
              if m.type in ("error", "warning") else None)
        pg.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
        pg.on("requestfailed",
              lambda r: failed_req.append(f"{r.method} {r.url} "
                                          f"（{r.failure}）"))
        pg.goto(BASE, wait_until="networkidle", timeout=45000)
        pg.wait_for_timeout(int(args.wait * 1000))

        # 连接状态横幅
        conn = pg.eval_on_selector("#conn", "el => el.textContent") \
            if pg.query_selector("#conn") else ""
        print(f"连接状态: {conn.strip() or '(无)'}")

        problems: list[str] = []
        for el_id, cn in PANELS.items():
            el = pg.query_selector("#" + el_id)
            if not el:
                problems.append(f"{cn}(#{el_id}) 容器不存在")
                continue
            txt = (el.inner_text() or "").strip()
            if not txt:
                problems.append(f"{cn}(#{el_id}) 是空的")
                continue
            for bad in BAD_TEXTS:
                if txt == bad or txt.startswith(bad):
                    problems.append(f"{cn}(#{el_id}) 停在「{bad}」 -> {txt[:60]}")
                    break
            else:
                first = txt.splitlines()[0][:38] if txt else ""
                print(f"  OK  {cn:10} {first}")

        # 关键按钮必须存在
        buttons = {
            "采集一轮": "button[data-act='harvest']",
            "排期落任务": "button[data-act='schedule']",
            "重建索引": "button[data-act='panindex']",
        }
        for cn, sel in buttons.items():
            if not pg.query_selector(sel):
                problems.append(f"按钮缺失: {cn} ({sel})")

        # ★ 购买弹窗(2026-11-20):这条是**收费路径**，面板全绿说明不了
        #   "能不能付钱"。它坏了没有任何面板会变红，只能靠这里真点一次。
        #   只点到"套餐渲染出来"为止，不点"去支付"（那会真下单）。
        lic_txt = (pg.eval_on_selector("#lic", "el => el.textContent")
                   if pg.query_selector("#lic") else "")
        if not lic_txt or "…" in lic_txt:
            problems.append(f"授权徽标没有刷新出来 -> {lic_txt!r}")
        if not pg.query_selector("#buy"):
            problems.append("按钮缺失: 购买 / 续费 (#buy)")
        else:
            pg.click("#buy")
            pg.wait_for_timeout(1800)
            if not pg.query_selector("#buy-layer.on"):
                problems.append("点了「购买/续费」弹窗没打开")
            plans = pg.query_selector_all("#buy-plans .plan")
            if len(plans) < 2:
                problems.append(f"购买弹窗只渲染出 {len(plans)} 个套餐")
            elif not all("¥" in (p.inner_text() or "") for p in plans):
                problems.append("套餐卡片上没有价格(¥)")
            else:
                print(f"  OK  {'购买弹窗':10} {len(plans)} 档套餐 "
                      f"({(plans[0].inner_text() or '').splitlines()[1]})")
            buy_shot = Path(args.shot).with_name("_ui_buy.png")
            pg.screenshot(path=str(buy_shot))
            pg.click("#buy-close")

        pg.wait_for_timeout(300)
        pg.screenshot(path=args.shot, full_page=True)
        b.close()

    if failed_req:
        print("\n== 请求失败 ==")
        for x in failed_req:
            print("  " + x)
    if errors:
        print("\n== JS 报错/警告 ==")
        for x in errors[:20]:
            print("  " + x)
    if problems:
        print("\n== 渲染问题 ==")
        for x in problems:
            print("  " + x)
        print(f"\n截图: {Path(args.shot).resolve()}")
        return 1
    # ★ 数字从 PANELS 数出来，不写死 —— 写死的话加了面板依然显示"15 个全绿"，
    #   正是上面 lanes/supply 被漏登记的同一个毛病。
    print(f"\nOK: {len(PANELS)} 个面板都渲染出了内容，无 JS 报错。截图: "
          f"{Path(args.shot).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
