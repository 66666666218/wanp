# -*- coding: utf-8 -*-
"""换机器 / 打包成绿色版时的可移植性。

这些用例守的是同一类事故：**开发机上一切正常，换台电脑第一下就崩**。
历史上真踩过的三处：

  · `requests` 没写进 `pyproject.toml`（干净环境装完 `ModuleNotFoundError`）；
  · redian 根目录写死 `D:/code/redian`（换机器后网盘层全不可用）；
  · CLI 二进制只认 `D:/nodejs/...`（新电脑上找不到，且报错与"没登录"同形）。

前两条没法用单测钉住"文件里有没有那一行"以外的形态，所以这里测的是
**解析逻辑**：环境变量优先、探测不到才退回，而不是把路径当真理。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


# --- redian 根目录 ---

def test_redian_root_defaults_to_dev_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """没设环境变量时用默认值（保持老行为，不要因为"可移植"就改坏本机）。"""
    from qqdrive.services import xunlei as X

    monkeypatch.delenv("REDIAN_ROOT", raising=False)
    assert X.redian_root() == X.DEFAULT_REDIAN_ROOT


def test_redian_root_honours_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """设了 `REDIAN_ROOT` 就听它的 —— 这是换机器时**唯一**该动的地方。"""
    from qqdrive.services import xunlei as X

    monkeypatch.setenv("REDIAN_ROOT", "Z:/somewhere/redian")
    assert X.redian_root() == Path("Z:/somewhere/redian")


def test_redian_root_ignores_blank_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """`.env` 里写了 `REDIAN_ROOT=`（空值）要当"没改"，不能解析成当前目录。

    空字符串喂给 `Path("")` 是 `.` —— 那会让 `root.exists()` 恒为真，
    然后拿 CWD 当 redian 项目去 `sys.path.insert`，症状是
    "导入 redian.baidu 失败: ModuleNotFoundError"，比原报错更难懂。
    """
    from qqdrive.services import xunlei as X

    monkeypatch.setenv("REDIAN_ROOT", "   ")
    assert X.redian_root() == X.DEFAULT_REDIAN_ROOT


def test_redian_root_is_read_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """必须是函数、不是常量：`REDIAN_ROOT` 常量在 import 时就定死了，
    改了环境变量也不生效（而这恰恰是 exe 里读 `.env` 的时机）。"""
    from qqdrive.services import xunlei as X

    before = X.redian_root()
    monkeypatch.setenv("REDIAN_ROOT", "Z:/other")
    assert X.redian_root() != before


# --- CLI 二进制 ---

def test_cli_bin_env_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """`CLI_BIN` 显式指定就绝对优先，不去探测。"""
    from qqdrive.core.config import ChannelConfig

    monkeypatch.setenv("CLI_BIN", "Z:/tools/tencent-channel-cli.exe")
    assert ChannelConfig().resolve_cli_bin() == "Z:/tools/tencent-channel-cli.exe"


def test_cli_bin_probes_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    """探测到候选路径就用它（老实现只写死 `D:/nodejs/...`，这是回归线）。"""
    from qqdrive.core import config as C

    monkeypatch.delenv("CLI_BIN", raising=False)
    fake = Path("Z:/npm-global/node_modules/tencent-channel-cli/node_modules/"
                "tencent-channel-cli-win32-x64/bin/tencent-channel-cli.exe")
    monkeypatch.setattr(C, "_win_bin_candidates", lambda: (fake,))
    monkeypatch.setattr(C.Path, "exists", lambda self: str(self) == str(fake))
    assert C.ChannelConfig().resolve_cli_bin() == str(fake)


def test_cli_bin_falls_back_to_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """候选全不存在时退回 PATH 查找，最后才交回裸名字。"""
    from qqdrive.core import config as C

    monkeypatch.delenv("CLI_BIN", raising=False)
    monkeypatch.setattr(C, "_win_bin_candidates", lambda: ())
    monkeypatch.setattr(C.shutil, "which", lambda n: "Z:/bin/" + n)
    assert C.ChannelConfig().resolve_cli_bin() == "Z:/bin/tencent-channel-cli.exe"

    monkeypatch.setattr(C.shutil, "which", lambda n: None)
    assert C.ChannelConfig().resolve_cli_bin() == "tencent-channel-cli"


def test_cli_bin_candidates_include_appdata(monkeypatch: pytest.MonkeyPatch) -> None:
    """常见 npm 全局前缀要覆盖到 `%APPDATA%/npm` —— Windows 默认安装就在那儿。"""
    from qqdrive.core import config as C

    monkeypatch.setenv("APPDATA", "C:/Users/someone/AppData/Roaming")
    prefixes = C._npm_prefixes()
    assert any("AppData" in str(p) and p.name == "npm" for p in prefixes)


# --- 首次运行自举：配置模板 ---

def _fake_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from qqdrive.webui import data as D

    monkeypatch.setattr(D, "app_root", lambda: tmp_path)
    return tmp_path


def test_bootstrap_creates_accounts_template(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """空目录首启要铺出 `config/accounts.json`。

    没有它，网盘层一个凭据都没有，而用户不知道字段叫什么、cookie 从哪抄 ——
    这是"必填但无从下手"的一类事，模板文件本身就是说明书。
    """
    from qqdrive.webui import data as D

    root = _fake_root(tmp_path, monkeypatch)
    (root / "config").mkdir()
    (root / "config" / "accounts.example.json").write_text(
        json.dumps({"quark": [{"label": "主号", "cookie": ""}]}), encoding="utf-8")

    notes = D.bootstrap()

    target = root / "config" / "accounts.json"
    assert target.is_file()
    assert json.loads(target.read_text(encoding="utf-8"))["quark"][0]["label"] == "主号"
    assert any("accounts.json" in n for n in notes)


def test_bootstrap_never_creates_qq_accounts(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """**故意不铺** `qq_accounts.json`。

    铺了会造出几个 token 文件不存在的"幽灵号"（界面上排排坐的红的），
    而加号已有「扫码登录新号」自动登记 —— 手填那份文件是没人需要的路。
    """
    root = _fake_root(tmp_path, monkeypatch)
    (root / "config").mkdir()
    (root / "config" / "qq_accounts.example.json").write_text(
        json.dumps({"accounts": [{"label": "主号", "token_file": "x"}]}),
        encoding="utf-8")

    from qqdrive.webui import data as D
    D.bootstrap()

    assert not (root / "config" / "qq_accounts.json").exists()


def test_bootstrap_does_not_clobber_user_config(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """用户已经填好的 `accounts.json` 绝不能被模板覆盖（每次启动都会跑自举）。"""
    root = _fake_root(tmp_path, monkeypatch)
    (root / "config").mkdir()
    (root / "config" / "accounts.example.json").write_text('{"quark": []}', encoding="utf-8")
    mine = root / "config" / "accounts.json"
    mine.write_text('{"quark": [{"label": "我的号"}]}', encoding="utf-8")

    from qqdrive.webui import data as D
    D.bootstrap()

    assert "我的号" in mine.read_text(encoding="utf-8")


def test_bootstrap_creates_dirs_in_empty_dir(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """空目录（绿色版丢在桌面上的情形）也要自己把 data/ config/ 建出来。"""
    root = _fake_root(tmp_path, monkeypatch)
    (root / ".env.example").write_text("DAILY_PAN=quark-own\n", encoding="utf-8")

    from qqdrive.webui import data as D
    D.bootstrap()

    assert (root / ".env").is_file()
    for d in ("data", "data/daily", "config"):
        assert (root / d).is_dir()
