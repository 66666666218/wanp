"""从采集帖正文回填百度分享的提取码。

用法:
  python -X utf8 tools/pan_pwd_backfill.py            # 预览(dry-run)
  python -X utf8 tools/pan_pwd_backfill.py --apply    # 写库

★ 为什么(2026-11-24 实测): `pan_links` 里百度链 2,679 条**只有 235 条带提取码**,
  而这 235 条**全部**转存成功、2,444 条无码的**全部**没转成 —— 一一对应,没有例外。
  也就是说"没链可用"的主因不是空间、不是风控,是**采集时把链接和提取码拆散了**:
  链接进了 `pan_links`,提取码留在 `source_posts.snippet` 里没人捡。
  实测 400 条含百度链的帖子里 385 条能正则命中提取码(96%)。

★ 匹配纪律: 一条帖子可能贴多条链("链接2(备用)"),**必须按链的位置就近取码**,
  不能整段搜第一个码 —— 那会把备用链的码盖到主链上,转存必然失败。
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "matrix.db"

#: 一个分享 url 在正文里的形态(百度)
URL_RE = re.compile(r"https?://pan\.baidu\.com/s/[A-Za-z0-9_\-]{4,}")
#: 提取码四种写法:`?pwd=ab12` / `提取码: ab12` / `密码 ab12` / `访问码：ab12`
PWD_PATTERNS = (
    re.compile(r"[?&]pwd=([A-Za-z0-9]{4})"),
    re.compile(r"(?:提取码|密码|访问码|访问密码)\s*[:：=]?\s*([A-Za-z0-9]{4})"),
    re.compile(r"(?:提取码|密码)\s*(?:是)?\s*([A-Za-z0-9]{4})"),
)
#: 取码窗口:链接之后这么多字符内。太长会跨到下一条链的码。
WINDOW = 160


def pwd_near(text: str, start: int, end: int) -> str:
    """在 `end` 之后 WINDOW 字符内找提取码;先看链自身的 `?pwd=`。"""
    for pat in PWD_PATTERNS:
        m = pat.search(text, start, end)
        if m:
            return m.group(1)
    seg = text[end:end + WINDOW]
    for pat in PWD_PATTERNS:
        m = pat.search(seg)
        if m:
            return m.group(1)
    return ""


def main() -> int:
    apply_it = "--apply" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    rows = conn.execute("""
        select pl.id, pl.origin_url, sp.title, sp.snippet
          from pan_links pl
          join source_posts sp on sp.id = pl.source_post_id
         where pl.kind = 'baidu'
           and (pl.pwd is null or pl.pwd = '')
           and (pl.our_url is null or pl.our_url = '')
    """).fetchall()
    print(f"无码且未转存的百度链: {len(rows)} 条")
    if not rows:
        return 0

    filled: list[tuple[int, str, str]] = []
    nohit = 0
    for r in rows:
        text = (r["title"] or "") + " " + (r["snippet"] or "")
        target = r["origin_url"] or ""
        hit_pwd = ""
        for m in URL_RE.finditer(text):
            # 同一 surl 才算同一条链(百度短链尾部大小写敏感,原样比)
            if m.group(0).rstrip("/").endswith(target.rstrip("/").split("/")[-1]):
                hit_pwd = pwd_near(text, m.start(), m.end())
                if hit_pwd:
                    break
        if hit_pwd:
            filled.append((int(r["id"]), hit_pwd, target))
        else:
            nohit += 1

    print(f"  可补提取码: {len(filled)} | 仍无码: {nohit}")
    print("\n--- 样本 12 条 ---")
    for pid, pwd, url in filled[:12]:
        print(f"  #{pid:5d} pwd={pwd}  {url[:56]}")

    if not apply_it:
        print("\n(预览模式,未写库。加 --apply 落库)")
        return 0

    n = 0
    for pid, pwd, _ in filled:
        conn.execute("update pan_links set pwd=? where id=? and (pwd is null or pwd='')",
                     (pwd, pid))
        n += conn.total_changes and 1
    conn.commit()
    print(f"\n已回填 {len(filled)} 条")
    left = conn.execute("""
        select count(*) n from pan_links
         where kind='baidu' and (pwd is null or pwd='') and (our_url is null or our_url='')
    """).fetchone()["n"]
    print(f"剩余无码未转存: {left}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
