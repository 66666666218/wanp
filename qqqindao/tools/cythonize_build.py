"""把授权关键模块编译成机器码 .pyd（2026-11-02 防逆向加固）。

    python tools/cythonize_build.py            # 编译（需要先装好 VS Build Tools）
    python tools/cythonize_build.py --check    # 只检查环境，不动手

编译对象（防篡改的闸所在）：
    services/license.py     激活/心跳/令牌/验签
    services/rollout.py     发帖编排 + 第一道闸
    services/publisher.py   发帖器 + 第二道闸

为什么编译它们：PyInstaller 的 .pyc 可以被解包反编译、改两行字节码再打回去；
Cython 产物是 x64 机器码，逆向成本从"脚本小子"拉到"专业逆向"。
调用侧（app/cli/daily）仍是普通 .py —— 但它们只会**调用**这三个模块，
闸本身藏进机器码，改调用侧等于把自己的发帖功能改坏。

用法链路：tools/build_app.py 会自动调用本脚本（--cython 默认开），
编译产物 .pyd 进 PyInstaller；**.py 源码在打包阶段被临时挪走**，
打完自动还原 —— 保证 exe 里只有机器码、没有可反编译的源码。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
VENV_PY = ROOT / ".venv-clean" / "Scripts" / "python.exe"

#: 要编译的模块（import 路径 → 相对 src 的 .py）
MODULES = {
    "qqdrive.services.license": "src/qqdrive/services/license.py",
    "qqdrive.services.rollout": "src/qqdrive/services/rollout.py",
    "qqdrive.services.publisher": "src/qqdrive/services/publisher.py",
}

#: 打包期挪走 .py 时用的后缀（编译产物同名 .pyd 留在原位）
_STASH_SUFFIX = ".cython-stash"


def find_vcvars() -> Path | None:
    """定位 vcvars64.bat（先 D 盘安装目录，再常规位置）。"""
    candidates = [
        Path("D:/VS2022BuildTools/VC/Auxiliary/Build/vcvars64.bat"),
        Path("C:/Program Files (x86)/Microsoft Visual Studio/2022/BuildTools/VC/Auxiliary/Build/vcvars64.bat"),
    ]
    # 兜底：用 vswhere 全盘找
    vswhere = Path("C:/Program Files (x86)/Microsoft Visual Studio/Installer/vswhere.exe")
    if vswhere.exists():
        try:
            out = subprocess.run(
                [str(vswhere), "-all", "-products", "*",
                 "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                 "-property", "installationPath"],
                capture_output=True, text=True, timeout=30).stdout.strip()
            for line in out.splitlines():
                p = Path(line.strip()) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
                candidates.insert(0, p)
        except Exception:  # noqa: BLE001
            pass
    for c in candidates:
        if c.is_file():
            return c
    return None


def check_env() -> tuple[bool, str]:
    problems = []
    if not VENV_PY.is_file():
        problems.append(f"找不到打包 venv: {VENV_PY}")
    vcvars = find_vcvars()
    if vcvars is None:
        problems.append("找不到 vcvars64.bat（VS Build Tools 的 MSVC 组件没装？）")
    try:
        subprocess.run([str(VENV_PY), "-c", "import Cython"],
                       capture_output=True, check=True, timeout=60)
    except Exception:  # noqa: BLE001
        problems.append(".venv-clean 里没有 Cython（pip install cython）")
    if problems:
        return False, "；".join(problems)
    return True, str(vcvars)


def find_winsdk() -> Path | None:
    """定位 Windows SDK（装在 C 盘共享位置，不跟随 VS 安装目录）。"""
    inc = Path("C:/Program Files (x86)/Windows Kits/10/Include")
    if not inc.is_dir():
        return None
    vers = [v for v in inc.iterdir() if v.is_dir() and v.name.startswith("10.")]
    if not vers:
        return None
    return max(vers, key=lambda v: [int(x) for x in v.name.split(".")])


def _drop_stale_artifacts() -> None:
    """编译前清掉旧的 .c / .pyd，**强制全量重编**。

    ⚠️ 2026-11-23 实测踩到：`git checkout` 会把 `.py` 的 mtime 还原成
    提交时的旧时间，而旧的 `.pyd` 是那次构建生成的、mtime 反而更新 ——
    setuptools 比 mtime 判"无需重编"，直接沿用了 **11-02 的机器码**。
    后果不是编译报错，而是**静默用旧逻辑打包**：rollout 里 11-20 加入的
    发帖许可闸（`lm.action_token("publish")`）根本不在 exe 里，
    等于防破解的闸被"增量编译"绕过去了。

    源码只有三个模块、全量重编约 1~3 分钟，这点时间不值得赌。
    """
    for rel in MODULES.values():
        base = ROOT / rel
        for p in base.parent.glob(f"{base.stem}.c"):
            p.unlink(missing_ok=True)
        for p in base.parent.glob(f"{base.stem}.*.pyd"):
            p.unlink(missing_ok=True)
    # build 中间产物也要清，否则 setuptools 会从 temp 里捞回旧 .obj
    for d in (ROOT / "build").glob("temp.*"):
        shutil.rmtree(d, ignore_errors=True)
    for d in (ROOT / "build").glob("lib.*"):
        shutil.rmtree(d, ignore_errors=True)


def compile_modules() -> list[str]:
    """编译三个模块，返回生成的 .pyd 路径。"""
    ok, info = check_env()
    if not ok:
        raise SystemExit(f"环境不满足：{info}")
    vcvars = Path(info)

    _drop_stale_artifacts()

    setup_py = ROOT / "_cython_setup.py"
    # cythonize() 不认点号模块名，必须给 Extension(全名, [.py 路径])
    ext_lines = ",\n".join(
        f'    Extension("{mod}", [r"{ROOT / rel}"])'
        for mod, rel in MODULES.items()
    )
    setup_py.write_text(f"""
