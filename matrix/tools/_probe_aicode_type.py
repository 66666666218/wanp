# -*- coding: utf-8 -*-
"""★ 探测 AIcode 回帖验证码的**子题型**（不重发、不提交）。

## 为什么单独做

`ctype=p_puzzle` 是"拼图大类"，SDK 里同时有 spin（旋转）/ puzzle（缺口）/
slide / track / click 五种实现 —— **每次出哪种是随机的**。
如果出的是缺口拼图，现有 ONNX（`captcha_gap`）就能直接解，根本不用视觉模型；
只有出旋转码才需要额外能力。所以打 field13 之前必须先看清当前是哪一种。

## 纪律

- 只发**一发触发**（AddPost 必然被验证码拦下、不会真发出帖子），
  打开票据页 dump 题型，**绝不重发、绝不拖动提交**。
- 现场落盘 `data/aicode_probe_*.json` + 截图。

用法:
    python -m tools._probe_aicode_type --account 4 --tid 11235719941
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
    if (typeof c === 'string' && /passMod|puzzle|spin|slider|slide|track|gap|block/i.test(c)) {
      const r = el.getBoundingClientRect();
      cls.push({cls: c.slice(0,120), w: Math.round(r.width), h: Math.round(r.height),
                tag: el.tagName});
    }
  });
  const imgs = [];
  document.querySelectorAll('img').forEach(el => imgs.push({
    cls: (el.className||'').slice(0,80), src: (el.currentSrc||el.src||'').slice(0,120)}));
  let text = '';
  try { text = (document.body.innerText||'').replace(/\s+/g,' ').slice(0,300); } catch(e){}
  return {cls, imgs, text};
}"""

_SPIN = ("spin", "使图片为正")
_GAP = ("puzzle-background", "puzzle-block")
_SLIDE = ("slide", "slider")
_TRACK = ("track", "匹配曲线", "曲线")


def _classify(info: dict) -> str:
    """按 DOM class + 文案判断子题型。"""
    blob = " ".join(c["cls"] for c in info.get("cls", [])) + " " + info.get("text", "")
    low = blob.lower()
    if any(k in low for k in _SPIN):
        return "spin(旋转码)"
    if any(k in low for k in _GAP):
        return "puzzle(缺口拼图)"
    if any(k in low for k in _TRACK):
        return "track(曲线匹配)"
    if any(k in low for k in _SLIDE):
        return "slide(滑块)"
    return "unknown"


def _probe(pic_url: str, account_id: int, max_rerolls: int = 6) -> dict:
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session
    from app.infra.tieba_slider import dump as _dump, _pick, _reroll

    db = get_session_factory()()
    acc = db.get(Account, account_id)
    out: dict = {"pic_url": pic_url, "kinds": []}
    with open_session(acc, platform="tieba", headless=True) as s:
        if not s.goto(pic_url):
            out["note"] = "票据页打不开"
            return out

        info = {}
        bg = blk = None
        for attempt in range(max_rerolls + 1):
            # ★ 等图片真正渲染：SDK 动态加载，刚进来 puzzle-background 是 0x0
            #   （"加载中..."），此时截图空白、ONNX 必报 conf=0。
            for _ in range(20):
                s.human_pause(0.7, 1.0)
                info = s.page.evaluate(_DUMP_JS) or {}
                bg, blk = _pick(_dump(s.page))
                loading = any("verify-loading" in c["cls"] and "status-show" in c["cls"]
                              for c in info.get("cls", []))
                if bg and blk and bg["rect"]["w"] > 60 and blk["rect"]["w"] > 8 and not loading:
                    break
                if not loading and info.get("text") and "加载中" not in info.get("text", ""):
                    break
            kind = _classify(info)
            out["kinds"].append(kind)
            if kind.startswith("puzzle") and bg and blk:
                break
            if attempt < max_rerolls and not _reroll(s.page):
                out["reroll_stopped"] = "找不到刷新控件"
                break

        out["info"] = info
        out["kind"] = _classify(info)
        out["bg_rect"] = bg["rect"] if bg else None
        out["blk_rect"] = blk["rect"] if blk else None
        try:
            out["shot"] = s.screenshot("aicode-probe")
        except Exception:  # noqa: BLE001
            pass
        # 若是缺口拼图，截背景图跑 ONNX，看缺口是否识别得出来
        if out["kind"].startswith("puzzle") and bg and blk:
            try:
                png = Path("data/screens") / f"aicode-gap-{time.strftime('%m%d-%H%M%S')}.png"
                png.parent.mkdir(parents=True, exist_ok=True)
                cls0 = (bg["cls"] or "").split()[0]
                s.page.locator(f".{cls0}").first.screenshot(path=str(png))
                from app.infra.captcha_gap import gap_from_image
                out["gap"] = gap_from_image(png)
                out["bg_png"] = str(png)
            except Exception as exc:  # noqa: BLE001
                out["gap_err"] = f"{type(exc).__name__}: {exc}"
    return out


async def _run(account: int, tid: int, content: str) -> dict:
    from vendor._compat import aiotieba_session

    bduss, stoken, proxy = _load_account(account)
    out: dict = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "account": account, "tid": tid}
    async with aiotieba_session(bduss, stoken, proxy_url=proxy) as client:
        await client._Client__init_tbs()
        tbs = client.account.tbs
        posts = await client.get_posts(tid, rn=1)
        fid = getattr(posts.forum, "fid", 0)
        kw = getattr(posts.forum, "fname", "") or ""
        out["session"] = {"fid": fid, "kw": kw}
        raw = await _send(client, ADD_POST_PATH, ADD_POST_CMD,
                          build_add_post(client, fid=fid, kw=kw, tid=tid,
                                         content=content, tbs=tbs, stoken=stoken))
        r = _decode_response(raw)
        out["trigger"] = r
        v = r.get("vcode") or {}
        if v.get("pic_url"):
            out["pic_url"] = v["pic_url"]
            out["vcode_md5"] = v.get("vcode_md5")
            out["vcode_type"] = v.get("vcode_type")
            out["probe"] = await asyncio.to_thread(_probe, v["pic_url"], account)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="探测 AIcode 验证码子题型")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", type=int, required=True)
    ap.add_argument("--content", default="资料整理得挺全，感谢分享，收藏了慢慢看。")
    ap.add_argument("--confirm", action="store_true", help="确认发这一发触发请求")
    args = ap.parse_args(argv)

    if not args.confirm:
        print("这是写请求（AddPost 触发）。加 --confirm 确认。")
        return 2

    out = asyncio.run(_run(args.account, args.tid, args.content))
    p = Path("data") / f"aicode_probe_{time.strftime('%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"触发 errno={out['trigger'].get('errno')} errmsg={out['trigger'].get('errmsg')}")
    pr = out.get("probe") or {}
    print(f"题型: {pr.get('kind')}")
    if pr.get("info"):
        print(f"  DOM passMod元素: {[c['cls'] for c in pr['info']['cls']][:8]}")
        print(f"  文本: {pr['info'].get('text','')[:100]!r}")
    if pr.get("gap"):
        print(f"  缺口: {pr['gap']}")
    if pr.get("shot"):
        print(f"  截图: {pr['shot']}")
    print(f"落盘: {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
