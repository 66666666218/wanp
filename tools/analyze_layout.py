"""对比分析：同行高阅读文章的排版结构 vs 本项目成稿。

只读：redian 库用 mode=ro，抓取走 sources.mp_fetcher（带缓存）。
用法：
    python tools/analyze_layout.py --n 20
    python tools/analyze_layout.py --n 20 --ours 30
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bs4 import BeautifulSoup  # noqa: E402

from config.settings import settings
from core.timeutil import local_cutoff
from sources.mp_fetcher import fetch_article


def _top_articles(n: int, days: int = 90) -> list[tuple]:
    c = sqlite3.connect(f"file:{settings.redian_db}?mode=ro", uri=True)
    # ★ 只取"带网盘链接"的资源稿 —— 这才是本项目的同行，不是泛新闻大号。
    # ★ 时间边界必须用 Python 侧算好的本地时间：redian 的 created_at 是本地时间，
    #   而 SQLite 的 datetime('now') 是 UTC，两者差 8 小时，窗口会多出 8 小时。
    rows = c.execute(
        "SELECT id, title, url, author, read_num, publish_at FROM wechat_articles "
        "WHERE read_num>200 AND url LIKE 'https://mp.weixin.qq.com/%' "
        "AND COALESCE(pan_urls,'')<>'' AND created_at >= ? "
        "ORDER BY read_num DESC LIMIT ?",
        (local_cutoff(days), int(n) * 6)).fetchall()
    c.close()
    out, per, seen = [], {}, set()
    for r in rows:
        a = r[3] or ""
        t = re.sub(r"[\s　【】\[\]（）()《》<>「」『』|｜·、,，。.！!？?~～\-—_*#&%+：:；;\"'“”‘’/\\]+",
                   "", r[1] or "").lower()
        if t in seen or per.get(a, 0) >= 2:
            continue
        seen.add(t)
        per[a] = per.get(a, 0) + 1
        out.append(r)
        if len(out) >= n:
            break
    return out


def _metrics(html: str, title: str = "", cover: str = "") -> dict:
    soup = BeautifulSoup(html or "", "lxml")
    text = soup.get_text("\n", strip=True)
    chars = len(re.sub(r"\s+", "", text))
    imgs = soup.find_all("img")
    ps = soup.find_all("p")
    h2 = soup.find_all("h2")
    h3 = soup.find_all("h3")
    lis = soup.find_all("li")
    quotes = soup.find_all("blockquote")
    # 说明文字：小字号/灰色
    caps = 0
    for p in ps:
        st = (p.get("style") or "").replace(" ", "").lower()
        if "font-size:13px" in st or "font-size:12px" in st or "#999" in st or "#8a" in st:
            caps += 1
    font_sizes = {}
    for tag in soup.find_all(style=True):
        for m in re.finditer(r"font-size\s*:\s*(\d+)px", tag["style"]):
            font_sizes[m.group(1)] = font_sizes.get(m.group(1), 0) + 1
    line_heights = {}
    for tag in soup.find_all(style=True):
        for m in re.finditer(r"line-height\s*:\s*([\d.]+)", tag["style"]):
            line_heights[m.group(1)] = line_heights.get(m.group(1), 0) + 1
    pan_a = sum(1 for a in soup.find_all("a")
                if re.search(r"(pan\.(quark|baidu)|aliyundrive|lanzou|123pan|uc\.cn)",
                             a.get("href") or ""))
    qr = sum(1 for i in imgs
             if re.search(r"(qr|qrcode|二维码)", (i.get("alt") or "") + (i.get("src") or ""),
                          re.I))
    return {
        "chars": chars,
        "imgs": len(imgs),
        "imgs_per_1000": round(len(imgs) * 1000 / chars, 2) if chars else 0,
        "paras": len(ps),
        "h2": len(h2), "h3": len(h3), "li": len(lis), "quote": len(quotes),
        "caps": caps, "pan_a": pan_a, "qr": qr,
        "font_sizes": font_sizes, "line_heights": line_heights,
        "has_cover": bool(cover),
        "title_len": len(title or ""),
        "para_len_med": statistics.median(
            [len(p.get_text(strip=True)) for p in ps if p.get_text(strip=True)] or [0]),
    }


def _agg(rows: list[dict], label: str) -> None:
    if not rows:
        print(f"{label}: 无样本")
        return
    print(f"\n== {label}（{len(rows)} 篇）==")
    for k in ("chars", "imgs", "imgs_per_1000", "paras", "para_len_med",
              "h2", "h3", "li", "quote", "caps", "pan_a", "qr", "title_len"):
        vals = sorted(r[k] for r in rows)
        med = statistics.median(vals)
        print(f"  {k:14} 中位 {med:>7}  范围 {vals[0]}~{vals[-1]}")
    cover = sum(1 for r in rows if r["has_cover"])
    print(f"  有封面         {cover}/{len(rows)}")
    fs = {}
    for r in rows:
        for k, v in r["font_sizes"].items():
            fs[k] = fs.get(k, 0) + v
    print("  正文字号 top:", sorted(fs.items(), key=lambda kv: -kv[1])[:4])
    lh = {}
    for r in rows:
        for k, v in r["line_heights"].items():
            lh[k] = lh.get(k, 0) + v
    print("  行高 top:", sorted(lh.items(), key=lambda kv: -kv[1])[:4])


def _ours(limit: int) -> list[dict]:
    files = sorted(Path("outputs").rglob("*.html"),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    out = []
    for p in files:
        try:
            out.append(_metrics(p.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=15)
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--ours", type=int, default=0)
    ap.add_argument("--show", type=int, default=3, help="打印前 N 篇明细")
    a = ap.parse_args()

    rows = []
    for i, (aid, title, url, author, read, pub) in enumerate(_top_articles(a.n, a.days), 1):
        try:
            art = fetch_article(url)
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}] 抓取失败 #{aid} {e}")
            continue
        m = _metrics(art.html, art.title or title, art.cover)
        if m["chars"] < 100:
            print(f"  [{i}] 跳过 #{aid}: 抓到 {m['chars']} 字（可能风控/被删）")
            continue
        m.update(aid=aid, title=art.title or title, author=author, read=read)
        rows.append(m)
        if i <= a.show:
            print(f"  [{i}] #{aid} 阅读{read} 图{m['imgs']} 字{m['chars']} "
                  f"H2 {m['h2']} 段落{m['paras']} 《{(art.title or title)[:30]}》")
    _agg(rows, "同行高阅读")
    if a.ours:
        _agg(_ours(a.ours), "本项目成稿")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
