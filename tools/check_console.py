# -*- coding: utf-8 -*-
"""控制台页面渲染自检(真浏览器)。

## 为什么要有这个

2026-10-22 用户反馈:"点击一些功能全是显示的代码并没有显示应该显示的东西"。
根因是 `console.html` 里 `$("#out").textContent = JSON.stringify(r, null, 2)` ——
点任何操作按钮都把接口 JSON 原样倒到页面上。

这种缺陷**看代码看不出来**(代码本身"没错"),必须真开一个浏览器:
①确认页面能渲染;②拿**真实形状**的接口返回喂给每个渲染函数,断言产出里
没有 JSON 痕迹、有该有的人话;③真点一次按钮走完整链路。

⚠️ 2026-10-24 夜审第 3 轮:SAMPLES 的"真实形状"由 `tests/smoke.py`
   第 37 组**键级锚定**(样本键必须真实存在 + 页面读的键必须被喂到)——
   这份脚本自己也会漂,漂了没人知道,所以锚定放在 smoke 里天天跑。

用法(服务要先起着):
    python -m app.main --api      # 另一个窗口
    python tools/check_console.py            # 可选 --url http://127.0.0.1:9006/
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  ✓ " if ok else "  ✗ ") + name + (f" —— {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


#: 真实接口形状(照 app/services/*.py 与 app/api/pipeline.py 里的 return 抄;
#: 不是编的)。**fn -> [(payload, 要出现的人话), ...]**,一个渲染函数可以
#: 喂多个场景(分支覆盖)。
#: ⚠️ 2026-10-24 夜审第 3 轮:这份样本两次漂移都没被自己发现(resPanHealth
#:    的 summary 是编的格式、resBridge 缺 quota_blocked),skipped 早退分支
#:    更是从来没被喂过。现在由 smoke 第 37 组**键级锚定**:① 每个键必须在
#:    真实返回里存在;② 页面渲染函数读的每个键,这里都必须有场景喂到。
#:    改这份样本前,先看一眼对应的真实 return。
SAMPLES = {
    "resHarvest": [
        ({"platform": "tieba", "rows": 10, "new_posts": 8,
          "new_links": 3, "unsupported": 1,
          "targets_refreshed": 2, "hit_rate": "30%"}, ["搜到帖子", "新抓到盘链"]),
    ],
    # 场景①:完整统计(含 quota_blocked 这个**条件键** —— 只有真被配额挡住
    #   的盘型才会出现,以前样本里没有,「被挡住的盘型」那句人话自检没跑到)
    # 场景②:cookie 没配的早退形状(pan_bridge.bridge_pending 的另一个 return)
    "resBridge": [
        ({"total": 5, "done": 3, "reused": 1, "duplicate": 0, "dead": 1,
          "failed": 0, "quota_hold": 0, "space_short": 0, "attempted": 4,
          "dead_rate": "25%", "saved_by_dedup": 1, "quota_blocked": {"baidu": 2}},
         ["转存成功", "死链率", "被挡住的盘型"]),
        ({"total": 0, "done": 0, "dead": 0, "failed": 0, "pending_left": 3,
          "skipped": "未配置网盘 cookie,本轮不消耗队列(待处理 3 条仍在)"},
         ["待处理仍在队列", "配置缺失"]),
    ],
    "resRewrite": [
        ({"created": 2, "ids": [11, 12]}, ["生成物料", "物料编号"]),
    ],
    "resWarm": [
        ({"picked": 2, "ok": 1, "skipped": 1}, ["本轮挑中", "跳过"]),
    ],
    "resPlan": [
        ({"autonomy": "L1", "autonomy_desc": "只提议案,账号由人定",
          "cold_start": True,
          "plans": [{"material_id": 1, "account_id": 2, "target_id": None,
                     "slot": 0, "score": 0.5, "theta": 0.5,
                     "heuristic": True, "needs_confirm": True}]},
         ["自主度", "需确认"]),
    ],
    "resSurvival": [
        ({"checked": 10, "died": 2, "banned_targets": 1, "feedback": 5,
          "clusters": {"123": 2}, "alert": True,
          "targets_refreshed": 3}, ["巡检帖子", "死亡聚集"]),
    ],
    # summary 用**真实格式**(pan_health.run_checks 的 f-string),不是编的;
    # n_bad / by_status 是真实返回里的键(控制台不读,但样本要照实抄)
    "resPanHealth": [
        ({"summary": "网盘自检:7/8 项正常(盘链 12 条:待转存 5 / 可用 3 / "
                     "复用 2 / 单包太大 1 / 缺码 1)",
          "n_bad": 1, "by_status": {"done": 3, "reused": 2, "pending": 5,
                                    "space_short": 1, "failed": 1},
          "checks": [{"key": "cookie_baidu", "ok": True,
                      "message": "百度 cookie 已配", "level": "info"},
                     {"key": "capacity", "ok": False,
                      "message": "剩余空间偏低", "level": "warning"}]},
         ["检查项", "警告"]),
    ],
}

#: "接口 JSON 原样贴在页面上"的痕迹:对象开头 / 键值对 / 数组
RAW_JSON = re.compile(r'\{\s*"|"\s*:\s*|\[\s*\{')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:9006/")
    ap.add_argument("--shot", default="", help="截图存到哪")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        br = p.chromium.launch()
        page = br.new_page(viewport={"width": 1280, "height": 900})
        errs: list[str] = []
        page.on("pageerror", lambda e: errs.append(str(e)))
        page.goto(args.url, wait_until="networkidle", timeout=30000)

        # ① 页面自身能渲染(看板必须有内容,不能停在"加载中…")
        cards = page.inner_text("#cards")
        check("总览卡片渲染出来了(不是空的/不是停在加载中)", len(cards.strip()) > 0,
              cards.replace("\n", " ")[:60])
        plats = page.inner_text("#plats")
        check("平台总览渲染出来了", len(plats.strip()) > 0 and "加载中" not in plats,
              plats.replace("\n", " ")[:60])

        # ② 每个渲染函数:真实形状数据 → 人话,不许出现 JSON 痕迹
        #   (一个函数多个场景:分支覆盖,见 SAMPLES 注释)
        for fn, cases in SAMPLES.items():
            for ci, (payload, words) in enumerate(cases):
                tag = fn if len(cases) == 1 else f"{fn} 场景{ci + 1}"
                html = page.evaluate(f"(x) => {fn}(x)", payload)
                text = re.sub(r"<[^>]+>", " ", html)
                bad = RAW_JSON.search(text)
                check(f"{tag}:输出里没有原样 JSON", bad is None,
                      f"命中 {bad.group(0)!r}" if bad else text.split()[0:6])
                missing = [w for w in words if w not in text]
                check(f"{tag}:该有的人话都在{'(' + '、'.join(words) + ')'}", not missing,
                      f"缺 {missing}" if missing else "")

        # ③ 兜底渲染:没写专门渲染的接口也不许倒 JSON
        gen = page.evaluate("(x) => resGeneric(x)",
                            {"ok": True, "n": 3, "tags": ["a", "b"],
                             "nested": {"k": 1}})
        gtext = re.sub(r"<[^>]+>", " ", gen)
        check("resGeneric 兜底也只出人话(标量键值 + 提示,不做 JSON dump)",
              RAW_JSON.search(gtext) is None and "结构化字段" in gtext, gtext.strip()[:60])

        # ④ 真点一次按钮:走完整链路(dashboard 只读、不动业务)
        page.click('button[data-act="dashboard"]')
        page.wait_for_function(
            "() => document.querySelector('#out').innerText.includes('总览已刷新')",
            timeout=20000)
        out = page.inner_text("#out")
        check("点「只看总览」:页面显示人话(不是 JSON)",
              "总览已刷新" in out and RAW_JSON.search(out) is None,
              out.replace("\n", " ")[:80])

        # ⑤ 真点一次「网盘自检」(只读) —— 结果要落到指标格,不是花括号
        page.click('button[data-act="panhealth"]')
        page.wait_for_function(
            "() => document.querySelector('#out').innerText.includes('检查项')",
            timeout=60000)
        out2 = page.inner_text("#out")
        check("点「网盘自检」:出的是「检查项 正常 警告 严重」指标格",
              "检查项" in out2 and "严重" in out2, out2.replace("\n", " ")[:80])
        check("点「网盘自检」:页面上看不到 \"checks\" 这种原始键名",
              '"checks"' not in out2 and "checks" not in out2.split("原始返回")[0])

        check("页面没有 JS 报错", not errs, "; ".join(errs[:2]))

        # ⑥ 网盘账号池面板(2026-10-25 补)。
        #   ⚠️ 它挂在 `loadAll` 的面板表里,**不进 ACT_RENDER** ⇒ 不在 SAMPLES,
        #      所以上面那套"喂样本给渲染函数"根本走不到它 —— 只能真开浏览器验
        #      (第 ㊿ 条:UI 缺陷代码/类型/接口全对,只有真点才看得见)。
        #   ⚠️ 这里**只喂一个不是登录态的 cookie**(没有 BDUSS)⇒ 服务端 400、
        #      库里一行都不写。**绝不许**填含 BDUSS 的值:那会真的入库一条,
        #      测试往生产库里塞数据是最脏的一种假绿(第 ㊼ 条)。
        pan_box = page.inner_text("#panaccts")
        check("网盘账号池面板渲染出来了(不是停在加载中)",
              len(pan_box.strip()) > 0 and "加载中" not in pan_box,
              pan_box.replace("\n", " ")[:60])
        check("网盘账号池:列表里看不到 cookie 明文(只出键名)",
              "BDUSS=***" in pan_box or "填法" in pan_box
              or "还没有网盘账号" in pan_box,
              pan_box.replace("\n", " ")[:70])
        page.click("#pa-add")
        page.wait_for_function(
            "() => document.querySelector('#pa-out').innerText.length > 0",
            timeout=15000)
        o_add = page.inner_text("#pa-out")
        check("点「添加账号」但 cookie 空着:给的是人话提示(不是 400/花括号)",
              "先粘完整 Cookie" in o_add and RAW_JSON.search(o_add) is None,
              o_add.replace("\n", " ")[:70])
        page.fill("#pa-cookie", "foo=bar")
        page.click("#pa-add")
        page.wait_for_function(
            "() => document.querySelector('#pa-out')"
            ".innerText.includes('没加进去')",
            timeout=20000)
        o_bad = page.inner_text("#pa-out")
        check("点了不是登录态的 cookie:说清「没加进去」+ 原因(不当成功)",
              "没加进去" in o_bad and RAW_JSON.search(o_bad) is None,
              o_bad.replace("\n", " ")[:70])
        page.fill("#pa-cookie", "")

        # ★ 有号时的表格分支:真实库里可能一个号都没有(空池走的是另一条
        #   return),表格分支就永远没在浏览器里跑过 —— 而"被锁红标/剩余空间/
        #   停用灰标"这些正好是最容易写错的地方。用 `_row_out` 的**真实形状**
        #   喂一次(只 evaluate,不写库)。
        page.evaluate("(x) => renderPanAccounts(x)", {
            "total": 2, "live": 1, "note": "",
            "items": [
                {"id": 1, "kind": "baidu", "label": "百度一号",
                 "masked": "BDUSS=***; STOKEN=***", "n_keys": 2, "enabled": True,
                 "blocked": True, "blocked_reason": "SVIP 已过期且超额",
                 "quota_total": 5497558138880, "quota_used": 1099511627776,
                 "quota_left": 4398046511104, "quota_left_h": "4.00 TiB",
                 "quota_total_h": "5.00 TiB", "used_pct": 20,
                 "checked_at": "2026-10-25T13:00:00", "done_count": 3,
                 "fail_count": 1, "created_at": "2026-10-25T12:00:00"},
                {"id": 2, "kind": "quark", "label": "", "masked": "__puus=***; __pus=***",
                 "n_keys": 2, "enabled": False, "blocked": False,
                 "blocked_reason": "", "quota_total": 0, "quota_used": 0,
                 "quota_left": 0, "quota_left_h": "", "quota_total_h": "",
                 "used_pct": None, "checked_at": None, "done_count": 0,
                 "fail_count": 0, "created_at": "2026-10-25T12:10:00"}],
            "summary": {"baidu": {"total": 1, "enabled": 1, "blocked": 1,
                                  "ready": 1, "env_fallback": False,
                                  "inline_pool": 1},
                        "quark": {"total": 1, "enabled": 0, "blocked": 0,
                                  "ready": 0, "env_fallback": False,
                                  "inline_pool": 0}},
            "pending": {"baidu": 5, "quark": 0}})
        tbl = page.inner_text("#panaccts")
        note = page.inner_text("#pan-note")
        want = ["被锁", "已用 20%", "4.00 TiB", "测容量", "已停用", "夸克"]
        miss = [w for w in want if w not in tbl]
        check("账号池表格分支:被锁/剩余空间/停用/操作按钮都在(缺一个就少一格)",
              not miss, f"缺 {miss}" if miss else tbl.replace("\n", " ")[:70])
        check("账号池表格里没有 cookie 明文(只有 ***)",
              RAW_JSON.search(tbl) is None and "smoke" not in tbl
              and tbl.count("***") >= 2, tbl.replace("\n", " ")[:70])
        check("标题那句总览说得出「共 2 个 · 1 个被锁 · 待转存 5 条」",
              "共 2 个" in note and "被锁" in note and "待转存 5 条" in note,
              note.replace("\n", " ")[:70])

        check("页面没有 JS 报错(点完账号池再确认一次)", not errs,
              "; ".join(errs[:2]))

        if args.shot:
            Path(args.shot).parent.mkdir(parents=True, exist_ok=True)
            try:
                # 截图对准结果区:人一眼就能看出"是卡片还是花括号"
                page.locator("#out").scroll_into_view_if_needed()
            except Exception:  # noqa: BLE001
                pass
            page.screenshot(path=args.shot, full_page=False)
            print(f"\n截图:{args.shot}")
        br.close()

    print("\n" + "=" * 56)
    if FAILS:
        print(f"✗ {len(FAILS)} 项未通过:{FAILS}")
        return 1
    print("✓ 全部通过(页面渲染 + 人话结果都在)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
