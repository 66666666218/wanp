# -*- coding: utf-8 -*-
"""★ 贴吧发帖验证码：触发 → 取码 → 带答案重发（全链路）。

## 协议事实（2026-11-24 对齐 n0099/tbclient.protobuf）
请求 `AddThread/DataReq`：`13 vcode / 14 vcode_md5 / 15 vcode_type /
16 vcode_tag(="12") / 18 new_vcode(="1")`
响应 `DataRes.info(14) = PostAntiInfo`：`4 vcode_md5 / 6 vcode_type /
12 vcode_pic_url`（就是一个 aiCode H5 页，里面是旋转验证）

## 本工具干的事
1. 先发一次真报文 → 拿到 `errno=5` 与三件套（md5 / type / pic_url）
2. 用**同出口**的浏览器打开 pic_url（换出口票据就废）
3. 抓旋转图 → 生成 24 角度拼图 → 等答案文件 → 拟人拖动
4. 过关后在页面里找 `vcode`（BiocFacade 回传的那串），
   或按 `--manual-vcode` 手填
5. 带 `13/14/15` 重发

## 用法
  python tools/tieba_vcode_solve.py --account 4 --forum 飞鱼知州
  echo 180 > data/spin_answer.txt          # 看图后写角度
  python tools/tieba_vcode_solve.py --account 4 --forum 飞鱼知州 --vcode XXX

★ 每一次"触发"都是一次真实写请求，脚本一次只触发一次，失败不自动重试。
"""
from __future__ import annotations

import argparse
import asyncio
import math
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("tieba_vcode_solve")

ANSWER = ROOT / "data" / "spin_answer.txt"
SCREENS = ROOT / "data" / "screens"
DEG_PER_PX = 1.5          # 实测标定：dx=120px → 180°


def _dump_js() -> str:
    return r"""() => {
  const out = {spin: !!document.querySelector('.passMod_spin-background'),
               imgs: [], frames: [], keys: [], text: ''};
  document.querySelectorAll('img').forEach(el => {
    out.imgs.push({cls: el.className || '', src: (el.src || '').slice(0, 120)});
  });
  out.frames = Array.from(document.querySelectorAll('iframe'))
                     .map(f => (f.src || '').slice(0, 140));
  out.keys = Object.keys(window).filter(k =>
      /bioc|vcode|token|result|callback|__/i.test(k)).slice(0, 40);
  try { out.text = (document.body.innerText || '').replace(/\s+/g, ' ')
        .slice(0, 400); } catch (e) {}
  return out;
}"""


def _trigger(account_id: int, forum: str, title: str, content: str) -> dict:
    """发一次报文，拿 PostAntiInfo（取码三件套）。"""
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
                                       content=content, tbs=tbs, stoken=stoken)
            body = await _send(client, ADD_THREAD_PATH, ADD_THREAD_CMD, payload)
        top = parse_proto(body)
        err = parse_proto(top.get(1, b"")) if 1 in top else {}
        data = parse_proto(top.get(2, b"")) if 2 in top else {}
        anti = parse_proto(data.get(14, b"")) if 14 in data else {}
        return {"errno": err.get(1, 0),
                "errmsg": (err.get(2, b"") or b"").decode("utf-8", "replace"),
                "tid": (data.get(2, b"") or b"").decode() if 2 in data else "",
                "anti": anti, "vcode": vcode_from(anti)}

    return asyncio.run(_go())


def _human_drag(s, x0: float, y0: float, dx: float) -> None:
    s.page.mouse.move(x0, y0)
    s.page.wait_for_timeout(random.randint(140, 280))
    s.page.mouse.down()
    s.page.wait_for_timeout(random.randint(60, 140))
    steps = random.randint(18, 26)
    passed = 0.0
    for i in range(1, steps + 1):
        t = i / steps
        target = dx * (1 - (1 - t) ** 2.2)
        step = target - passed
        passed = target
        s.page.mouse.move(x0 + passed, y0 + random.uniform(-1.2, 1.2) * (1 - t * 0.7),
                          steps=1)
        time.sleep(random.uniform(0.012, 0.030))
    back = random.uniform(0.6, 1.6)
    s.page.mouse.move(x0 + dx - back, y0, steps=2)
    time.sleep(random.uniform(0.15, 0.30))
    s.page.mouse.move(x0 + dx, y0, steps=2)
    time.sleep(random.uniform(0.10, 0.22))
    s.page.mouse.up()


