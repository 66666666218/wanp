"""打包工具链（`tools/cythonize_build.py` + `tools/build_app.py`）的回归测试。

这三条**都是踩过的**，而且共同点是：出错时**没有任何报错**。
  ① 旧 `.pyd` 被增量编译留下 ⇒ exe 里是旧机器码。11-23 实测：`rollout.pyd`
     还是 11-02 的，而 `rollout.py` 在 11-20 已加入发帖执行许可闸 ——
     编译成功、文件齐全、打包成功，但防破解的闸根本不存在。
  ② `print("  ✓")` 在 GBK 控制台抛 UnicodeEncodeError，且发生在编译**成功之后**，
     退出码非 0 ⇒ build_app 误判失败。
  ③ PyInstaller 用当前解释器、Cython 固定用 `.venv-clean`：版本不一致时
     cp313 的 pyd 在 3.14 里导不进来，打出的 exe 静默缺授权模块。

这些测试只用 tmp_path 里的假文件，不真的调用 cl.exe。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import build_app  # noqa: E402
import cythonize_build as CB  # noqa: E402


def test_there_is_exactly_one_compile_modules() -> None:
    """`compile_modules` 曾被定义两次（后半截静默覆盖前半截）。

    后果：改了第一份的人以为改完了，实际跑的是第二份。用 AST 直接数，
    而不是靠"读一遍看着对"。
    """
    import ast

    src = (Path(CB.__file__)).read_text(encoding="utf-8")
    names = [n.name for n in ast.parse(src).body if isinstance(n, ast.FunctionDef)]
    dups = sorted({n for n in names if names.count(n) > 1})
    assert dups == [], f"重复定义的函数：{dups}"


def test_drop_stale_artifacts_removes_c_pyd_and_build_dirs(
        monkeypatch, tmp_path) -> None:
    """编译前必须清掉旧 .c / *.pyd / build/temp.* / build/lib.*。

    mtime 判新旧在这里是不可靠的：`git checkout` 会把 `.py` 的 mtime
    还原成提交时刻，可能比上一次构建出的 `.pyd` 更旧 ⇒ setuptools 判
    "无需重编" ⇒ 旧机器码进发布包（11-23 实测踩到，授权闸直接没了）。
    """
    svc = tmp_path / "qqdrive" / "services"
    svc.mkdir(parents=True)
    c = svc / "relprobe.c"
    pyd = svc / "relprobe.cp313-win_amd64.pyd"
    c.write_text("/* stale */", encoding="utf-8")
    pyd.write_bytes(b"MZ stale")

    # 打包中间产物：temp.* 里是 .obj，lib.* 里是上次链接出的 .pyd
    temp = tmp_path / "build" / "temp.win-amd64-cpython-313"
    lib = tmp_path / "build" / "lib.win-amd64-cpython-313"
    for d in (temp, lib):
        d.mkdir(parents=True)
        (d / "relprobe.obj").write_bytes(b"obj")

    old_root, old_mods = CB.ROOT, CB.MODULES
    CB.ROOT = tmp_path
    CB.MODULES = {"qqdrive.services.relprobe": "qqdrive/services/relprobe.py"}
    try:
        CB._drop_stale_artifacts()
    finally:
        CB.ROOT, CB.MODULES = old_root, old_mods

    assert not c.exists(), "旧的 .c 必须删掉，否则 Cython 不会重跑"
    assert not pyd.exists(), "旧的 .pyd 必须删掉，否则会被直接沿用"
    assert not temp.exists() and not lib.exists(), \
        "build/temp.* 与 lib.* 也要清，否则 setuptools 会从那里捞回旧 .obj"


def test_say_never_raises_on_gbk_console(monkeypatch, capsys) -> None:
    """GBK 控制台下 `_say("✓ 中文")` 不许抛异常。

    ⚠️ 11-23 实测：`print("  ✓", pyd)` 抛
    `UnicodeEncodeError: 'gbk' codec can't encode character '\\u2713'`，
    而且是在**编译成功之后**抛 —— 看起来像"编译失败"，实际产物都在，
    真正的损失是退出码非 0（build_app 据此判失败）。
    """
    class _GbkStdout:
        """模拟 GBK 控制台：写非 GBK 字符时抛 UnicodeEncodeError。"""

        def write(self, s: str) -> int:
            s.encode("gbk")          # 抛 UnicodeEncodeError
            return len(s)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sys, "stdout", _GbkStdout())
    CB._say("  ✓ D:/x.pyd")          # 不许抛
    CB._say("纯中文没问题的")          # 中文本身 GBK 能编码


@pytest.mark.parametrize("tool", [build_app, CB],
                         ids=["build_app", "cythonize_build"])
def test_no_print_literal_can_break_gbk_console(tool) -> None:
    """**所有** `print()` 里的字面量都必须能被 GBK 编码。

    原来的写法是 `assert "✓" not in src` —— 只赌了一个字符。11-23 实测：
    修掉 `✓` 之后，`build_app.py` 末尾的 `✅` 在**打包成功之后**又崩了一次
    （artifacts 都在，退出码 1，build_app 判定失败）。同样的字符还有
    `🔒 🚨 ⚠️ ⇒`：注释里无所谓，但只要进了 `print()` 就会崩。

    所以按 AST 取**真正会被打印的**字面量，逐字符试 `encode("gbk")`
    —— 比维护一个"哪个字符有毒"的黑名单可靠得多。
    """
    import ast

    src = Path(tool.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    offenders: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = getattr(fn, "id", None) or getattr(fn, "attr", None)
        if name != "print":
            continue
        # print 的参数里所有字符串**常量**片段都必须可 GBK 编码
        for arg in ast.walk(node):
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                try:
                    arg.value.encode("gbk")
                except UnicodeEncodeError as exc:
                    bad = arg.value[exc.start:exc.end]
                    offenders.append(
                        f"L{node.lineno} {bad!r} U+{ord(bad[0]):04X} "
                        f"in: {arg.value.strip()[:50]}")

    assert offenders == [], (
        "这些 print 字面量在 GBK 控制台会抛 UnicodeEncodeError：\n  "
        + "\n  ".join(offenders))


def test_interpreter_mismatch_is_rejected(monkeypatch) -> None:
    """解释器版本不一致必须**开编前**就停。

    PyInstaller 用 `sys.executable`，Cython 却固定用 `.venv-clean`。
    版本不一致时 cp313 的 pyd 在 3.14 里导不进来，PyInstaller 静态分析
    只看到"模块不存在" ⇒ 打出的 exe 缺授权模块，而打包过程毫无报错。
    """
    # ⚠️ 判据必须是**完整路径相等**，不能写 `".venv" in cmd[0]` ——
    #    在 `.venv-build` 里跑测试时，`sys.executable` 自己就含 ".venv"，
    #    两边都会返回 3.12，于是"不匹配"永远测不出来（3.13 环境下实测踩到）。
    venv_py = Path("/fake/.venv-clean/Scripts/python.exe")

    def fake_run(cmd, **kw):  # noqa: ANN001
        same = Path(str(cmd[0])) == venv_py
        return type("R", (), {
            "stdout": "3.12" if same else "3.14",
            "returncode": 0})()

    monkeypatch.setattr(build_app.subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as ei:
        build_app._check_interpreter_matches_venv(venv_py)
    msg = str(ei.value)
    assert "解释器不匹配" in msg
    assert "3.12" in msg and "3.14" in msg, "要把两边的版本都写出来，否则没法排查"


def test_interpreter_match_passes(monkeypatch) -> None:
    monkeypatch.setattr(
        build_app.subprocess, "run",
        lambda cmd, **kw: type("R", (), {"stdout": "3.13", "returncode": 0})())
    build_app._check_interpreter_matches_venv(Path("/fake/.venv-clean/python"))


def test_stash_and_restore_roundtrip(monkeypatch, tmp_path) -> None:
    """打包期挪走 .py 后必须能原样还原 —— 否则 PyInstaller 报错时
    用户手上一堆 `.py.cython-stash`，源码"消失"了。"""
    src = tmp_path / "svc.py"
    src.write_text("X = 1\n", encoding="utf-8")

    old_root, old_mods = CB.ROOT, CB.MODULES
    CB.ROOT = tmp_path
    CB.MODULES = {"svc": "svc.py"}
    try:
        moved = CB.stash_sources()
        assert not src.exists()
        assert (tmp_path / "svc.py.cython-stash").is_file()

        CB.restore_sources(moved)
        assert src.is_file() and src.read_text(encoding="utf-8") == "X = 1\n"
        assert not (tmp_path / "svc.py.cython-stash").exists()
    finally:
        CB.ROOT, CB.MODULES = old_root, old_mods


def test_restore_is_idempotent(tmp_path) -> None:
    """还原跑两次不该抛（finally 里可能被重复调用）。"""
    old_root, old_mods = CB.ROOT, CB.MODULES
    CB.ROOT = tmp_path
    CB.MODULES = {"svc": "svc.py"}
    try:
        moved = CB.stash_sources()      # 源文件不存在 → 空列表
        CB.restore_sources(moved)
        CB.restore_sources(moved)
    finally:
        CB.ROOT, CB.MODULES = old_root, old_mods