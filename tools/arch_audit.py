# -*- coding: utf-8 -*-
"""项目架构体检(静态、可复跑)。

## 为什么要有

架构问题不能靠"我记得大概是这样"。这个脚本用 AST 把**真实结构**量出来,
每一条结论都带 `文件:行`,可以直接跳过去看:

1. **规模**:哪些模块是"上帝文件"(一个人长到几千行)。
2. **依赖**:`app.*` 之间的 import 图 → 有没有**循环依赖**、有没有**越层调用**
   (api↔services、services→api、vendor→app 都是边界破损)。
3. **假接线**:定义了但**没有任何别处引用**的函数/类(写完了没人用 = 半成品),
   以及 Settings 里定义了却**没人读**的配置项(假配置)。
4. **重复实现**:函数体完全同构的"多份拷贝"(改一处漏一处就是这么来的)。
5. **长函数**:>120 行的函数(通常混了几件事,是拆分信号)。

用法:
    python tools/arch_audit.py            # 打印体检报告
    python tools/arch_audit.py --md docs/arch_audit.md   # 同时落一份 markdown
"""
from __future__ import annotations

import argparse
import ast
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# ★ 以 `python tools/arch_audit.py` 运行时 sys.path[0] 是 `tools/` 而不是项目根,
#   于是 `from tools._extract_vendor import ...` 会 ModuleNotFoundError
#   (2026-10-26 实测)。补上项目根,让"当脚本跑"与"被 import"两条路一致。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
#: ★ `tests` 也要扫:不扫的话"只在冒烟里被调用"的函数(运维/测试入口)
#:   会被报成"零引用" —— 那是假红,和假绿同罪(第一版报 392 处假警就是这类)。
SCAN = ["app", "config", "vendor", "tools", "tests"]

#: 分层(越靠前越"外层")。越层调用 = 架构边界破了个洞
LAYER = {
    # ★ 装配层:main/platform/logs 负责把各层拼起来,天生可以 import 任何东西
    "app.main": "bootstrap",
    "app.platform": "bootstrap",
    "app.logs": "bootstrap",
    "app.api": "api",
    "app.services": "services",
    "app.adapters": "adapters",
    "app.infra": "infra",      # 2026-10-22 M2 抽出:横切基础设施(只管"怎么发请求")
    "app.db": "db",
    "app": "leaf",             # app/urls.py 这类叶子模块
    "app.utils": "utils",
    "config": "config",
    "vendor": "vendor",
}


#: 允许的依赖边(外层 → 内层)。**这里是分层的唯一真相**,冒烟直接读它当护栏,
#: 不许在别处再抄一份"什么算越层"。
ALLOWED_EDGES = frozenset(
    {
        # api 可以往下够任何业务层
        ("api", "services"), ("api", "adapters"), ("api", "infra"),
        ("api", "db"), ("api", "leaf"), ("api", "utils"),
        ("api", "config"), ("api", "vendor"),
        ("services", "adapters"), ("services", "infra"),
        ("services", "db"), ("services", "leaf"),
        ("services", "utils"), ("services", "config"),
        ("services", "vendor"),
        # ★ M2 之后 adapters 只见 infra(不见业务 services)——
        #   以前 26 处 adapters→services 全靠函数内 import 藏着。
        ("adapters", "infra"), ("adapters", "db"),
        ("adapters", "leaf"), ("adapters", "utils"),
        ("adapters", "config"), ("adapters", "vendor"),
        # infra 只向下:不许回望 services/adapters(否则这层白抽)
        ("infra", "db"), ("infra", "leaf"),
        ("infra", "utils"), ("infra", "config"), ("infra", "vendor"),
        ("infra", "infra"),
        ("db", "utils"), ("db", "config"), ("db", "vendor"), ("db", "leaf"),
        ("utils", "config"),
    }
)


def layer_of(mod: str) -> str:
    for prefix, name in LAYER.items():
        if mod == prefix or mod.startswith(prefix + "."):
            return name
    return "other"


