# -*- coding: utf-8 -*-
"""同行简介采集(2026-11-06,用户要求「看同行的简介然后去模仿」)。

数据源:采集库 source_posts.author_uid(知乎 146 / 微博 55 个同行)。
- 知乎:`api/v4/members/{url_token}?include=headline,description`
  (2026-11-06 实测登录 cookie 可用,游客墙只挡匿名)
- 微博:`m.weibo.cn/api/container/getIndex?type=uid&value={uid}`,
  匿名 432,必须带本库微博号的登录 cookie

礼貌纪律:每请求间隔 2~4s,单轮上限 --limit(默认 30/平台)。
输出:data/peer_bios.json(原始)+ 控制台摘要。
只抓公开资料,读操作,与养号浏览同一危险等级。
"""
from __future__ import annotations

import json
import random
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "peer_bios.json"

_UA_ZH = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_UA_WB = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
          "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url: str, headers: dict, timeout: int = 15) -> dict | None:
    try:
        with _OPENER.open(urllib.request.Request(url, headers=headers),
                          timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - 单个失败不断轮
        return None


def _zh_cookie() -> str:
    import sys
    sys.path.insert(0, str(ROOT))
    from app.db.database import get_session_factory
    from app.services.question_targets import _zh_cookie as _q

    with get_session_factory()() as db:
        return _q(db)


def _wb_cookie() -> str:
    import sys
    sys.path.insert(0, str(ROOT))
    from app.db.database import get_session_factory
    from app.adapters.base import get_adapter
    from app.db.models import Account
    from sqlalchemy import select

    with get_session_factory()() as db:
        acc = db.scalars(select(Account).where(
            Account.platform == "weibo",
            Account.enabled.is_(True))).first()
        if not acc:
            return ""
        return get_adapter("weibo")._cookie(acc)


def main(limit: int = 30) -> None:
    import sqlite3

    db = sqlite3.connect(ROOT / "data" / "matrix.db")
    out: dict[str, list] = {"zhihu": [], "weibo": []}

    zh_ck = _zh_cookie()
    if zh_ck:
        rows = db.execute(
            "select distinct author_uid, author_name from source_posts "
            "where platform='zhihu' and author_uid != '' "
            "order by random() limit ?", (limit,)).fetchall()
        for uid, name in rows:
            d = _get(
                f"https://www.zhihu.com/api/v4/members/{uid}"
                "?include=headline,description,answer_count,"
                "articles_count,follower_count",
                {"User-Agent": _UA_ZH, "Cookie": zh_ck})
            if d:
                out["zhihu"].append({
                    "uid": uid, "name": d.get("name") or name,
                    "headline": d.get("headline") or "",
                    "description": d.get("description") or "",
                    "followers": d.get("follower_count") or 0,
                    "answers": d.get("answer_count") or 0,
                    "articles": d.get("articles_count") or 0})
            time.sleep(random.uniform(2.0, 4.0))
        print(f"知乎: 抓到 {len(out['zhihu'])}/{len(rows)}")

    wb_ck = _wb_cookie()
    if wb_ck:
        rows = db.execute(
            "select distinct author_uid, author_name from source_posts "
            "where platform='weibo' and author_uid != '' "
            "order by random() limit ?", (limit,)).fetchall()
        for uid, name in rows:
            d = _get(
                f"https://m.weibo.cn/api/container/getIndex"
                f"?type=uid&value={uid}",
                {"User-Agent": _UA_WB, "MWeibo-Pwa": "1", "Cookie": wb_ck})
            ui = ((d or {}).get("data") or {}).get("userInfo") or {}
            if ui:
                out["weibo"].append({
                    "uid": uid, "name": ui.get("screen_name") or name,
                    "headline": ui.get("description") or "",
                    "description": ui.get("verified_reason") or "",
                    "followers": ui.get("followers_count") or 0,
                    "answers": 0, "articles": 0})
            time.sleep(random.uniform(2.0, 4.0))
        print(f"微博: 抓到 {len(out['weibo'])}/{len(rows)}")

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"已写 {OUT}")


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=30)
    main(ap.parse_args().limit)
