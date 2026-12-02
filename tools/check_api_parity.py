"""前后端接口对齐检查 —— 后端有、前端没入口的接口会在这里现形。

为什么需要它：这个项目反复出现同一类 bug —— **后端接口写完了、也测过了，
前端一个按钮都没接**。表现是"功能做了但用户看不见"，比报错更难发现
（报错至少有人知道去哪修）。2026-11-19 一次就查出 9 个这种口子
（计划确认/手动发布/素材池/决策/资源库/风控设置/解封…）。

用法：
    python -X utf8 tools/check_api_parity.py          # 打印矩阵
    python -X utf8 tools/check_api_parity.py --strict # 有缺口就退出码 1

判定口径：
  · 后端路由来自 `@router.<method>("<path>")` + 文件里的 `APIRouter(prefix=...)`
  · 前端路径来自 `web/console.html` 里所有 `/api/...` 字面量与模板串
    （`${id}` 这类插值归一成 `{p}`）
  · **路径参数名不参与比对**（`/accounts/${id}` 与 `/accounts/{account_id}`
    是同一个入口），只比段数与静态段
  · 白名单里的接口 = 刻意不接前端（工具侧/内部用），不算缺口
"""

from __future__ import annotations

import argparse
import io
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API_DIR = ROOT / "app" / "api"
CONSOLE = ROOT / "web" / "console.html"

#: 刻意不在看板上做按钮的接口 —— 每条都要写清理由，否则下一个人会以为是漏的
WHITELIST = {
    ("GET", "/api/health"): "存活探针，给监控/看门狗用；看板用 /api/dashboard 判连接",
    ("POST", "/api/accounts/{p}/seal"): "登录现场封印，由 tools/login_capture.py 调；"
                                        "要浏览器真实 UA，人手工填没意义",
    ("GET", "/api/proxies/{p}/bound"): "反查某号绑了哪条出口；看板从 /api/proxies "
                                       "的列表里反推，不需要单独入口",
    ("GET", "/api/suggestions/adopt"): "采纳 LLM 建议的**预览**接口；正式采纳要走"
                                       "双门槛，页面暂不开放（宁可不给按钮）",
}

METHOD_RE = re.compile(r'@router\.(get|post|put|patch|delete)\(\s*"([^"]*)"')
PREFIX_RE = re.compile(r'APIRouter\(prefix="([^"]*)"')


def norm(path: str) -> str:
    """把任意路径参数归一成 `{p}`，只保留段数与静态段。"""
    out = []
    for seg in path.split("?")[0].strip("/").split("/"):
        if not seg:
            continue
        out.append("{p}" if (seg.startswith("{") or seg.startswith("${")) else seg)
    return "/" + "/".join(out)


def backend_routes() -> dict[tuple[str, str], str]:
    routes: dict[tuple[str, str], str] = {}
    for f in sorted(API_DIR.glob("*.py")):
        src = io.open(f, encoding="utf-8").read()
        m = PREFIX_RE.search(src)
        prefix = m.group(1) if m else ""
        for method, path in METHOD_RE.findall(src):
            full = prefix + path
            # 空 path 的路由 = 前缀本身（如 GET /api/accounts）
            routes[(method.upper(), norm(full))] = f.name
    return routes