def iter_py() -> list[Path]:
    out: list[Path] = []
    for top in SCAN:
        out.extend(sorted((ROOT / top).rglob("*.py")))
    return [p for p in out if "__pycache__" not in p.parts]


def mod_name(p: Path) -> str:
    rel = p.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


class FileInfo:
    def __init__(self, path: Path, module: str) -> None:
        self.path = path
        self.module = module
        self.tree: ast.AST | None = None
        self.lines = 0
        self.imports: set[str] = set()          # 被 import 的模块名
        self.imported_names: set[str] = set()   # from X import 的具体名字
        self.attrs: set[str] = set()            # a.b 形式的"模块.名字"
        self.defs: list[tuple[str, int, int]] = []  # (名字, 行号, 行数)
        self.body_hashes: dict[str, str] = {}


def load() -> tuple[dict[str, FileInfo], dict[str, str]]:
    files: dict[str, FileInfo] = {}
    alias: dict[str, str] = {}      # 文件内 import 别名 → 模块名
    for p in iter_py():
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        info = FileInfo(p, mod_name(p))
        info.lines = src.count("\n") + 1
        try:
            info.tree = ast.parse(src)
        except SyntaxError:
            info.tree = None
            files[info.module] = info
            continue
        local_alias: dict[str, str] = {}
        for node in ast.walk(info.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    info.imports.add(a.name)
                    if a.asname:
                        local_alias[a.asname] = a.name
            elif isinstance(node, ast.ImportFrom):
                base = ("." * (node.level or 0)) + (node.module or "")
                if base.startswith("."):
                    base = resolve_relative(info.module, base)
                for a in node.names:
                    info.imports.add(base)
                    info.imported_names.add(a.name)
                    if a.asname:
                        local_alias[a.asname] = f"{base}.{a.name}"
            elif isinstance(node, ast.Attribute):
                info.attrs.add(dotted(node))
            elif isinstance(node, ast.Name):
                # ★ 本地调用 `_wal_on()` / `make_material()` 是裸 Name,
                #   不收进来就会把"同模块内自己调"的函数误判成死代码。
                info.attrs.add(node.id)
        alias.update(local_alias)

        # 顶层/方法定义 + 函数体指纹
        # ★ 必须区分"是不是类成员":方法大多经 `self.x()` 或多态
        #   `adapter.publish()` 调用,按"名字是否被 import"判会全成假阳性
        #   (第一版报了 392 处假警,全是这类)。
        fn_nodes = [n for n in ast.walk(info.tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        method_ids: set[int] = set()
        for node in ast.walk(info.tree):
            if isinstance(node, ast.ClassDef):
                n = (node.end_lineno or node.lineno) - node.lineno + 1
                info.defs.append((node.name, node.lineno, n, "class"))
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        method_ids.add(id(sub))
                        sn = (sub.end_lineno or sub.lineno) - sub.lineno + 1
                        info.defs.append((sub.name, sub.lineno, sn, "method"))
                        info.body_hashes[f"{node.name}.{sub.name}"] = ast.dump(
                            ast.Module(body=sub.body, type_ignores=[]))
        for node in fn_nodes:
            if id(node) in method_ids:
                continue
            n = (node.end_lineno or node.lineno) - node.lineno + 1
            info.defs.append((node.name, node.lineno, n, "func"))
            info.body_hashes[node.name] = ast.dump(
                ast.Module(body=node.body, type_ignores=[]))
        files[info.module] = info
    return files, alias


def resolve_relative(mod: str, base: str) -> str:
    level = len(base) - len(base.lstrip("."))
    rest = base.lstrip(".")
    parts = mod.split(".")[:-1] if "." in mod else []
    if level:
        parts = parts[: len(parts) - (level - 1)]
    return ".".join([*parts, rest]) if rest else ".".join(parts)


def dotted(node: ast.AST) -> str:
    bits: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        bits.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        bits.append(cur.id)
    return ".".join(reversed(bits))


def internal_edges(files: dict[str, FileInfo]) -> dict[str, set[str]]:
    mods = set(files)
    edges: dict[str, set[str]] = defaultdict(set)
    for m, info in files.items():
        for imp in info.imports:
            for cand in (imp, imp.rsplit(".", 1)[0] if "." in imp else imp):
                if cand in mods and cand != m:
                    edges[m].add(cand)
    return edges


def crossings(files: dict[str, "FileInfo"]) -> list[str]:
    """★ 越层调用清单(空=分层干净)。

    抽成函数而不是写在 `main()` 里,是为了让 `tests/smoke.py` 能把它当**护栏**
    直接调用 —— 否则"理清分层"只是一次性的,下次谁 import 一下又长回去。
    """
    bad: list[str] = []
    for m, info in files.items():
        for imp in info.imports:
            if imp.split(".")[0] not in ("app", "config", "vendor"):
                continue
            a, b = layer_of(m), layer_of(imp)
            if a == b or a == "other" or b == "other":
                continue
            if a == "bootstrap":          # 装配层允许往下够任何一层
                continue
            if (a, b) not in ALLOWED_EDGES:
                bad.append(f"`{m}`({a}) → `{imp}`({b})")
    return sorted(set(bad))


def find_cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan 强连通分量(>1 或自环 = 循环依赖)。"""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on: set[str] = set()
    out: list[list[str]] = []
    counter = [0]

    def strong(v: str) -> None:
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in sorted(edges.get(v, ())):
            if w not in index:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1 or (len(comp) == 1 and comp[0] in edges.get(comp[0], ())):
                out.append(sorted(comp))

    for v in sorted(set(edges) | {m for s in edges.values() for m in s}):
        if v not in index:
            strong(v)
    return out


def append_pairs() -> set[tuple[str, str]]:
    """`(vendor 目标模块, 生成它的补丁模块)` 对。

    来源单一:`_extract_vendor.APPENDS` —— 这里再抄一份映射就是第 ④/⑨ 条
    ("同一逻辑复制多份、改一处漏一处")。
    """
    from tools._extract_vendor import APPENDS

    return {(f"vendor.{t.rsplit('.', 1)[0]}", f"tools.vendor_patches.{p.stem}")
            for t, p in APPENDS.items()}


def same_source_dup(entries: list[str]) -> bool:
    """这组同构是否**恰好**是「vendor 文件 ↔ 生成它的补丁」(逐字相同是设计如此)。

    ★ 判据必须恰好那一对。早一版写成"组内模块去重后只剩一个来源就跳过",
      结果把 `tests.smoke` 里**同一个模块内**两个同构函数(最该报的那种)
      一起吞了 —— 又是"判据看着对、实际检查的是别的东西"(第 ⑦/⑪ 条)。
    """
    mods = {e.split(":", 1)[0] for e in entries}
    return any({a, b} == mods for a, b in append_pairs())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", default="", help="同时写一份 markdown 报告")
    ap.add_argument("--top", type=int, default=12)
    args = ap.parse_args()

    files, _alias = load()
    edges = internal_edges(files)
    lines: list[str] = []
    say = lines.append

    # ---------- 1. 规模 ----------
    say("## 1. 模块规模（上帝文件）")
    say("")
    say("| 模块 | 行数 | 定义数 |")
    say("|---|---:|---:|")
    by_size = sorted(files.values(), key=lambda f: -f.lines)[: args.top]
    for f in by_size:
        say(f"| `{f.module}` | {f.lines} | {len(f.defs)} |")
    total = sum(f.lines for f in files.values())
    say("")
    say(f"合计 {len(files)} 个模块 / {total} 行。")
    say("")

    # ---------- 2. 依赖图 ----------
    say("## 2. 依赖：循环与越层")
    say("")
    cycles = find_cycles(edges)
    if cycles:
        say("**循环依赖**（改一个模块要同时想着另一个，且容易 import 期炸）：")
        say("")
        for c in cycles:
            say("- " + " → ".join(f"`{m}`" for m in c))
    else:
        say("循环依赖：无。")
    say("")
    bad = ["- " + c for c in crossings(files)]
    if bad:
        say("**越层调用**（边界破损，通常意味着业务逻辑漏到了别的层）：")
        say("")
        for b_ in sorted(set(bad)):
            say(b_)
    else:
        say("越层调用：无。")
    say("")

    # ---------- 3. 假接线 ----------
    say("## 3. 假接线：没人用的定义 + 没人读的配置")
    say("")
    used: set[str] = set()
    for info in files.values():
        used |= info.imported_names
        used |= info.attrs
        # 同文件内部调用也算用（.foo / foo(）
        for name, _ln, _n, _scope in info.defs:
            pass
    # ★ 只查"顶层函数/类",且必须排除这四类天生的假阳性:
    #   ① FastAPI 路由函数(入口是 HTTP,不是 Python 引用);
    #   ② pydantic 模型(给 FastAPI 做入参/出参,靠类型注解被用);
    #   ③ **任何带装饰器的函数** —— 装饰器的意义就是"交给框架注册/调度",
    #      没人直接 by name 调它(`@event.listens_for` 的 `_fk_on` 就被
    #      误报过)。宁可漏报,也不能像第一版那样报 270 处假警;
    #   ④ 名字在仓库任何地方**作为文本**出现过第二次(动态 import/getattr/
    #      文档/页面字符串)。
    routes: set[str] = set()
    models: set[str] = set()
    decorated: set[str] = set()
    for m, info in files.items():
        if info.tree is None:
            continue
        for node in ast.walk(info.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.decorator_list:      # ③ 交给框架注册的,不算没人用
                    decorated.add(f"{m}:{node.lineno}")
                for d in node.decorator_list:
                    # ★ 装饰器常常是**调用**形式 `@router.get("")` —— 直接
                    #   dotted(Call) 得到空串,会把真实路由误判成死代码
                    #   (第一版就这么把 6 个接口列进了"待删除"清单)。
                    tgt = d.func if isinstance(d, ast.Call) else d
                    if dotted(tgt).split(".")[0] in ("router", "app"):
                        routes.add(f"{m}:{node.lineno}")
            elif isinstance(node, ast.ClassDef):
                bases = {dotted(b).split(".")[-1] for b in node.bases}
                # pydantic 模型靠类型注解被 FastAPI 用；PlatformAdapter 子类靠
                # `register` 注册表被 `get_adapter` 取用 —— 都不是"没人用"
                if bases & {"BaseModel", "BaseSettings", "Enum",
                            "Exception", "Protocol", "PlatformAdapter"}:
                    models.add(f"{m}:{node.lineno}")
    corpus = "\n".join(
        (ROOT / t).read_text(encoding="utf-8", errors="replace")
        for t in ("web/console.html",) if (ROOT / t).exists())
    corpus += "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for top in SCAN for p in (ROOT / top).rglob("*.py")
        if "__pycache__" not in p.parts)
    dead: list[str] = []
    for m, info in files.items():
        if m.endswith("__init__") or layer_of(m) == "vendor":
            continue
        for name, ln, _n, scope in info.defs:
            if scope == "method" or name.startswith("__"):
                continue
            if f"{m}:{ln}" in routes or f"{m}:{ln}" in models:
                continue
            if f"{m}:{ln}" in decorated:
                continue
            hit = any(u == name or u.endswith("." + name) for u in used)
            if hit or corpus.count(name) > 1:
                continue
            dead.append(f"- `{m}:{ln}` `{name}`（{scope}）")
    if dead:
        say(f"**零引用定义** {len(dead)} 处（写完没人调 = 半接线/死代码）：")
        say("")
        for d in dead[: args.top * 4]:
            say(d)
        if len(dead) > args.top * 4:
            say(f"- …还有 {len(dead) - args.top * 4} 处")
    else:
        say("零引用定义：无。")
    say("")

    # 配置项：Settings 里定义、全库没人读
    cfg = ROOT / "config" / "settings.py"
    fields: list[tuple[str, int]] = []
    if cfg.exists():
        tree = ast.parse(cfg.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for st in node.body:
                    if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                        fields.append((st.target.id, st.lineno))
                    elif isinstance(st, ast.Assign):
                        for t in st.targets:
                            if isinstance(t, ast.Name):
                                fields.append((t.id, st.lineno))
    # ★ pydantic 的保留字段:它们不是"我们定义的配置项",是框架自己读的。
    #   不排除就会每次体检都挂一条假红 —— 假红和假绿同罪,看久了没人信体检。
    _FRAMEWORK_FIELDS = {"model_config"}
    fields = [f for f in fields if f[0] not in _FRAMEWORK_FIELDS]
    corpus: list[str] = []
    for p in list((ROOT / "app").rglob("*.py")) + list((ROOT / "tools").rglob("*.py")):
        corpus.append(p.read_text(encoding="utf-8", errors="replace"))
    joined = "\n".join(corpus)
    # ★ `getattr(st, "pan_space_recheck_h", 24)` 这种动态读也算读过 ——
    #   不认它就会把"用 getattr 兜底的配置"误报成假配置。
    unread = [f"{name}:{ln}" for name, ln in fields
              if f".{name}" not in joined and f'"{name}"' not in joined]
    say(f"Settings 字段 {len(fields)} 个，其中 **{len(unread)} 个全库没人读**（假配置）：")
    say("")
    for u in unread[: args.top * 4]:
        say(f"- `{u}`")
    say("")

    # ---------- 4. 重复实现 ----------
    say("## 4. 重复实现：函数体完全同构的多份拷贝")
    say("")
    groups: dict[str, list[str]] = defaultdict(list)
    for m, info in files.items():
        for name, h in info.body_hashes.items():
            if len(h) < 200:      # 太短的（pass/return 常量）不算
                continue
            groups[h].append(f"{m}:{name}")
    dups = {h: v for h, v in groups.items() if len(v) > 1}

    # ★ "同源"不算重复(2026-10-26 夜审):`tools/vendor_patches/*.py` 是
    #   `vendor/*.py` 里**被追加那一段**的源文件 —— 抽取脚本把它原样 append
    #   进目标,两份必然逐字同构。把它们报成"重复实现"等于每次体检挂 6 条假红;
    #   这一节被假红占满之后,真重复(改一处漏一处的那种)就被埋掉了 ——
    #   假红和假绿同罪(与上面 `_FRAMEWORK_FIELDS` 同一个道理)。
    _cross: dict[str, list[str]] = {}
    _same_src = 0
    for h, v in dups.items():
        if same_source_dup(v):
            _same_src += 1
        else:
            _cross[h] = v          # 跨源 / 同模块内,都算真重复
    dups = _cross

    if dups:
        for v in sorted(dups.values(), key=len, reverse=True)[: args.top]:
            say("- " + " ‖ ".join(f"`{x}`" for x in v))
        if _same_src:
            say("")
            say(f"（已跳过 {_same_src} 组**同源**同构：vendor 文件 ↔ 生成它的 "
                f"vendor_patches 补丁，逐字相同是设计如此）")
    else:
        say("同构函数体：无。")
    say("")

    # ---------- 5. 长函数 ----------
    say("## 5. 长函数（>120 行，通常一件事里混了好几件）")
    say("")
    longs = []
    for m, info in files.items():
        for name, ln, n, _scope in info.defs:
            if n > 120:
                longs.append((n, f"`{m}:{ln}` `{name}` ({n} 行)"))
    for _n, s in sorted(longs, reverse=True)[: args.top]:
        say(f"- {s}")
    say("")
    say("（类不算长函数，只是体量信号；上面标 class 的请当作“上帝类”看）")
    if not longs:
        say("无。")
    say("")

    text = "\n".join(lines)
    print(text)
    if args.md:
        out = ROOT / args.md
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("# 架构体检报告\n\n" + text, encoding="utf-8")
        print(f"\n已写入:{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
