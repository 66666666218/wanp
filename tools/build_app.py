"""把本地 Web 控制台打成单文件 exe（绿色版）。

    python tools/build_app.py            # 打包
    python tools/build_app.py --ascii    # 用 ASCII 文件名（中文名出问题时的退路）

产物：`dist/QQ频道运营台.exe`（约 15~20 MB，双击即用）。

设计口径（都是踩过的）：
  · **onefile**：双击就是一个文件，符合"软件"的直觉。缺点是启动要多解压
    2~4 秒 —— 换来的是用户不会问"这一堆 dll 能不能删"。
  · **--console**：故意留控制台。它承担两个职责：打印访问地址、
    以及"关掉这个窗口 = 停止服务"这个唯一可靠的退出方式。
    用 --noconsole 的话用户找不到怎么关，还得去任务管理器。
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

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ascii", action="store_true", help="用 ASCII 文件名")
    ap.add_argument("--name", default="", help="覆盖 exe 名字（不含 .exe）")
    args = ap.parse_args()

    name = args.name or ("qqdrive-console" if args.ascii else "QQ频道运营台")
    sep = ";" if sys.platform == "win32" else ":"

    if not (ROOT / "src" / "qqdrive" / "webui" / "static" / "index.html").exists():
        raise SystemExit("前端文件不见了：src/qqdrive/webui/static/index.html")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--console",
        "--name", name,
        "--paths", str(ROOT / "src"),
        # 前端单页（打包后从 sys._MEIPASS/qqdrive/webui/static 读）
        "--add-data", f"{ROOT / 'src' / 'qqdrive' / 'webui' / 'static'}{sep}qqdrive/webui/static",
        # 配置模板（首次运行自举用）
        "--add-data", f"{ROOT / '.env.example'}{sep}.",
        # ⚠️ **只带 example**：真配置里有 cookie / token 路径，绝不能进 exe。
        #    目标目录叫 config-tpl，避免与用户现场的 config/ 混淆。
        "--add-data", f"{ROOT / 'config' / 'accounts.example.json'}{sep}config-tpl",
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
    print("=" * 60)
    print("  " + " ".join(cmd))
    print("=" * 60, flush=True)

    BUILD.mkdir(exist_ok=True)
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        return r.returncode

    exe = DIST / f"{name}.exe"
    if not exe.exists():
        print(f"⚠️ 没找到产物 {exe}")
        return 1
    size = exe.stat().st_size / 1024 / 1024
    print(f"\n✅ 已生成 {exe}  ({size:.1f} MB)")
    print("   放到任意空目录双击即可；首次运行会自己生成 .env 模板与 data/")
    print("   想跑真数据：把 exe 放进本项目根目录（与 .env、config/、data/ 同级）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
