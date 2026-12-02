# -*- coding: utf-8 -*-
"""★ 百度/夸克自有链的**读者视角**批量验活（匿名,不带任何 cookie）。

判定只用**读者能看到的东西**:
  百度 —— 页面 `<title>`:`链接不存在 / 分享已取消 / 已被删除` ⇒ 死;
         `请输入提取码` / 正常文件名 ⇒ 活(需码不等于死)。
  夸克 —— `sharepage/token` 的 code:0 ⇒ 活;41031/41019/41012/41006 ⇒ 死。

★ 为什么必须匿名:用自己账号的 cookie 判,会把"我方账号被封"和"链本身
  死了"混成一个结论 —— 2026-11-24 夸克那 194 条就是这么被骗了半年的。

```bash
python tools/link_readers_view.py --kind baidu
python tools/link_readers_view.py --kind quark --limit 200
python tools/link_readers_view.py --kind baidu --fix
```
"""
from __future__ import annotations

import argparse
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

import requests  # noqa: E402

_UA = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0",
]
_BAIDU_DEAD = ("链接不存在", "分享已取消", "已被删除", "分享的文件已经被取消",
               "你访问的页面不存在", "链接错误")
_QUARK_DEAD_CODES = {41006, 41012, 41019, 41031, 41032}


def probe_baidu(url: str) -> tuple[str, str, str]:
    """→ `(verdict, detail, title)`;verdict ∈ ok/dead/unknown。"""
    surl = url.split("/s/1")[-1].split("?")[0].strip("/")
    if not surl:
        return "unknown", "不是百度分享链", ""
    try:
        r = requests.get(f"https://pan.baidu.com/s/1{surl}",
                         headers={"User-Agent": random.choice(_UA)},
                         timeout=20, allow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        return "unknown", f"{type(exc).__name__}", ""
    h = r.text or ""
    m = re.search(r"<title>([^<]{0,80})", h)
    title = (m.group(1) if m else "").strip()
    if any(k in title for k in _BAIDU_DEAD) or any(k in h[:4000] for k in _BAIDU_DEAD):
        return "dead", title[:60], title
    if len(h) < 3000:
        return "unknown", f"页面过短({len(h)})", title
    return "ok", "", title


def probe_quark(url: str) -> tuple[str, str, str]:
    from vendor.quark_transfer import COMMON_PARAMS, QUARK_UA, SHARE_RE

    m = SHARE_RE.search(url or "")
    if not m:
        return "unknown", "不是夸克分享链", ""
    try:
        r = requests.post("https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token",
                          params=dict(COMMON_PARAMS),
                          json={"pwd_id": m.group(1), "passcode": ""},
                          headers={"User-Agent": QUARK_UA,
                                   "Accept": "application/json, text/plain, */*",
                                   "Origin": "https://pan.quark.cn",
                                   "Referer": "https://pan.quark.cn/",
                                   "Content-Type": "application/json"},
                          timeout=15)
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        return "unknown", f"{type(exc).__name__}", ""
    code = d.get("code")
    title = str((d.get("data") or {}).get("title") or "")
    if code in (None, 0, 200):
        return "ok", "", title
    msg = str(d.get("message") or "")
    if code in _QUARK_DEAD_CODES or "封禁" in msg or "失效" in msg or "不存在" in msg:
        return "dead", f"{code}:{msg[:40]}", ""
    return "unknown", f"{code}:{msg[:40]}", ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", required=True, choices=["baidu", "quark"])
    ap.add_argument("--field", default="our", choices=["our", "origin"],
                    help="探哪一列:our=我们转存的链 / origin=别人那条原链")
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--status", default="",
                    help="只看这些状态的链,逗号分隔(pending,done,reused…)")
    ap.add_argument("--fix", action="store_true",
                    help="把判决写回库(our→alive*,origin→src_alive*)")
    a = ap.parse_args()

    from app.db.database import get_session_factory
    from app.db.models import PanLink

    col = PanLink.our_url if a.field == "our" else PanLink.origin_url
    db = get_session_factory()()
    try:
        q = db.query(PanLink).filter(PanLink.kind == a.kind, col != "")
        if a.status:
            q = q.filter(PanLink.status.in_(
                [s.strip() for s in a.status.split(",") if s.strip()]))
        if a.field == "origin":
            # 原链探过就跳过:1,239 条逐条重探没意义,只补没结论的
            q = q.filter(PanLink.src_alive.is_(None))
        rows = q.limit(a.limit).all()
        print(f"读者视角探活 {a.kind}.{a.field} {len(rows)} 条(匿名,并发 {a.workers})…")
        fn = probe_baidu if a.kind == "baidu" else probe_quark

        def work(r):
            target = r.our_url if a.field == "our" else r.origin_url
            v, d, t = fn(target)
            if a.kind == "baidu":
                time.sleep(random.uniform(0, 0.5))   # 百度对并发敏感
            return r.id, target, v, d, t

        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            out = list(ex.map(work, rows))

        from collections import Counter

        tally = Counter(x[2] for x in out)
        for rid, url, v, d, t in out:
            if v != "ok":
                print(f"  {v}: {url[:56]} {d[:40]}")
        print(f"\n结果: {dict(tally)}  → 读者可打开 {tally.get('ok',0)}/{len(out)}")

        if a.fix:
            from datetime import datetime

            by_id = {x[0]: x for x in out}
            for r in db.query(PanLink).filter(PanLink.id.in_(list(by_id))).all():
                _rid, _u, v, d, t = by_id[r.id]
                val = 1 if v == "ok" else (0 if v == "dead" else None)
                now = datetime.now()
                if a.field == "our":
                    r.alive = val
                    r.alive_reason = (d or "")[:120]
                    r.alive_checked_at = now
                else:
                    r.src_alive = val
                    r.src_alive_reason = (d or "")[:120]
                    r.src_checked_at = now
                    if t:
                        r.src_title = t[:255]
            db.commit()
            print(f"已写回 {a.field} 判决:{len(by_id)} 条")
    finally:
        db.close()


if __name__ == "__main__":
    main()
