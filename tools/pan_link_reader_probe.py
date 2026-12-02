# -*- coding: utf-8 -*-
"""★ 读者视角验活 —— 这条链**别人点开**看到的是什么。

为什么不能用我们自己的 cookie 判:`inspect_share` 用账号 cookie 探,
而"分享者被封"这件事对不同视角的反应不同 —— 只有**匿名**那一探才是
读者真正会遇到的结果。自己号能读到、读者读不到,是最坏的一种"假绿"。

双视角输出,四态分开:
  `both_ok`    匿名+带 cookie 都通 → 链真活着
  `reader_dead` 匿名失败 → **读者打不开**,不管我们自己能不能读
  `self_only`  匿名失败但带 cookie 通 → 只对我们可见,等于死链
  `unknown`    网络/限流 → 不下结论(第 ㉗ 条)

```bash
python tools/pan_link_reader_probe.py --kind quark --limit 160
python tools/pan_link_reader_probe.py --kind quark --url https://pan.quark.cn/s/xxx
python tools/pan_link_reader_probe.py --kind quark --control   # 顺手探一条公开链做对照
```
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

import requests  # noqa: E402

from vendor.quark_transfer import COMMON_PARAMS, QUARK_UA, SHARE_RE  # noqa: E402

_TOKEN = "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"


def _hdr(cookie: str = "") -> dict:
    h = {"User-Agent": QUARK_UA, "Accept": "application/json, text/plain, */*",
         "Origin": "https://pan.quark.cn", "Referer": "https://pan.quark.cn/",
         "Content-Type": "application/json"}
    if cookie:
        h["Cookie"] = cookie
    return h


def _probe(url: str, cookie: str = "", timeout: float = 12.0) -> tuple[int, str, str]:
    """→ `(code, message, title)`。code=0 表示通。异常归一成 code=-1。"""
    m = SHARE_RE.search(url or "")
    if not m:
        return -1, "不是夸克分享链", ""
    try:
        r = requests.post(_TOKEN, params=dict(COMMON_PARAMS),
                          json={"pwd_id": m.group(1), "passcode": ""},
                          headers=_hdr(cookie), timeout=timeout)
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}", ""
    code = d.get("code")
    title = str((d.get("data") or {}).get("title") or "")
    msg = str(d.get("message") or d.get("msg") or "")
    if code in (None, 0, 200):
        return 0, "", title
    return int(code or -1), msg, title


def _classify(anon: tuple, selfv: tuple | None) -> str:
    a_code, a_msg, _ = anon
    if a_code == 0:
        return "both_ok" if (selfv is None or selfv[0] == 0) else "both_ok"  # 读者能开就算活
    if a_code == -1:
        return "unknown"
    if selfv is not None and selfv[0] == 0:
        return "self_only"
    return "reader_dead"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="quark", choices=["quark"])
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--url", default="")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--control", action="store_true",
                    help="另外探一条公开对照链(确认匿名视角本身可用)")
    ap.add_argument("--fix", action="store_true",
                    help="把 reader_dead/self_only 的链在库里标成 alive=0")
    a = ap.parse_args()

    from app.db.database import get_session_factory
    from app.db.models import PanAccount, PanLink
    from app.services import pan_accounts

    db = get_session_factory()()
    try:
        cookie = ""
        row = (db.query(PanAccount)
               .filter(PanAccount.kind == "quark", PanAccount.enabled == 1).first())
        if row is not None:
            cookie = pan_accounts.read_cookie(row)

        if a.control:
            # 公开对照链:一条不存在的 id 会回 41004/找不到,一条公开链会回 title。
            # 这里只验证"匿名通道本身回得出结构化 code",不验证具体某条链。
            c, m, _t = _probe("https://pan.quark.cn/s/000000000000")
            print(f"[对照] 结构上不存在的 id → code={c} msg={m[:40]!r}")
            print("        能回结构化 code(不是网络异常)即说明**匿名探针本身可用**")

        if a.url:
            anon = _probe(a.url)
            selfv = _probe(a.url, cookie) if cookie else None
            print(f"{a.url}\n  匿名: {anon}\n  带cookie: {selfv}"
                  f"\n  判定: {_classify(anon, selfv)}")
            if anon[2]:
                print(f"  读者可见标题: {anon[2]!r}")
            return

        rows = [r for r in db.query(PanLink).filter(
            PanLink.kind == a.kind, PanLink.our_url != "").all()][:a.limit]
        print(f"探活 {len(rows)} 条 {a.kind} 自有链(并发 {a.workers},双视角)…")
        urls = [r.our_url for r in rows]

        def work(u: str):
            anon = _probe(u)
            selfv = _probe(u, cookie) if cookie else None
            return u, anon, selfv

        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            results = list(ex.map(work, urls))

        from collections import Counter

        tally: Counter = Counter()
        dead_ids: list[int] = []
        by_url = {r.our_url: r for r in rows}
        for u, anon, selfv in results:
            st = _classify(anon, selfv)
            tally[st] += 1
            if st in ("reader_dead", "self_only"):
                dead_ids.append(by_url[u].id)
            if st != "both_ok" and len(dead_ids) <= 6:
                print(f"  {st}: {u} 匿名={anon[0]}/{anon[1][:34]!r}")
        print(f"\n结果: {dict(tally)}")
        print(f"读者视角可用 {tally.get('both_ok', 0)} / 共 {len(results)}")

        if a.fix and dead_ids:
            from datetime import datetime

            for r in db.query(PanLink).filter(PanLink.id.in_(dead_ids)).all():
                r.alive = 0
                r.alive_reason = "读者视角打不开(匿名探测)"
                r.alive_checked_at = datetime.now()
            db.commit()
            print(f"已标记 alive=0:{len(dead_ids)} 条")
    finally:
        db.close()


if __name__ == "__main__":
    main()
