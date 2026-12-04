# -*- coding: utf-8 -*-
"""只读探测第二轮：验证微博 reads 是否真浏览量 + 知乎响应全字段。

承接 _probe_metric_fields.py 的发现：
- 微博 statuses/show 有 `data.reads`（疑似阅读数），要打多条看数值是否合理。
- 知乎 answers/{id} 没浏览量，dump 全字段找其它可用指标（赞同/评论）。
零写入；知乎只读 1 发且先等 5s（上一轮刚打过一发，遵守读侧纪律）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.adapters.weibo import WeiboAdapter  # noqa: E402
from app.adapters.zhihu import ZhihuAdapter  # noqa: E402
from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.credentials import credential_of  # noqa: E402
from app.infra.http import request_via  # noqa: E402


def probe_weibo_reads(db):
    acc = db.get(Account, 3)
    ck = credential_of(acc, "sub")
    a = WeiboAdapter()
    ctx = a.ctx(acc, mobile=True, xhr=True)
    mids = [
        ("5369631894407038", "11-26"),
        ("5369264342305613", "11-25"),
        ("5368904780088406", "11-24"),
        ("5368544512444616", "11-23"),
        ("5368182410056088", "11-22"),
    ]
    print("=== 微博 reads 字段验证（multiple mids）:")
    for mid, label in mids:
        try:
            r = request_via(ctx, "GET", "https://m.weibo.cn/statuses/show",
                            cookie=ck, params={"id": mid},
                            headers={"MWeibo-Pwa": "1",
                                     "Referer": f"https://m.weibo.cn/detail/{mid}"},
                            timeout=15)
            if r.status_code != 200:
                print(f"  {mid} {label}: HTTP {r.status_code}")
                continue
            d = r.json()
            m = d.get("data") or {}
            print(f"  {mid} {label}: reads={m.get('reads')} "
                  f"reposts={m.get('reposts_count')} "
                  f"comments={m.get('comments_count')} "
                  f"attitudes={m.get('attitudes_count')} ok={d.get('ok')}")
        except Exception as exc:  # noqa: BLE001
            print(f"  {mid} {label}: ERR {type(exc).__name__} {str(exc)[:80]}")


def probe_zhihu_fields(db):
    print("\n=== 知乎回答字段全 dump（等 6s 后打 1 发）:")
    time.sleep(6)
    acc = db.get(Account, 5)
    ck = credential_of(acc, "cookie")
    a = ZhihuAdapter()
    ctx = a.ctx(acc)
    aid = "2109368686981149327"
    try:
        r = request_via(ctx, "GET", f"https://www.zhihu.com/api/v4/answers/{aid}",
                        cookie=ck, headers={"Referer": "https://www.zhihu.com/"},
                        timeout=15)
        print(f"  HTTP {r.status_code}")
        if r.status_code != 200:
            return
        d = r.json()
        print("  数字/布尔字段:")
        for k in sorted(d.keys()):
            v = d[k]
            if isinstance(v, (int, float, bool)) and v is not None:
                print(f"    {k} = {v}")
        print(f"  全部字段({len(d)}): {sorted(d.keys())}")
    except Exception as exc:  # noqa: BLE001
        print(f"  ERR {type(exc).__name__} {str(exc)[:100]}")


def main() -> int:
    with get_session_factory()() as db:
        probe_weibo_reads(db)
        probe_zhihu_fields(db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
