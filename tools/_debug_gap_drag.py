# -*- coding: utf-8 -*-
"""★ 调试缺口拼图的「拖动没生效」：打印 handle 定位、坐标、拖动前后位置。

只发一发触发，打开票据页，**等 puzzle 题型**（刷到为止），打印：
- 所有 clickable 候选与 bounding box
- `_find_handle` 选中的选择器、bounding box
- bg/blk 的 rect、ONNX 缺口、算出的 dx
- 拖动前 blk.x、拖动后 blk.x、拖动后文本、滑块按钮帧间位移

用途：定位「ONNX 解出缺口、但滑块纹丝不动」到底卡在 handle 选错、
坐标错、还是拖动手势不被识别。

用法:
    python -m tools._debug_gap_drag --account 4 --tid 11235719941 --confirm
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

from tools.tieba_publish import (  # noqa: E402
    ADD_POST_CMD, ADD_POST_PATH, _decode_response, _load_account, _send,
    build_add_post,
)

_DUMP_JS = r"""() => {
  const cls = [];
  document.querySelectorAll('[class]').forEach(el => {
    const c = el.className;
    if (typeof c === 'string' && /passMod|puzzle|spin|slider|slide|track|btn/i.test(c)) {
      const r = el.getBoundingClientRect();
      cls.push({tag: el.tagName, cls: c.slice(0,100),
                x: Math.round(r.x), y: Math.round(r.y),
                w: Math.round(r.width), h: Math.round(r.height),
                vis: el.offsetParent !== null});
    }
  });
  let text = '';
  try { text = (document.body.innerText||'').replace(/\s+/g,' ').slice(0,200); } catch(e){}
  return {cls, text};
}"""


def _debug(pic_url: str, account_id: int, do_drag: bool) -> dict:
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session
    from app.infra.tieba_slider import dump as _dump, _pick, _find_handle, _reroll
    from app.infra.captcha_gap import gap_from_image, drag_dx
    from app.infra.tieba_slider import drag as _drag

    db = get_session_factory()()
    acc = db.get(Account, account_id)
    out: dict = {"pic_url": pic_url, "kinds": []}
    with open_session(acc, platform="tieba", headless=True) as s:
        if not s.goto(pic_url):
            out["note"] = "打不开"
            return out
        bg = blk = None
        info = {}
        for attempt in range(8):
            for _ in range(20):
                s.human_pause(0.6, 0.9)
                info = s.page.evaluate(_DUMP_JS) or {}
                bg, blk = _pick(_dump(s.page))
                loading = any("verify-loading" in c["cls"] and "status-show" in c["cls"]
                              for c in info.get("cls", []))
                if bg and blk and bg["rect"]["w"] > 60 and blk["rect"]["w"] > 8 and not loading:
                    break
                if not loading and info.get("text") and "加载中" not in info.get("text", ""):
                    break
            kind = "puzzle" if (bg and blk and bg["rect"]["w"] > 60) else "other"
            out["kinds"].append({"kind": kind, "text": info.get("text", "")[:60]})
            if kind == "puzzle":
                break
            if attempt < 7:
                _reroll(s.page)

        out["all_elements"] = info.get("cls", [])
        out["text_before"] = info.get("text", "")
        out["bg_rect"] = bg["rect"] if bg else None
        out["blk_rect"] = blk["rect"] if blk else None
        if not (bg and blk):
            out["note"] = "没等到 puzzle 题型"
            return out

        # ONNX 缺口
        png = Path("data/screens") / f"debug-gap-{time.strftime('%m%d-%H%M%S')}.png"
        png.parent.mkdir(parents=True, exist_ok=True)
        cls0 = (bg["cls"] or "").split()[0]
        s.page.locator(f".{cls0}").first.screenshot(path=str(png))
        gap = gap_from_image(png)
        out["gap"] = gap
        out["bg_png"] = str(png)

        # handle 候选
        handle = _find_handle(s.page, _dump(s.page))
        out["handle"] = handle
        try:
            b = s.page.locator(handle).first.bounding_box() if handle else None
            out["handle_box"] = b
        except Exception as exc:  # noqa: BLE001
            out["handle_box"] = f"err: {exc}"
            b = None

        # 滑块按钮的初始位置（所有含 btn/slide 的可见元素）
        btn = [e for e in info.get("cls", []) if e.get("vis") and ("btn" in e["cls"] or "slide-control" in e["cls"])]
        out["btn_candidates"] = btn

        if do_drag and b and gap.get("x") is not None:
            img_w = 0
            try:
                from PIL import Image
                with Image.open(png) as im:
                    img_w = im.width
            except Exception:  # noqa: BLE001
                pass
            css_w = bg["rect"]["w"] or img_w or 1
            scale = (img_w / css_w) if img_w else 1.0
            gap_x_css = float(gap["x"]) / (scale or 1.0)
            block_offset = float(blk["rect"]["x"] - bg["rect"]["x"])
            dx = drag_dx(gap_x_css, block_offset)
            out["scale"] = scale
            out["gap_x_css"] = gap_x_css
            out["block_offset"] = block_offset
            out["dx"] = dx
            x0 = b["x"] + b["width"] / 2
            y0 = b["y"] + b["height"] / 2
            out["drag_from"] = [round(x0, 1), round(y0, 1)]

            # 拖动前：滑块按钮 + 拼图块的 x
            def _btn_x():
                try:
                    bb = s.page.locator(handle).first.bounding_box()
                    return round(bb["x"], 1) if bb else None
                except Exception:  # noqa: BLE001
                    return None

            def _blk_x():
                d2 = _dump(s.page)
                _, b2 = _pick(d2)
                return round(b2["rect"]["x"], 1) if b2 else None

            out["btn_x_before"] = _btn_x()
            out["blk_x_before"] = _blk_x()
            try:
                _drag(s.page, dx, x0=x0, y0=y0)
                out["drag_ok"] = True
            except Exception as exc:  # noqa: BLE001
                out["drag_ok"] = f"err: {exc}"
            s.page.wait_for_timeout(2500)
            out["btn_x_after"] = _btn_x()
            out["blk_x_after"] = _blk_x()
            try:
                after = s.page.evaluate(_DUMP_JS) or {}
                out["text_after"] = after.get("text", "")
            except Exception:  # noqa: BLE001
                pass
            try:
                out["shot_after"] = s.screenshot("debug-gap-after")
            except Exception:  # noqa: BLE001
                pass
    return out


async def _run(account: int, tid: int, content: str, do_drag: bool) -> dict:
    from vendor._compat import aiotieba_session

    bduss, stoken, proxy = _load_account(account)
    out: dict = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "account": account}
    async with aiotieba_session(bduss, stoken, proxy_url=proxy) as client:
        await client._Client__init_tbs()
        tbs = client.account.tbs
        posts = await client.get_posts(tid, rn=2)
        fid = getattr(posts.forum, "fid", 0)
        kw = getattr(posts.forum, "fname", "") or ""
        raw = await _send(client, ADD_POST_PATH, ADD_POST_CMD,
                          build_add_post(client, fid=fid, kw=kw, tid=tid,
                                         content=content, tbs=tbs, stoken=stoken))
        r = _decode_response(raw)
        out["trigger"] = r
        v = r.get("vcode") or {}
        if v.get("pic_url"):
            out["vcode_md5"] = v.get("vcode_md5")
            out["debug"] = await asyncio.to_thread(_debug, v["pic_url"], account, do_drag)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="调试缺口拖动")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", type=int, required=True)
    ap.add_argument("--content", default="资料整理得挺全，感谢分享，收藏了慢慢看。")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--drag", action="store_true", help="实际拖动（会提交答案）")
    args = ap.parse_args(argv)
    if not args.confirm:
        print("写请求，加 --confirm")
        return 2

    out = asyncio.run(_run(args.account, args.tid, args.content, args.drag))
    p = Path("data") / f"debug_gap_{time.strftime('%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    d = out.get("debug") or {}
    print(f"触发 errno={out['trigger'].get('errno')}")
    print(f"题型序列: {[k['kind'] for k in d.get('kinds', [])]}")
    print(f"文本(前): {d.get('text_before','')[:80]!r}")
    print(f"bg={d.get('bg_rect')} blk={d.get('blk_rect')}")
    print(f"gap={d.get('gap')}")
    print(f"handle={d.get('handle')!r} box={d.get('handle_box')}")
    print(f"btn候选={[(e['cls'], e['x'], e['y'], e['w'], e['h']) for e in d.get('btn_candidates', [])]}")
    if args.drag:
        print(f"scale={d.get('scale')} gap_x_css={d.get('gap_x_css')} dx={d.get('dx')}")
        print(f"drag_from={d.get('drag_from')} drag_ok={d.get('drag_ok')}")
        print(f"btn_x: {d.get('btn_x_before')} -> {d.get('btn_x_after')}")
        print(f"blk_x: {d.get('blk_x_before')} -> {d.get('blk_x_after')}")
        print(f"文本(后): {d.get('text_after','')[:80]!r}")
        print(f"截图: {d.get('shot_after')}")
    print(f"落盘: {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
