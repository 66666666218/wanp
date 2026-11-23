"""把本地控制台打成单文件 exe（绿色版）。

    python tools/build_app.py            # 打包（默认先 Cython 编译授权模块）
    python tools/build_app.py --ascii    # 用 ASCII 文件名（中文名出问题时的退路）
    python tools/build_app.py --no-cython  # 跳过机器码编译（调试用）

产物：`dist/QQ频道运营台.exe`（约 20~40 MB，双击即用，**开一个窗口，不开浏览器**）。

设计口径（都是踩过的）：
  · **onefile**：双击就是一个文件，符合"软件"的直觉。缺点是启动要多解压
    2~4 秒 —— 换来的是用户不会问"这一堆 dll 能不能删"。
  · **--windowed（无黑色控制台）**：界面就是一个真窗口（pywebview + 系统自带的
    Edge WebView2），有标题栏、图标、任务栏项，关窗口 = 退出程序。
    代价是 `sys.stdout` / `sys.stderr` 是 `None`，所以 `server._setup_stdio()`
    会把两个流接进 `data/ui.log`，出问题翻那个文件（别指望有控制台输出）。
  · **不打包 `.env` / `config/` / `data/`**：那是**用户数据**。塞进 exe 里
    改不了，而且每次重建都会被覆盖。只带 `.env.example`，
    首次运行由 `webui.data.bootstrap()` 拷到 exe 同级。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

# 注意：`subprocess` 是模块级导入的 —— `_check_interpreter_matches_venv()`
# 直接引用它，测试靠 monkeypatch `build_app.subprocess.run` 注入版本号。

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ascii", action="store_true", help="用 ASCII 文件名")
    ap.add_argument("--name", default="", help="覆盖 exe 名字（不含 .exe）")
    ap.add_argument("--no-cython", dest="no_cython", action="store_true",
                    help="跳过 Cython 机器码编译（调试用）")
    args = ap.parse_args()

    # 🔒 防逆向：把授权闸（license/rollout/publisher）编译成 .pyd 机器码，
    #    打包期间把 .py 源码临时挪走 —— exe 里只留机器码，没有可反编译的源码。
    #    finally 保证：PyInstaller 无论成败，.py 都会还原回 src/。
    sys.path.insert(0, str(ROOT / "tools"))
    import cythonize_build

    moved: list[tuple[Path, Path]] = []
    if not args.no_cython:
        _check_interpreter_matches_venv(cythonize_build.VENV_PY)
        for pyd in cythonize_build.compile_modules():
            print("  OK", pyd, flush=True)
        moved = cythonize_build.stash_sources()
        if moved:
            print(f"[cython] 打包期挪走 {len(moved)} 个 .py 源码（打包后自动还原）", flush=True)
    try:
        return _run_pyinstaller(args, moved)
    finally:
        if moved:
            cythonize_build.restore_sources(moved)
            print("[cython] .py 源码已还原", flush=True)


def _check_interpreter_matches_venv(venv_py: Path) -> None:
    """PyInstaller 用 `sys.executable`，Cython 却固定用 `.venv-clean` 的 Python。

    ⚠️ 两者版本不一致时的失败方式很阴：cp313 的 .pyd 在 3.14 里**导不进来**，
    PyInstaller 的静态分析只看到"模块不存在"⇒ 打出来的 exe 缺授权模块
    （或者打包期直接炸）。而 Cython 产物的名字里就带着 ABI 标签，所以先比
    版本号，不一致就立刻停 —— 比事后拿到一个没有授权闸的 exe 好得多。
    """
    def _ver(exe: Path | str) -> str:
        return subprocess.run(
            [str(exe), "-c", "import sys;print('%d.%d' % sys.version_info[:2])"],
            capture_output=True, text=True, timeout=60).stdout.strip()

    want = _ver(venv_py)
    have = _ver(sys.executable)
    if want != have:
        raise SystemExit(
            f"解释器不匹配：当前 {sys.executable} 是 {have}，"
            f"而 Cython 用 {venv_py} 是 {want}。\n"
            f"请用构建 venv 跑打包：{venv_py} tools/build_app.py")


def _run_pyinstaller(args: argparse.Namespace, moved: list[tuple[Path, Path]]) -> int:
    name = args.name or ("qqdrive-console" if args.ascii else "QQ频道运营台")
    sep = ";" if sys.platform == "win32" else ":"

    if not (ROOT / "src" / "qqdrive" / "webui" / "static" / "index.html").exists():
        raise SystemExit("前端文件不见了：src/qqdrive/webui/static/index.html")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        # ⚠️ **不加 `--clean`**：它会先批量删 `build/` 里的临时文件，文件一多就被
        #    沙箱的"批量删除闸"拦下来，报成"PyInstaller 失败"（其实还没开始打包）。
        #    `--noconfirm` 够用：每次都会重写 spec 并按需重新分析。
        "--noconfirm", "--onefile", "--windowed",
        "--name", name,
        "--paths", str(ROOT / "src"),
        # 前端单页（打包后从 sys._MEIPASS/qqdrive/webui/static 读）
        "--add-data", f"{ROOT / 'src' / 'qqdrive' / 'webui' / 'static'}{sep}qqdrive/webui/static",
        # 配置模板（首次运行自举用）
        "--add-data", f"{ROOT / '.env.example'}{sep}.",
        # ⚠️ **只带 example**：真配置里有 cookie / token 路径，绝不能进 exe。
        #    目标目录叫 config-tpl，避免与用户现场的 config/ 混淆。
        "--add-data", f"{ROOT / 'config' / 'accounts.example.json'}{sep}config-tpl",
        # 窗口外壳：pywebview 走 WebView2（WinForms + .NET），
        # 这几处都是**动态 import**，PyInstaller 静态分析抓不到，必须显式声明。
        "--hidden-import", "webview.platforms.winforms",
        "--hidden-import", "webview.platforms.edgechromium",
        # 🚨 网盘层（百度 / 迅雷）跑的是**外部项目** `REDIAN_ROOT` 里的
        #    `app.services.{baidu,xunlei_transfer}`：运行时才 `sys.path.insert` 进去。
        #    PyInstaller 静态分析**看不见**那两个模块，它们的依赖也就不会被带进 exe。
        #    2026-10-18 真踩（装机第二天才发现）：每轮
        #    「取材失败: ModuleNotFoundError: No module named 'pydantic_settings'」，
        #    百度 + 迅雷两个源全灭 ⇒ 备选池只剩 quark 的 3 条 ⇒ 10 个目标只发出 1~2 条。
        #    日志里没有一条 ERROR，看板上只表现为"今天发得少"，极容易当成限流。
        #    ⚠️ 是**一串**懒加载依赖，补一个不够：取凭据那条路依次要
        #    pydantic_settings → sqlalchemy → pyjwt → bcrypt → cryptography。
        #    判断标准不是"能 import 模块"，而是 `xt._credentials()` 真能取到东西。
        "--collect-all", "pydantic_settings",
        "--collect-all", "sqlalchemy",
        "--collect-all", "jwt",
        "--collect-all", "bcrypt",
        "--collect-all", "cryptography",
        # .NET 运行时装载器（ClrLoader.dll 在包里，漏了会在开窗口那一瞬间报错）
        "--collect-all", "clr_loader",
        # 明显用不到的大件，排掉能省十几 MB
        "--exclude-module", "tkinter",
        "--exclude-module", "unittest",
        "--exclude-module", "pytest",
        "--exclude-module", "pydoc",
        "--exclude-module", "numpy",
        # ⚠️ PIL **不能排**：运营台的「上传群二维码 → 认出群链接」要用它读像素
        #    （zxing-cpp 只收二维/三维缓冲，不接受文件路径）。排掉的话上传二维码会
        #    报"缺少图片解码组件"，而那条路是普通用户唯一的入口。
        str(ROOT / "tools" / "app_entry.py"),
    ]
    ico = ROOT / "assets" / "app.ico"
    if ico.is_file():
        # 任务栏 / 窗口图标。不塞的话就是一个默认白板图标，很掉价
        cmd += ["--icon", str(ico)]
    print("=" * 60)
    print("  " + " ".join(cmd))
    print("=" * 60, flush=True)

    BUILD.mkdir(exist_ok=True)
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        return r.returncode

    exe = DIST / f"{name}.exe"
    if not exe.exists():
        print(f"WARN 没找到产物 {exe}")
        return 1
    size = exe.stat().st_size / 1024 / 1024
    print(f"\n[DONE] 已生成 {exe}  ({size:.1f} MB)")
    print("   放到任意空目录双击即可；首次运行会自己生成 .env 模板与 data/")
    print("   想跑真数据：把 exe 放进本项目根目录（与 .env、config/、data/ 同级）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