def frontend_calls() -> dict[tuple[str, str], int]:
    """前端每个调用的 (方法, 归一化路径) → 出现次数。

    ★ 只比路径不比**方法**是不够的：`/api/pipeline/plan` 后端只认 POST,
    前端若用 GET 调就是 405 —— 路径对得上、功能照样是死的。所以这里抓
    `api(...)` 直呼的路径，并往后找 `method: "X"`（找不到按 GET 算）。

    两种拼参数写法都要认,否则会误报"没接":
      ① 模板串 `/api/accounts/${id}`      → raw 带 ${ ,norm 归一
      ② 字面量 + 变量 `/api/tracks/define/` + name → raw 以 / 结尾,补一段
    """
    src = io.open(CONSOLE, encoding="utf-8").read()
    calls: dict[tuple[str, str], int] = {}
    #: 已被 ①② 认领的**位置**（不能按 raw 字符串去重：同一条路径完全可能
    #  既有 GET 调用（panels 刷新）又有 POST 调用（按钮），按字符串去重
    #  会把 GET 吞掉，于是那条接口被误报成"方法不符"）
    claimed: list[tuple[int, int]] = []

    def add(method: str, raw: str) -> None:
        p = norm(raw)
        if raw.endswith("/") and not p.endswith("{p}"):
            p = p + "/{p}"
        calls[(method, p)] = calls.get((method, p), 0) + 1

    # ① ACTS 表形态：["POST", "/api/pipeline/harvest?…", body]
    #   ★ 必须先扫这个 —— 否则兜底的"字面量按 GET 算"会把表里那串
    #   路径也记一条 GET，于是每个 POST 接口都被误报成"方法不符"
    for m in re.finditer(
            r'\[\s*["\'](GET|POST|PUT|PATCH|DELETE)["\']\s*,\s*'
            r'["\'](/api/[^"\']*)["\']', src):
        add(m.group(1).upper(), m.group(2))
        claimed.append(m.span(2))

    # ② api("...") 直呼：路径 + 就近的 method
    for m in re.finditer(r'api\(\s*[`\'"](/api/[^`\'"]*)[`\'"]', src):
        raw = m.group(1)
        window = src[m.end():m.end() + 200]
        mm = re.search(r'method:\s*["\'](\w+)["\']', window)
        add((mm.group(1).upper() if mm else "GET"), raw)
        claimed.append(m.span(1))

    # ③ 其余出现点（panels 数组等）按 GET 算，只跳过已被认领的位置
    for m in re.finditer(r'["\'`](/api/[^"\'`\s]*)["\'`]', src):
        s, e = m.span(1)
        if any(a <= s < b for a, b in claimed):
            continue
        # ★ 变量赋值形态（`path = "/api/pipeline/harvest"`）不是调用：
        #   真正的方法来自 ACTS 表，赋给 path 只是换地址。按 GET 记会
        #   把每个"按条件改 path"的按钮误报成方法不符。
        #   注意引号在 span 之外，所以尾巴上要带上开引号再判。
        lead = src[max(0, s - 16):s]
        if re.search(r'=\s*["\'`]\s*$', lead) and not re.search(
                r'[=!<>]=\s*["\'`]\s*$', lead):
            continue
        add("GET", m.group(1))

    return calls


def frontend_paths() -> set[str]:
    """兼容旧接口：只要路径集合（方法无关）。"""
    return {p for (_m, p) in frontend_calls()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true", help="有缺口时退出码 1")
    args = ap.parse_args()

    be = backend_routes()
    fe_calls = frontend_calls()
    fe_paths = {p for (_m, p) in fe_calls}

    # 前端有、后端没有 = 打不中的按钮（更严重：点了必然 404）
    ghost = sorted(p for p in fe_paths if p not in {p for (_m, p) in be})

    covered, missing, mismatch, skipped = [], [], [], []
    for (method, path), src in sorted(be.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if (method, path) in fe_calls:
            covered.append((method, path, src))
        elif (method, path) in WHITELIST:
            skipped.append((method, path, WHITELIST[(method, path)]))
        elif path in fe_paths:
            # 路径对、方法不对 → 点了 405。比"没入口"更阴，因为看着像接过了
            got = [m for (m, p) in fe_calls if p == path]
            mismatch.append((method, path, src, "/".join(sorted(got))))
        else:
            missing.append((method, path, src))

    print(f"后端接口 {len(be)} 个｜前端已接 {len(covered)} 个｜"
          f"未接 {len(missing)} 个｜方法不符 {len(mismatch)} 个｜"
          f"刻意不接 {len(skipped)} 个")
    print()

    if missing:
        print("== 后端有、前端没入口 ==")
        for method, path, src in missing:
            print(f"  {method:6} {path:44} ({src})")
        print()

    if mismatch:
        print("== 方法不符（路径接过了，但调用方法不对 → 405）==")
        for method, path, src, got in mismatch:
            print(f"  后端 {method:6} {path:40} 前端用了 {got}  ({src})")
        print()

    if ghost:
        print("== 前端有、后端没有（点了必然 404）==")
        for p in ghost:
            print(f"         {p}")
        print()

    if skipped:
        print("== 刻意不接（白名单）==")
        for method, path, why in skipped:
            print(f"  {method:6} {path:44} {why}")
        print()

    if not missing and not ghost and not mismatch:
        print("OK: 前后端完全对齐（路径 + 方法）。")
        return 0
    if args.strict:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
