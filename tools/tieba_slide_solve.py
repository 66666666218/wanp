# -*- coding: utf-8 -*-
"""★ 百度滑动拼图（缺口）验证码：探查 + 求解。

## 为什么要单独做这个
协议发帖 `errno=5` 时，响应 `PostAntiInfo.vcode_pic_url` 指向的 aiCode 页
**给的是缺口拼图，不是旋转码**（2026-11-24 实测截图确认，文案"请向右滑动完成拼图"）。
缺口拼图是打码平台最成熟的题型（图鉴 `18` 双图缺口 / `33` 单图返回 x），
所以这条路比旋转码便宜、可靠得多。

## 本工具
1. 打印页面上所有 img/canvas 的 src 与位置（先看清敌人）
2. 截背景图 → `app.infra.captcha_gap` 的本地 ONNX 模型求缺口左缘（11-24 实测
   两张真图 conf 0.951/0.953；自研 `slide_gap_finder` 两题不互认，已弃用）
3. 拟人拖过去，并报告过关前后 URL / 文本

## 用法
  python tools/tieba_slide_solve.py --account 4 --forum 飞鱼知州
  python tools/tieba_slide_solve.py --account 4 --forum 飞鱼知州 --dump-only
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("tieba_slide")

SCREENS = ROOT / "data" / "screens"

#: ★ 2026-11-25：过关后**只打印不落盘**是采集缺口。票据一次性、浏览器一退就没了，
#:   而"field 13 填什么"（dx / pass_token / vcode_extra）只能靠过关后的
#:   URL + cookie + localStorage 去对照 `VcodeExtra.proto`。所以这里强制写一份 JSON。
_AFTER_JS = r"""() => {
  const out = {url: location.href, cookie: '', ls: {}, ss: {}, text: ''};
  try { out.cookie = document.cookie || ''; } catch (e) {}
  try { for (let i = 0; i < localStorage.length; i++) {
          const k = localStorage.key(i); out.ls[k] = localStorage.getItem(k); } } catch (e) {}
  try { for (let i = 0; i < sessionStorage.length; i++) {
          const k = sessionStorage.key(i); out.ss[k] = sessionStorage.getItem(k); } } catch (e) {}
  try { out.text = (document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 800); } catch (e) {}
  return out;
}"""


def _save_after(s, after: dict, tag: str) -> str:
    """把过关后页面的 URL / cookie / storage 落盘，供 vcode 编码对照。

    全程 try/except：留证失败**不许**影响这一发的结论（票据已经用掉了，
    再抛异常只会让人以为墙没解）。
    """
    try:
        extra = s.page.evaluate(_AFTER_JS) or {}
    except Exception:  # noqa: BLE001
        extra = {}
    try:
        cookies = s.page.context.cookies()
    except Exception:  # noqa: BLE001
        cookies = []
    blob = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tag": tag,
        "url": extra.get("url") or after.get("url", ""),
        "text": extra.get("text") or after.get("text", ""),
        "document_cookie": extra.get("cookie", ""),
        "local_storage": extra.get("ls", {}),
        "session_storage": extra.get("ss", {}),
        "context_cookies": [
            {"name": c.get("name"), "value": c.get("value"), "domain": c.get("domain")}
            for c in cookies
        ],
        "imgs": after.get("imgs", []),
    }
    p = ROOT / "data" / f"vcode_after_{time.strftime('%m%d-%H%M%S')}_{tag}.json"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"   (留证失败: {exc})")
        return ""
    return str(p)

_DUMP = r"""() => {
  const box = el => { const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)}; };
  const imgs = [];
  document.querySelectorAll('img').forEach(el => imgs.push({
      cls: el.className || '', src: (el.currentSrc || el.src || ''),
      rect: box(el)}));
  const canvas = [];
  document.querySelectorAll('canvas').forEach(el => canvas.push({
      cls: el.className || '', rect: box(el), w: el.width, h: el.height}));
  const clickables = [];
  document.querySelectorAll('[class*="slider"],[class*="btn"],[class*="slide"]')
    .forEach(el => clickables.push({tag: el.tagName, cls: el.className || '',
                                    rect: box(el)}));
  return {imgs, canvas, clickables,
          url: location.href,
          text: (document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 300)};
}"""


def _trigger(account_id: int, forum: str, title: str, content: str, *,
             vcode: str = "", vcode_md5: str = "", vcode_type: str = "") -> dict:
    from tools.tieba_publish import (ADD_THREAD_CMD, ADD_THREAD_PATH,
                                     _load_account, _send, build_add_thread,
                                     parse_proto, vcode_from)
    from vendor._compat import aiotieba_session

    bduss, stoken, proxy = _load_account(account_id)

    async def _go():
        async with aiotieba_session(bduss, stoken, proxy_url=proxy) as client:
            await client._Client__init_tbs()
            tbs = client.account.tbs
            fid = await client.get_fid(forum)
            payload = build_add_thread(client, fid=fid, kw=forum, title=title,
                                       content=content, tbs=tbs, stoken=stoken,
                                       vcode=vcode, vcode_md5=vcode_md5,
                                       vcode_type=vcode_type)
            body = await _send(client, ADD_THREAD_PATH, ADD_THREAD_CMD, payload)
        top = parse_proto(body)
        err = parse_proto(top.get(1, b"")) if 1 in top else {}
        data = parse_proto(top.get(2, b"")) if 2 in top else {}
        anti = parse_proto(data.get(14, b"")) if 14 in data else {}
        return {"errno": err.get(1, 0),
                "tid": (data.get(2, b"") or b"").decode() if 2 in data else "",
                "vcode": vcode_from(anti)}

    return asyncio.run(_go())



def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="百度滑动拼图探查/求解")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", required=True)
    ap.add_argument("--title", default="测试")
    ap.add_argument("--content", default="测试一下通道，请忽略。")
    ap.add_argument("--dump-only", action="store_true")
    ap.add_argument("--dx", type=float, default=-1,
                    help="手动指定拖动像素（不给则等 data/slide_dx.txt）")
    ap.add_argument("--wait", type=int, default=240,
                    help="等 dx 答案文件的秒数")
    ap.add_argument("--resend", action="store_true",
                    help="★ field-13 实验（2026-11-26，§17.5 放行）：解出 dx 后"
                         "带 13=dx / 14=md5 / 15=type **重发一次**。一次不成停，"
                         "不连试其他编码。")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session

    print("① 触发（一次写请求）…")
    r = _trigger(args.account, args.forum, args.title, args.content)
    print(f"   errno={r['errno']} tid={r['tid']}")
    if r["errno"] == 0:
        # ★ 2026-11-25：这一发**已经发出去了**。旧实现只认 vcode 票据，
        #   走到 `if not v: print("✗ 没有取码票据")` —— 把"发成功"报成失败，
        #   人会以为通道坏了再打一发。出口墙到期后验证码自己也消失，这条
        #   分支迟早会命中，必须当成成功处理（并打印 tid 供核对）。
        print(f"✓ 直接发布成功（无验证码），tid={r['tid']}")
        print(f"   https://tieba.baidu.com/p/{r['tid']}")
        return 0
    v = r.get("vcode") or {}
    if not v:
        print(f"✗ 没有取码票据（errno={r['errno']} —— 不是验证码类型，"
              f"按拒绝处理，不重试）")
        return 3
    # ★ 2026-11-26：完整票据**立刻落盘**。11-17 那轮只打印了 md5 前 14 位，
    #   事后想做 field-13 重发实验时拿不到全值 —— 同一个采集缺口不许栽两次。
    tp = ROOT / "data" / f"vcode_ticket_{time.strftime('%m%d-%H%M%S')}.json"
    try:
        tp.write_text(json.dumps(
            {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "account": args.account,
             "forum": args.forum, "errno": r["errno"], **v},
            ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"   票据已落盘: {tp}")
    except Exception as exc:  # noqa: BLE001
        print(f"   (票据落盘失败: {exc})")
    print(f"   md5={v['vcode_md5'][:14]}… type={v['vcode_type']}")
    print(f"   url={v['pic_url'][:130]}")
    # ★ 2026-11-26：候选答案 2/3 现场观测（§17.5 —— 之前没摘，属未观测）
    if v.get("pass_token"):
        print(f"   pass_token(响应7)={v['pass_token'][:40]}…")
    if v.get("vcode_extra"):
        print(f"   vcode_extra(响应13)={json.dumps(v['vcode_extra'], ensure_ascii=False)[:200]}")

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    s = open_session(acc, platform="tieba", headless=True)
    with s:
        if not s.goto(v["pic_url"]):
            print("✗ 票据页打不开")
            return 2
        # ★ 票据是**一次性**的、且必须「触发后立刻打开」：上次同一张票
        #   第二次打开就是纯灰空白页（2026-11-24 实测）。所以这里必须
        #   等渲染真的发生，而不是固定 sleep 一段时间就 dump。
        s.human_pause(1.2, 2.0)
        try:
            s.page.wait_for_selector("img, canvas", timeout=15000)
        except Exception:  # noqa: BLE001
            print("   (15s 内没等到 img/canvas，可能票据已失效)")
        s.human_pause(0.8, 1.4)
        info = s.page.evaluate(_DUMP)
        print(f"\n   URL: {info['url'][:120]}")
        print(f"   文本: {info['text'][:160]}")
        print(f"\n   --- img ({len(info['imgs'])}) ---")
        for i in info["imgs"]:
            print(f"   {i['rect']} cls={i['cls']!r}")
            print(f"     {i['src'][:150]}")
        print(f"\n   --- canvas ({len(info['canvas'])}) ---")
        for c in info["canvas"]:
            print(f"   {c['rect']} px={c['w']}x{c['h']} cls={c['cls']!r}")
        print("\n   --- 可拖元素 ---")
        for c in info["clickables"][:10]:
            print(f"   <{c['tag']} class={c['cls']!r}> {c['rect']}")

        shot = s.screenshot("slide-dump")
        print(f"\n   截图: {shot}")
        if args.dump_only:
            return 0

        dx = args.dx
        if dx < 0:
            # ★ 2026-11-25：求解口径收敛到 `app.infra.tieba_slider`，
            #   与发帖主流程共用一份 DOM 判据 + 拖动曲线。这里以前自己
            #   实现了一遍 `_auto_gap`/`_human_drag`，主流程却完全不认 ——
            #   同一个墙，工具里可解、主流程里 4h 停摆。
            from app.infra.tieba_slider import solve as solve_wall

            res = solve_wall(s.page)
            print(f"   求解: ok={res['ok']} dx={res['dx']:.0f} "
                  f"conf={res['confidence']:.3f} note={res['note']}")
            if res["ok"]:
                after = s.page.evaluate(_DUMP)
                print(f"\n④ 过关后: url={after['url'][:130]}")
                print(f"   文本: {after['text'][:200]}")
                p = _save_after(s, after, "pass")
                if p:
                    print(f"   留证: {p}")
                print(f"   截图: {s.screenshot('slide-after')}")
                # ★ §17.5 实验（人工放行 2026-11-26「解决贴吧被拦着的问题」）：
                #   答案三选一只能靠"填 13 再发一次"判别。只试 dx 这一种编码，
                #   一次不成就停 —— 这是本轮**第二发也是最后一发**写请求。
                if args.resend and res.get("dx"):
                    print(f"\n⑤ 带 vcode 重发（field13={int(res['dx'])}，"
                          f"md5={v['vcode_md5'][:14]}… type={v['vcode_type']}）")
                    r2 = _trigger(args.account, args.forum, args.title,
                                  args.content, vcode=str(int(res["dx"])),
                                  vcode_md5=v["vcode_md5"],
                                  vcode_type=v["vcode_type"])
                    print(f"   errno={r2['errno']} tid={r2['tid']}")
                    if r2["errno"] == 0:
                        print(f"✓ 定案：field 13 = dx。帖子已发出 "
                              f"https://tieba.baidu.com/p/{r2['tid']}")
                    else:
                        print("✗ dx 编码没对上 —— 记下响应即可，不试其他编码、"
                              "不重发（下次改验 pass_token/vcode_extra）")
                    return 0 if r2["errno"] == 0 else 5
                if args.resend:
                    print("\n⑤ 过关但没拿到 dx，重发实验跳过（无答案可填）")
                return 0
            dx = None
        if dx is None or dx < 0:
            print("\n② 缺口未自动求出，等人工给（写 data/slide_dx.txt）")
            f = ROOT / "data" / "slide_dx.txt"
            if f.exists():
                f.unlink()
            t0 = time.time()
            while time.time() - t0 < args.wait:
                if f.exists():
                    try:
                        txt = f.read_text(encoding="utf-8").strip()
                        if txt:
                            dx = float(txt)
                            break
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(1.0)
            if dx is None or dx < 0:
                print("   等不到，退出（未拖动，未提交）")
                return 0
        print(f"\n② 拖动 {dx:.0f}px")

        # 找滑块
        handle = ""
        for sel in ("[class*='slider'] [class*='btn']", "[class*='slide'] [class*='btn']",
                    ".passMod_slider", "[class*='slider-btn']"):
            try:
                if s.page.locator(sel).count():
                    handle = sel
                    break
            except Exception:  # noqa: BLE001
                continue
        if not handle:
            for c in info["clickables"]:
                if 20 <= c["rect"]["w"] <= 70 and 20 <= c["rect"]["h"] <= 70:
                    handle = f"{c['tag'].lower()}.{c['cls'].split()[0]}" if c["cls"] else ""
                    break
        print(f"③ 滑块: {handle or '✗'}")
        if not handle:
            return 4
        b = s.page.locator(handle).first.bounding_box()
        if not b:
            return 4
        print(f"   拖动 {dx:.0f}px")
        from app.infra.tieba_slider import drag as drag_wall

        drag_wall(s.page, dx, x0=b["x"] + b["width"] / 2,
                  y0=b["y"] + b["height"] / 2)
        s.page.wait_for_timeout(3000)
        after = s.page.evaluate(_DUMP)
        print(f"\n④ 过关后: url={after['url'][:130]}")
        print(f"   文本: {after['text'][:200]}")
        p = _save_after(s, after, "manual")
        if p:
            print(f"   留证: {p}")
        print(f"   截图: {s.screenshot('slide-after')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
