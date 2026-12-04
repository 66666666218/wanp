# -*- coding: utf-8 -*-
"""只读探测：微博/知乎的单帖接口里到底有没有浏览量字段。

2026-11-27 用户要补微博/知乎的流量采集。代码注释说"平台不公开 views"，
但那是当初的判断 —— 先把它证伪或证实，再决定怎么补。本脚本**零写入**：
只 GET 各一次、列出返回体所有字段，不碰发帖、不改库。
知乎读侧受限（#5 imfrozen 反复）：只打 1 发，撞 403 立刻停，不重试。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.adapters.weibo import WeiboAdapter  # noqa: E402
from app.adapters.zhihu import ZhihuAdapter  # noqa: E402
from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.credentials import credential_of  # noqa: E402
from app.infra.http import request_via  # noqa: E402

VIEW_KEYS = ("view", "read", "visit", "browse", "impression", "exposure", "hit", "pv")
INTEREST = ("reposts_count", "comments_count", "attitudes_count", "voteup_count",
            "comment_count", "reads_count", "view_count", "visit_count")


def _walk(obj, prefix="", depth=0, out=None):
    """递归列出所有叶子键，标出疑似浏览量字段。"""
    if out is None:
        out = []
    if depth > 5:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            flag = "  ★VIEW?" if any(t in k.lower() for t in VIEW_KEYS) else ""
            if not isinstance(v, (dict, list)):
                mark = "  #interest" if k in INTEREST else ""
                out.append(f"{prefix}{k} = {str(v)[:60]}{flag}{mark}")
            _walk(v, prefix + k + ".", depth + 1, out)
    elif isinstance(obj, list) and obj:
        _walk(obj[0], prefix + "[0].", depth + 1, out)
    return out


def probe_weibo(db):
    acc = db.get(Account, 3)
    ck = credential_of(acc, "sub")
    a = WeiboAdapter()
    ctx = a.ctx(acc, mobile=True, xhr=True)
    mid = "5369631894407038"  # 11-26 发的那条
    print(f"=== 微博 #{acc.id} cookie={len(ck)} mid={mid}")
    hits = []
    for name, url, headers in (
        ("m.weibo.cn/statuses/show", "https://m.weibo.cn/statuses/show",
         {"MWeibo-Pwa": "1", "Referer": f"https://m.weibo.cn/detail/{mid}"}),
    ):
        try:
            r = request_via(ctx, "GET", url, cookie=ck, params={"id": mid},
                            headers=headers, timeout=15)
            print(f"[{name}] HTTP {r.status_code}")
            body = r.json()
            print(f"  ok={body.get('ok')} top keys={sorted(body.keys())[:20]}")
            lines = _walk(body)
            for ln in lines:
                if "VIEW?" in ln or "#interest" in ln:
                    print("   ", ln)
            print(f"  (总叶子 {len(lines)} 个，只列疑似浏览/互动字段)")
        except Exception as exc:  # noqa: BLE001
            print(f"[{name}] 失败: {type(exc).__name__} {str(exc)[:100]}")


def probe_zhihu(db):
    acc = db.get(Account, 5)
    ck = credential_of(acc, "cookie")
    a = ZhihuAdapter()
    ctx = a.ctx(acc)
    aid = "2109368686981149327"  # 11-26 发的那条回答
    print(f"=== 知乎 #{acc.id} cookie={len(ck)} aid={aid}（只打 1 发）")
    try:
        r = request_via(ctx, "GET", f"https://www.zhihu.com/api/v4/answers/{aid}",
                        cookie=ck, headers={"Referer": "https://www.zhihu.com/"},
                        timeout=15)
        print(f"  HTTP {r.status_code}")
        if r.status_code == 403:
            print("  ✗ 403 —— 受限，立即停，不重试")
            return
        body = r.json()
        lines = _walk(body)
        for ln in lines:
            if "VIEW?" in ln or "#interest" in ln:
                print("   ", ln)
        print(f"  (总叶子 {len(lines)} 个，只列疑似浏览/互动字段)")
    except Exception as exc:  # noqa: BLE001
        print(f"  失败: {type(exc).__name__} {str(exc)[:100]}")


def main() -> int:
    with get_session_factory()() as db:
        probe_weibo(db)
        print()
        probe_zhihu(db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
