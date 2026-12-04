# -*- coding: utf-8 -*-
"""Cython 注解强类型安全闸(2026-12-02 客户机 /api/dashboard 500)。

客户机上 app/services/matrix.py 被编成 .pyd。Cython 3 默认把
`x: dict[str, ...] = defaultdict(...)` 里的注解当 C 层类型声明,生成
PyDict_CheckExact —— 只认纯 dict,defaultdict 子类在赋值当场 TypeError。
结果 overview() / validate_isolation() 全炸,首页总览接口返回 500。

两道闸:
  1. app/ config/ 里不许再出现"注解 dict/list + 赋子类容器";
  2. 发布链路的 cythonize 必须关闭 annotation_typing。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 注解声明的是内置容器,右边却给了它的子类
_BAD = re.compile(
    r":\s*(?:dict|list|set|tuple)\s*\[[^\]]*\]\s*=\s*"
    r"(?:defaultdict|Counter|deque|OrderedDict|UserDict|UserList)\s*\("
)


def test_compiled_modules_have_no_annotated_subclass_assignment():
    hits: list[str] = []
    for top in ("app", "config"):          # 只有这两个目录会被编成 .pyd
        for p in (ROOT / top).rglob("*.py"):
            for no, line in enumerate(
                    p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if _BAD.search(line):
                    hits.append(f"{p.relative_to(ROOT)}:{no}: {line.strip()}")
    assert not hits, "Cython 会把这类注解当类型断言,交付包运行时必炸:\n" + "\n".join(hits)


def test_release_build_disables_annotation_typing():
    src = (ROOT / "tools" / "make_release.py").read_text(encoding="utf-8")
    assert 'compiler_directives={"annotation_typing": False}' in src, \
        "发布打包的 cythonize 必须关闭 annotation_typing,否则同类 bug 会再进交付包"


def test_matrix_does_not_use_defaultdict_at_all():
    """matrix.py 全量编译,连 import 都不留,免得有人顺手又用回去。

    注释里会提到这个词(解释为什么不能用),所以只看真实调用与 import。
    """
    src = (ROOT / "app" / "services" / "matrix.py").read_text(encoding="utf-8")
    code = "\n".join(re.sub(r"#.*$", "", ln) for ln in src.splitlines())
    assert not re.search(r"\bdefaultdict\s*\(", code), "matrix.py 不得调用 defaultdict"
    assert not re.search(r"from\s+collections\s+import[^\n]*defaultdict", code), \
        "matrix.py 不得导入 defaultdict"
