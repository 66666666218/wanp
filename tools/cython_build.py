"""把选定的纯 Python 模块编译成 .pyd（Cython + MSVC）。

为什么只在 staging 树里做：
- 不污染源码目录，失败可直接删掉；
- 编译后删除对应 .py，让 Python 优先加载 .pyd；
- PyInstaller 从 staging 树打包，包里不再带这些模块的字节码。

用法：
    python tools/cython_build.py --out build/cython-src
    python -c "import pipeline.decider"   # 在 staging 目录里验证
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 只编译纯 Python、无 FastAPI/Playwright 动态依赖的高价值模块
TARGETS = [
    "pipeline/decider.py",
    "pipeline/filters.py",
    "pipeline/compliance.py",
    "pipeline/heat.py",
    "prompts/rewrite.py",
    "core/cloud_license.py",
    "pipeline/rewriter.py",
]

COPY_DIRS = ["config", "core", "pipeline", "prompts", "sources", "publishers", "server"]
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")


def _copy_tree(dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for name in COPY_DIRS:
        shutil.copytree(ROOT / name, dst / name, ignore=IGNORE)
    web = ROOT / "web" / "dist"
    if web.exists():
        shutil.copytree(web, dst / "web" / "dist", ignore=IGNORE)
    # 测试/运行需要的顶层文件（不含 .env/数据/卡密）
    for name in ("README.md", "requirements.txt"):
        p = ROOT / name
        if p.exists():
            shutil.copy2(p, dst / name)


def _setup_py(targets: list[str]) -> str:
    return (
        "from setuptools import setup\n"
        "from Cython.Build import cythonize\n"
        f"TARGETS = {targets!r}\n"
        "exts = cythonize(\n"
        "    TARGETS,\n"
        "    compiler_directives={\n"
        "        'language_level': 3,\n"
        "        'embedsignature': False,\n"
        "        'binding': True,\n"
        "    },\n"
        "    quiet=True,\n"
        ")\n"
        "setup(name='gzh-cython', ext_modules=exts,\n"
        "      script_args=['build_ext', '--inplace'])\n"
    )


def build(out: Path) -> int:
    _copy_tree(out)
    (out / "setup_cython.py").write_text(_setup_py(TARGETS), encoding="utf-8")
    print(f"[cython] staging: {out}")
    r = subprocess.run([sys.executable, "setup_cython.py"], cwd=out)
    if r.returncode != 0:
        print("[cython] 编译失败，保留 staging 供排查")
        return r.returncode
    removed = 0
    for rel in TARGETS:
        p = out / rel
        if p.exists():
            p.unlink()
            removed += 1
        c_file = p.with_suffix(".c")
        if c_file.exists():
            c_file.unlink()
    build_dir = out / "build"
    if build_dir.exists():
        shutil.rmtree(build_dir, ignore_errors=True)
    pyd = list(out.rglob("*.pyd"))
    print(f"[cython] 删除 {removed} 个 .py，生成 {len(pyd)} 个 .pyd")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "build" / "cython-src"))
    a = ap.parse_args()
    return build(Path(a.out).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
