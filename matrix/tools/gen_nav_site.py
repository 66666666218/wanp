# -*- coding: utf-8 -*-
"""资料站导航页生成器(2026-11-06 知乎去链化配套)。

    背景:知乎带外链内容折叠率 >70%,正文不放网盘链,统一引导
    "主页简介的资料站"。本工具把库里 done/reused 的网盘链渲染成
    一个干净的静态导航页,部署到 VPS nginx(www.tian1she.xyz/nav/)。

    短链中转层(2026-11-06 同行配方):帖内只发自有域名短链
    https://www.tian1she.xyz/s/<code>,302 跳网盘链。码表用 nginx
    map include(/etc/nginx/shortlink.map,webroot 外),每轮生成后
    md5 变了才 scp+reload —— 网盘链死了改映射即可,已发的帖不用动。
    不用 t.cn(要养微博号)/第三方短链(共享域名信誉差,易整域拉黑)。

    用法:
        python tools/gen_nav_site.py            # 生成 index.html + 码表
        python tools/gen_nav_site.py --deploy   # 生成 + scp 部署到 VPS

    转化路径:知乎正文(无链) → 主页简介/短链 → 本导航页/302 → 网盘链。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "matrix.db"
OUT_DIR = ROOT / "data" / "nav_site"
OUT_FILE = OUT_DIR / "index.html"
OUT_JSON = OUT_DIR / "shortlinks.json"
OUT_MAP = OUT_DIR / "shortlink.map"

#: 部署目标(VPS 密钥见 ~/.ssh/lic_vps_key)
VPS_HOST = "root@103.117.136.167"
VPS_DIR = "/www/wwwroot/nav/"
SSH_KEY = Path.home() / ".ssh" / "lic_vps_key"
#: 短链码表落在 webroot 外,防止被 /nav/ alias 直接下载
REMOTE_MAP = "/www/server/nginx/conf/shortlink.map"

_KIND_LABEL = {"quark": "夸克", "baidu": "百度", "xunlei": "迅雷", "uc": "UC"}

#: 短链码字母表:去掉易混字符(l/o/0/1),人眼誊抄不出错
_CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def _short_code(url: str, taken: dict[str, str]) -> str:
    """由网盘链确定性派生 6 位短码(跨次运行稳定,已发短链永不失效)。"""
    digest = hashlib.md5(("t1s:" + url).encode()).hexdigest()
    for off in range(0, 24, 2):
        code = "".join(
            _CODE_ALPHABET[int(digest[off + j], 16) % len(_CODE_ALPHABET)]
            for j in range(6))
        if code not in taken:
            return code
    raise RuntimeError("短链码空间异常耗尽,检查码表")


def _fetch_rows() -> list[dict]:
    """取可用链(去重:一个 url 一条,标题取最新素材的)。

    ★ 探明已死的链必须排除(2026-11-23)。这个页面就是知乎帖的落地页:
      贴里写"资料在主页",点进来看到的是死链,等于自己把流量掐了。
      实测抽样死率 83%~100%(`41031 分享者被封`)—— 但 `status` 仍是
      `done/reused`,不按 `alive` 过滤就会全量挂出来。

    口径:`alive = 0` 才排除;`alive IS NULL`(没探过)照常保留 ——
    不能因为"还没查"就把页面清空。

    ★ 2026-11-24 **借链也要上页面**。自有链 430 条读者视角 0 条可开
      (`alive=0` 全量),上面那段 SQL 于是返回空集 —— 落地页白板,
      帖子里的"去主页资料站"全成了空头承诺。而同时我们**已经在借**
      原链发帖(`pan_links.borrow_material_id`),那些链读者能打开。
      ⇒ 第二个 UNION:借出去的、`src_alive=1` 的原链,用 `origin_url` 顶。
      仍然只认读者视角可开,不认"我们自己 cookie 能读"。
    """
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        """
        select * from (
          select pl.our_url as url, pl.kind as kind,
                 pl.checked_at as checked_at, pl.created_at as created_at,
                 '' as pwd, m.title as title, m.domain as domain
          from pan_links pl
          join materials m on m.pan_link_id = pl.id
          where pl.status in ('done','reused')
            and pl.our_url like 'http%'
            and (pl.alive is null or pl.alive = 1)
          union all
          select pl.origin_url as url, pl.kind as kind,
                 pl.src_checked_at as checked_at, pl.created_at as created_at,
                 pl.src_pwd as pwd, m.title as title, m.domain as domain
          from pan_links pl
          join materials m on m.pan_link_id = pl.id
          where pl.borrow_material_id is not null
            and pl.src_alive = 1
            and pl.origin_url like 'http%'
        )
        order by coalesce(checked_at, created_at) desc
        """).fetchall()
    db.close()
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        url = r["url"]
        # ★ 借来的百度链几乎都要提取码。页面上直接嵌 `?pwd=`,读者点开自动填;
        #   不嵌就是一个要手输密码的框 —— 等于半个死链。
        code = (r["pwd"] or "").strip()
        if code and "pwd=" not in url:
            url = f"{url}{'&' if '?' in url else '?'}pwd={code}"
        if url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "kind": r["kind"], "title": r["title"],
                    "domain": r["domain"] or "其他"})
    return out


_HTML_HEAD = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>资料站 · 整理合集</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
         background: #f6f7f5; color: #2c2c2a; padding: 20px 14px 60px; }
  .wrap { max-width: 680px; margin: 0 auto; }
  h1 { font-size: 20px; font-weight: 600; margin: 8px 0 4px; }
  .sub { color: #888780; font-size: 13px; margin-bottom: 18px; }
  h2 { font-size: 15px; font-weight: 600; margin: 22px 0 10px;
       padding-left: 9px; border-left: 3px solid #0f6e56; }
  .card { background: #fff; border: 1px solid #e5e4de; border-radius: 10px;
          padding: 12px 14px; margin-bottom: 9px;
          display: flex; justify-content: space-between; align-items: center;
          gap: 10px; }
  .card .t { font-size: 14px; line-height: 1.5; }
  .card .k { color: #888780; font-size: 12px; margin-top: 2px; }
  .btn { flex-shrink: 0; background: #0f6e56; color: #fff; font-size: 13px;
         text-decoration: none; padding: 7px 14px; border-radius: 8px; }
  .btn:active { background: #085041; }
  .foot { margin-top: 30px; color: #b4b2a9; font-size: 12px; text-align: center; }
</style>
</head>
<body>
<div class="wrap">
<h1>资料站</h1>
<p class="sub">全部资料已分类整理,点击即可转存 · 更新于 __UPDATED__</p>
"""