# 自动生成：python tools/cythonize_build.py（勿手改）
from setuptools import setup, Extension
from Cython.Build import cythonize

ext_modules = [
{ext_lines}
]

setup(
    name="qqdrive-cython",
    ext_modules=cythonize(
        ext_modules,
        compiler_directives={{"language_level": "3", "boundscheck": False}},
    ),
)
""", encoding="utf-8")

    # 🚨 vcvars64 靠 reg.exe 查 SDK 路径，本机安全闸会把 reg.exe 拦掉 ⇒
    #    INCLUDE/LIB 里没有 Windows SDK ⇒ cl.exe 报「找不到 io.h」。
    #    对策：生成临时 .bat，在 vcvars 之后手动把 SDK 路径补进环境变量。
    #    （必须用 .bat 多行形式：`set A=1 && set B=%A%` 单行内 %A% 不会展开）
    sdk = find_winsdk()
    bat = ROOT / "_cython_build.bat"
    lines = [
        "@echo off",
        f'call "{vcvars}" >nul 2>&1',
    ]
    if sdk is not None:
        v = sdk.name
        s = str(sdk.parent.parent)  # sdk = ...\Kits\10\Include\<ver>，要的是 ...\Kits\10
        lines += [
            f'set "SDK={s}"',
            f'set "SDKVER={v}"',
            f'set "INCLUDE=%INCLUDE%;%SDK%\\Include\\%SDKVER%\\ucrt;'
            f'%SDK%\\Include\\%SDKVER%\\um;%SDK%\\Include\\%SDKVER%\\shared;"',
            f'set "LIB=%LIB%;%SDK%\\Lib\\%SDKVER%\\ucrt\\x64;%SDK%\\Lib\\%SDKVER%\\um\\x64;"',
            f'set "LIBPATH=%LIBPATH%;%SDK%\\Lib\\%SDKVER%\\ucrt\\x64;'
            f'%SDK%\\Lib\\%SDKVER%\\um\\x64;"',
            # rc.exe（link.exe 需要它嵌清单）在 SDK 的 bin\x64，同样要手动进 PATH
            f'set "PATH=%PATH%;%SDK%\\bin\\%SDKVER%\\x64;"',
        ]
    else:
        _say("WARN 未找到 Windows SDK，只靠 vcvars 自带的路径（可能缺 io.h）")
    lines += [
        f'cd /d "{ROOT}"',
        f'"{VENV_PY}" _cython_setup.py build_ext --inplace',
    ]
    # .bat 必须纯 ASCII（中文路径被 cmd 按 GBK 读会乱码）
    bat.write_bytes("\r\n".join(lines).encode("ascii"))

    _say(f"[cython] 编译 {len(MODULES)} 个模块（首次约 1~3 分钟）…")
    r = subprocess.run([str(bat)], capture_output=True, shell=False)
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    if r.returncode != 0:
        sys.stderr.write(out[-3000:] + "\n" + err[-3000:] + "\n")
        raise SystemExit(f"Cython 编译失败（exit={r.returncode}，详见上方输出）")
    return _collect_pyds()


def _collect_pyds() -> list[str]:
    """收集编译产物；--inplace 落盘名带 ABI 标签（license.cp313-win_amd64.pyd），
    Python 导入机制认这个名，PyInstaller 静态分析也走导入机制，无需改名。"""
    out = []
    for mod, rel in MODULES.items():
        base = (SRC / rel[len("src/"):]).resolve()          # .../license.py
        hits = sorted(base.parent.glob(f"{base.stem}.*.pyd"))
        if not hits:
            hits = list((ROOT / "build").rglob(f"{base.stem}.*.pyd"))
            if not hits:
                raise SystemExit(f"编译产物缺失: {base.parent}/{base.stem}.*.pyd")
            shutil.copy2(hits[0], base.parent)
        out.append(str(hits[0]))
    return out


def stash_sources() -> list[tuple[Path, Path]]:
    """打包前把三个 .py 挪开（PyInstaller 只认 .py 不认被同目录 .pyd 顶掉）。"""
    moved = []
    for rel in MODULES.values():
        py = ROOT / rel
        if py.is_file():
            stash = py.with_suffix(".py" + _STASH_SUFFIX)
            py.rename(stash)
            moved.append((stash, py))
    return moved


def restore_sources(moved: list[tuple[Path, Path]]) -> None:
    for stash, py in moved:
        if stash.is_file():
            stash.rename(py)


def _say(msg: str) -> None:
    """往控制台打一行，**绝不因编码崩**。

    ⚠️ 2026-11-23 实测：本机控制台是 GBK，`print("  ✓", pyd)` 抛
    `UnicodeEncodeError: 'gbk' codec can't encode character '\\u2713'` ——
    而且是在**编译已经成功之后**抛的，于是看起来像"编译失败"，实际产物
    都在。真正的损失是退出码非 0：build_app.py 会据此判定失败。
    """
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只检查环境")
    args = ap.parse_args()

    ok, info = check_env()
    if args.check:
        _say("环境 OK：" + ("vcvars=" + info if ok else info))
        return 0 if ok else 1
    if not ok:
        raise SystemExit(f"环境不满足：{info}")
    for pyd in compile_modules():
        _say(f"  OK {pyd}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