def _solve_in_browser(account, pic_url: str, timeout: int) -> dict:
    """打开票据页 → 过旋转 → 尽力取出 vcode。"""
    import cv2
    import numpy as np

    from app.infra.browser import open_session

    res = {"solved": False, "vcode": "", "shot": "", "note": ""}
    s = open_session(account, platform="tieba", headless=True)
    try:
        with s:
            if not s.goto(pic_url):
                res["note"] = "票据页打不开"
                return res
            s.human_pause(1.5, 2.5)
            info = s.page.evaluate(_dump_js())
            print(f"  页面: spin={info['spin']} frames={info['frames'][:2]}")
            print(f"  window 可疑键: {info['keys']}")
            print(f"  正文: {info['text'][:200]}")

            src = ""
            for im in info["imgs"]:
                if "spin-background" in (im["cls"] or ""):
                    src = im["src"]
            if not src:
                res["note"] = "票据页里没有旋转图（可能需要 App 环境）"
                res["shot"] = s.screenshot("vcode-no-spin")
                return res

            # 抓图 → 24 角度拼图 → 等答案
            import requests
            raw = requests.get(src, headers={"User-Agent": s.ua or "Mozilla/5.0"},
                               timeout=20).content
            SCREENS.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%m%d-%H%M%S")
            p = SCREENS / f"vcode-bg-{stamp}.png"
            p.write_bytes(raw)
            img = cv2.imread(str(p), cv2.IMREAD_UNCHANGED)
            if img.shape[2] == 4:
                a = img[:, :, 3:4].astype(np.float32) / 255.0
                img = (img[:, :, :3].astype(np.float32) * a + 255 * (1 - a)).astype(np.uint8)
            h, w = img.shape[:2]
            cell, cols, steps = 160, 6, 24
            rows = math.ceil(steps / cols)
            canvas = np.full((rows * (cell + 22), cols * cell, 3), 245, np.uint8)
            for i in range(steps):
                ang = i * (360 / steps)
                m = cv2.getRotationMatrix2D((w / 2, h / 2), ang, 1.0)
                rot = cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_CUBIC,
                                     borderValue=(245, 245, 245))
                rot = cv2.resize(rot, (cell - 6, cell - 6))
                r, c = divmod(i, cols)
                y0, x0 = r * (cell + 22), c * cell
                canvas[y0:y0 + cell - 6, x0 + 3:x0 + cell - 3] = rot
                cv2.putText(canvas, f"{int(ang)}", (x0 + 6, y0 + cell + 14),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (30, 30, 30), 1, cv2.LINE_AA)
            montage = SCREENS / f"vcode-montage-{stamp}.png"
            cv2.imwrite(str(montage), canvas)
            print(f"  角度拼图: {montage}")

            if ANSWER.exists():
                ANSWER.unlink()
            print(f"  → 写角度到 {ANSWER}", flush=True)
            t0, angle = time.time(), None
            while time.time() - t0 < timeout:
                if ANSWER.exists():
                    try:
                        txt = ANSWER.read_text(encoding="utf-8").strip()
                        if txt:
                            angle = float(txt)
                            break
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(1.0)
            if angle is None:
                res["note"] = "等不到角度，未拖动"
                return res

            handle = ""
            for sel in (".passMod_spin-slider", "[class*='spin'] [class*='btn']",
                        "[class*='slider']"):
                try:
                    if s.page.locator(sel).count():
                        handle = sel
                        break
                except Exception:  # noqa: BLE001
                    continue
            box = s.page.locator(handle).first.bounding_box() if handle else None
            if not box:
                res["note"] = "找不到滑块"
                return res
            _human_drag(s, box["x"] + box["width"] / 2,
                        box["y"] + box["height"] / 2, angle / DEG_PER_PX)
            s.page.wait_for_timeout(3000)
            after = s.page.evaluate(_dump_js())
            print(f"  过关后 URL: {s.page.url[:120]}")
            print(f"  过关后 keys: {after['keys']}")
            res["shot"] = s.screenshot("vcode-after-drag")
            res["solved"] = "captcha" not in s.page.url
            res["note"] = after["text"][:200]
            return res
    finally:
        if not res["shot"]:
            try:
                res["shot"] = s.screenshot("vcode-final")
            except Exception:  # noqa: BLE001
                pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="贴吧发帖验证码全链路")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", required=True)
    ap.add_argument("--title", default="测试")
    ap.add_argument("--content", default="测试一下通道，请忽略。")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--vcode", default="", help="已知答案时直接重发，跳过浏览器")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account

    print("① 触发验证（一次写请求）…")
    first = _trigger(args.account, args.forum, args.title, args.content)
    print(f"   errno={first['errno']} {first['errmsg']}")
    if first.get("tid") and not first["errno"]:
        print(f"✓ 直接发成功 tid={first['tid']}（当前不需要验证码）")
        return 0
    v = first.get("vcode") or {}
    if not v:
        print("✗ 响应里没有取码票据（PostAntiInfo 缺 md5/pic_url）")
        return 3
    print(f"   票据: md5={v['vcode_md5'][:16]}… type={v['vcode_type']}")
    print(f"   pic_url={v['pic_url'][:110]}")

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    vcode = args.vcode
    if not vcode:
        print("\n② 浏览器过旋转验证…")
        r = _solve_in_browser(acc, v["pic_url"], args.timeout)
        print(f"   结果: solved={r['solved']} note={r['note'][:120]}")
        if r["shot"]:
            print(f"   截图: {r['shot']}")
        print("\n★ 到这一步已经能确认：票据页在浏览器里是否可独立完成验证。")
        print("   若 solved=True 但仍取不到 vcode 字符串，说明 BiocFacade 的")
        print("   回传只在 App WebView 内生效 —— 这条路就要改走『浏览器直接发帖』。")
        if not r["vcode"]:
            return 4
        vcode = r["vcode"]

    print(f"\n③ 带答案重发（vcode={vcode[:12]}…）")
    from tools.tieba_publish import (ADD_THREAD_CMD, ADD_THREAD_PATH,
                                     _load_account, _send, parse_proto,
                                     build_add_thread)
    from vendor._compat import aiotieba_session

    bduss, stoken, proxy = _load_account(args.account)

    async def _go():
        async with aiotieba_session(bduss, stoken, proxy_url=proxy) as client:
            await client._Client__init_tbs()
            tbs = client.account.tbs
            fid = await client.get_fid(args.forum)
            payload = build_add_thread(
                client, fid=fid, kw=args.forum, title=args.title,
                content=args.content, tbs=tbs, stoken=stoken,
                vcode=vcode, vcode_md5=v["vcode_md5"],
                vcode_type=v["vcode_type"])
            body = await _send(client, ADD_THREAD_PATH, ADD_THREAD_CMD, payload)
        top = parse_proto(body)
        err = parse_proto(top.get(1, b"")) if 1 in top else {}
        data = parse_proto(top.get(2, b"")) if 2 in top else {}
        return (err.get(1, 0),
                (err.get(2, b"") or b"").decode("utf-8", "replace"),
                (data.get(2, b"") or b"").decode() if 2 in data else "")

    errno, msg, tid = asyncio.run(_go())
    print(f"   errno={errno} {msg} tid={tid}")
    if tid and not errno:
        print(f"\n✓✓ 全链路成功 https://tieba.baidu.com/p/{tid}")
        return 0
    return 5


if __name__ == "__main__":
    raise SystemExit(main())
