"""只读探查: 用我们自己的 mp 后台登录态，能不能拉到「别人号」的文章阅读数。

为什么要这一步：
    想验证"分数能不能预测流量"，就必须能**反复观测同一篇文章的阅读数**。
    redian 的 `wechat_traffic_samples` 一条都没写（全项目没有写入点），
    `read_num` 只有单次快照 → 没有时间序列，做不了趋势。

    匿名抓 mp 文章页拿不到：`appmsgBarData.read_num = ""`（实测 2026-10-22）。
    唯一可行的是 mp 后台的 `appmsgpublish` —— 用后台 cookie+token，
    按 fakeid 拉任意号的已发表列表，列表里带 read_num。
    这套凭据我们手里就有（号A / 号B 的登录态）。

用法：
    python tools/probe_wemp.py --account 1 --kw 壁纸
    python tools/probe_wemp.py --account 1 --fakeid MzA5Mzg1NTM2OA==
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from publishers import mp_store  # noqa: E402

BASE = "https://mp.weixin.qq.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")


def _session(acct) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": f"{BASE}/cgi-bin/appmsg",
                      "X-Requested-With": "XMLHttpRequest"})
    for k, v in (acct.cookies or {}).items():
        s.cookies.set(k, v)
    return s


def _search(s: requests.Session, token: str, kw: str) -> list[dict]:
    r = s.get(f"{BASE}/cgi-bin/searchbiz",
              params={"action": "search_biz", "begin": "0", "count": "5",
                      "query": kw, "token": token, "lang": "zh_CN",
                      "f": "json", "ajax": "1"}, timeout=20)
    try:
        msg = r.json()
    except ValueError:
        return [{"_error": "响应非 JSON（会话可能失效）", "_raw": r.text[:200]}]
    out = []
    for it in (msg.get("list") or [])[:5]:
        out.append({"fakeid": it.get("fakeid"), "nickname": it.get("nickname"),
                    "alias": it.get("alias")})
    if not out:
        out.append({"_error": f"没搜到 (base_resp={msg.get('base_resp')})"})
    return out


def _articles(s: requests.Session, token: str, fakeid: str, count: int = 5) -> dict:
    r = s.get(f"{BASE}/cgi-bin/appmsgpublish",
              params={"sub": "list", "sub_action": "list_ex", "begin": "0",
                      "count": str(count), "fakeid": fakeid, "token": token,
                      "lang": "zh_CN", "f": "json", "ajax": "1"}, timeout=20)
    try:
        msg = r.json()
    except ValueError:
        return {"_error": "响应非 JSON", "_raw": r.text[:300]}
    base = msg.get("base_resp") or {}
    if base.get("ret") not in (0, None):
        return {"_error": f"ret={base.get('ret')} {base.get('err_msg', '')}"}
    raw = msg.get("publish_page")
    if not raw:
        return {"_error": "无 publish_page（没文章或接口形态变了）"}
    page = json.loads(raw)
    arts = []
    for blk in page.get("publish_list") or []:
        info = blk.get("publish_info")
        if not info:
            continue
        for a in (json.loads(info).get("appmsgex") or []):
            arts.append({"title": (a.get("title") or "")[:40],
                         "read_num": a.get("read_num"),
                         "like_num": a.get("like_num"),
                         "create_time": a.get("create_time"),
                         "aid": a.get("aid")})
    return {"total": page.get("total_count"), "items": arts}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=1)
    ap.add_argument("--kw", default="")
    ap.add_argument("--fakeid", default="")
    a = ap.parse_args()

    acct = mp_store.get(a.account)
    if not acct:
        print(f"没有 id={a.account} 的登录号，先 mpls 看看")
        return 2
    print(f"用号 id={acct.id} {acct.name} token={acct.token[:8]}… "
          f"cookie {len(acct.cookies or {})} 项")
    s = _session(acct)

    fakeids: list[str] = []
    if a.fakeid:
        fakeids = [a.fakeid]
    if a.kw:
        print(f"\n== searchbiz 「{a.kw}」 ==")
        for it in _search(s, acct.token, a.kw):
            print("  ", it)
            if it.get("fakeid"):
                fakeids.append(it["fakeid"])

    for fid in fakeids[:2]:
        print(f"\n== appmsgpublish fakeid={fid} ==")
        res = _articles(s, acct.token, fid)
        if "_error" in res:
            print("   ✗", res["_error"], res.get("_raw", ""))
            continue
        print(f"   共 {res['total']} 篇，最近 {len(res['items'])} 条：")
        for it in res["items"]:
            print(f"     read={it['read_num']} like={it['like_num']} "
                  f"| {it['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
