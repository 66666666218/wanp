"""前后端接口对齐的回归守卫。

背景（真实踩过的坑）：这个项目反复出现"后端接口写完、也测过了，前端一个
按钮都没接"的情况。表现是**功能做了但用户看不见** —— 比报错更难发现，
因为没有任何报错。2026-11-19 一次就查出 9 个口子：

    计划确认 confirm / 手动发布 publish / 排期 schedule / 素材池 materials /
    决策记录 decisions / 资源库 pan·library / 只看不转存 pan·peek /
    风控参数 settings·risk / 自主度 settings·agent / 解封 reinstated

所以把检查固化成测试：任何人加了后端路由却忘了前端入口，这里立刻红。

判定口径见 `tools/check_api_parity.py`；白名单里的接口是**刻意不接**
（工具侧/内部用），每条都有理由，不是漏的。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.check_api_parity import (  # noqa: E402
    WHITELIST, backend_routes, frontend_calls, frontend_paths,
)


def test_no_backend_route_missing_from_console() -> None:
    """后端每个路由都要在前端有入口，除非显式进了白名单。"""
    be = backend_routes()
    fe = frontend_paths()
    missing = [f"{m} {p} ({src})" for (m, p), src in sorted(be.items())
               if p not in fe and (m, p) not in WHITELIST]
    assert not missing, (
        "这些接口后端有、前端没入口（功能做了用户看不见）：\n  "
        + "\n  ".join(missing)
        + "\n\n要么在 web/console.html 里加入口，要么在 "
          "tools/check_api_parity.py 的 WHITELIST 里写清为什么刻意不接。"
    )


def test_no_frontend_path_without_backend() -> None:
    """前端不许出现打不中的路径 —— 那种按钮点下去必然 404。"""
    be_paths = {p for (_m, p) in backend_routes()}
    ghost = sorted(p for p in frontend_paths() if p not in be_paths)
    assert not ghost, "前端引用了后端不存在的路径（点了必然 404）：\n  " + "\n  ".join(ghost)


def test_http_methods_match() -> None:
    """路径对、方法不对 = 405 —— 比"没入口"更阴，因为看着像接过了。

    典型形态：后端 `@router.post("/plan")`，前端 `api("/api/pipeline/plan")`
    没写 method —— fetch 默认 GET，点下去就是 405 Method Not Allowed。
    """
    be = backend_routes()
    fe = frontend_calls()
    be_paths = {p for (_m, p) in be}
    bad = []
    for (method, path) in sorted(be):
        if (method, path) in fe or (method, path) in WHITELIST:
            continue
        if path in be_paths and path in {p for (_m, p) in fe}:
            got = sorted(m for (m, p) in fe if p == path)
            bad.append(f"后端 {method} {path} ← 前端用了 {'/'.join(got)}")
    assert not bad, "方法不匹配（会 405）：\n  " + "\n  ".join(bad)


def test_no_frontend_call_to_unknown_method() -> None:
    """前端调用的 (方法, 路径) 组合必须是后端真支持的。

    只查路径不查方法的话，"前端 POST 一个只支持 GET 的地址"这种
    错误会被漏掉（同样 405）。
    """
    be = set(backend_routes())
    ghost = [f"{m} {p}" for (m, p) in sorted(frontend_calls())
             if (m, p) not in be]
    assert not ghost, ("前端调用了后端不支持的方法（会 405）：\n  "
                       + "\n  ".join(ghost))


def test_critical_entries_present() -> None:
    """几个"断了就等于系统停摆"的入口，单独钉死。

    不是重复上面那条：上面查"有没有这个路径"，这里查"按钮在不在" ——
    路径可能只出现在某个注释或 dead code 里，用户仍然点不到。
    """
    html = (ROOT / "web" / "console.html").read_text(encoding="utf-8")
    must = {
        "计划确认按钮": "data-plan-act=\"confirm\"",
        "任务手动发布按钮": "data-task-act=\"publish\"",
        "排期按钮": "data-act=\"schedule\"",
        "重建索引按钮": "data-act=\"panindex\"",
        "素材池面板": "id=\"materials\"",
        "决策记录面板": "id=\"decisions\"",
        "资源库面板": "id=\"panlib\"",
        "风控参数面板": "id=\"risk\"",
        "自主度面板": "id=\"agentset\"",
        "解封入口": "data-acc-act=\"reinstated\"",
    }
    missing = [name for name, frag in must.items() if frag not in html]
    assert not missing, "前端缺少关键入口：" + "、".join(missing)


def test_whitelist_entries_still_exist() -> None:
    """白名单不许腐烂：后端删了接口，白名单条目要一起删。

    不查的话白名单会越积越多，最后变成"什么都不查"的摆设。
    """
    be = backend_routes()
    stale = [f"{m} {p}" for (m, p) in WHITELIST if (m, p) not in be]
    assert not stale, ("白名单里有已经不存在的接口（该删了）：" + "、".join(stale))


def test_whitelist_has_reason() -> None:
    """每条白名单必须写理由 —— 没有理由的"刻意不接"就是漏的。"""
    bad = [f"{m} {p}" for (m, p), why in WHITELIST.items()
           if not (why or "").strip()]
    assert not bad, "白名单缺理由：" + "、".join(bad)