def _render(rows: list[dict]) -> str:
    if not rows:
        body = "<p class='sub'>资料整理中,稍后再来看看。</p>"
    else:
        by_dom: dict[str, list[dict]] = {}
        for r in rows:
            by_dom.setdefault(r["domain"], []).append(r)
        parts = []
        for dom, items in sorted(by_dom.items(),
                                 key=lambda kv: -len(kv[1])):
            parts.append(f"<h2>{dom} · {len(items)} 个</h2>")
            for it in items:
                kind = _KIND_LABEL.get(it["kind"], it["kind"] or "网盘")
                title = (it["title"] or "资料")[:64]
                parts.append(
                    f"<div class='card'><div><div class='t'>{title}</div>"
                    f"<div class='k'>{kind}网盘</div></div>"
                    f"<a class='btn' href='{it['url']}' rel='nofollow'>转存</a>"
                    f"</div>")
        body = "".join(parts)
    foot = (f"<p class='foot'>共 {len(rows)} 个资源 · "
            f"持续更新中</p></div></body></html>")
    return (_HTML_HEAD.replace(
        "__UPDATED__", datetime.now().strftime("%m-%d %H:%M"))
        + body + foot)


def generate() -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rows = _fetch_rows()
    taken: dict[str, str] = {}
    for r in rows:
        r["code"] = _short_code(r["url"], taken)
        taken[r["code"]] = r["url"]
    html = _render(rows)
    OUT_FILE.write_text(html, encoding="utf-8")
    #: nginx map 码表 + 供发帖模板查询的本地对照
    OUT_MAP.write_text(
        "".join(f"/s/{r['code']} {r['url']};\n" for r in rows),
        encoding="utf-8")
    OUT_JSON.write_text(json.dumps(
        [{"code": r["code"], "url": r["url"], "kind": r["kind"],
          "title": r["title"], "domain": r["domain"]} for r in rows],
        ensure_ascii=False, indent=2), encoding="utf-8")
    digest = hashlib.md5(html.encode()).hexdigest()[:10]
    print(f"生成 {OUT_FILE}({len(rows)} 条资源, md5 {digest}),"
          f" 短链码表 {len(rows)} 条")
    return OUT_FILE


def _ssh(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", "-i", str(SSH_KEY), "-o",
         "StrictHostKeyChecking=accept-new", VPS_HOST, *args],
        capture_output=True, text=True, timeout=timeout)


def deploy() -> None:
    r = subprocess.run(
        ["scp", "-i", str(SSH_KEY), "-o", "StrictHostKeyChecking=accept-new",
         str(OUT_FILE), f"{VPS_HOST}:{VPS_DIR}index.html"],
        capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        #: 抛 RuntimeError 而不是 sys.exit —— 调度器里调用时 SystemExit
        #: 不会被 `except Exception` 接住,会把整个作业炸掉
        raise RuntimeError((r.stderr or r.stdout)[:300])

    #: 短链码表:远端 md5 一致就跳过(免无谓 nginx reload)
    local_md5 = hashlib.md5(OUT_MAP.read_bytes()).hexdigest()
    chk = _ssh([f"md5sum {REMOTE_MAP} 2>/dev/null | cut -d' ' -f1"])
    remote_md5 = (chk.stdout or "").strip()
    if remote_md5 == local_md5:
        print("短链码表未变化,跳过部署")
    else:
        up = subprocess.run(
            ["scp", "-i", str(SSH_KEY), "-o",
             "StrictHostKeyChecking=accept-new",
             str(OUT_MAP), f"{VPS_HOST}:{REMOTE_MAP}"],
            capture_output=True, text=True, timeout=90)
        if up.returncode != 0:
            raise RuntimeError("码表上传失败:" + (up.stderr or "")[:300])
        rel = _ssh(["nginx -t 2>&1 && nginx -s reload 2>&1"])
        if rel.returncode != 0:
            raise RuntimeError("nginx reload 失败:" + (rel.stderr or rel.stdout)[:300])
        print(f"短链码表已更新并 reload({len(OUT_MAP.read_text().splitlines())} 条)")

    print("部署完成 → https://www.tian1she.xyz/nav/")


if __name__ == "__main__":
    generate()
    if "--deploy" in sys.argv:
        deploy()
