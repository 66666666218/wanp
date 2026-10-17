"""运营台的「扫码登录新号」：拉起官方 CLI、拿二维码、等扫码、导出 token、登记。

为什么要走**子进程**而不是自己实现授权协议：
    授权/刷新/凭据落点全是官方 CLI 的事（`~/.qqcli/` + Windows 凭据管理器），
    自己复刻一遍等于再造一个登录体系，还得跟着它改。我们只做三件事：
    把二维码端到人脸上、轮询等结果、成功后把 token 导出并登记进号池。

安全边界（这条最要紧）：
    * 页面上只出现**二维码 + 授权链接**，绝不出现 token；
    * token 从凭据管理器直接写到 `~/.qqdrive/tokenN`，**不经过浏览器**；
    * 凭据管理器是**单条目**（`qq-cli:token`）—— 登录新号会覆盖旧号，
      所以必须「登录一个 → 导出一个」，UI 上也要说清这一点。
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from qqdrive.core.config import load_config
from qqdrive.services import account_registry as R
from qqdrive.services import cred_export as CE

#: `login --json` 等二维码的超时（实测秒回，给足余量）
LOGIN_TIMEOUT = 90.0
#: `poll-token` 最长 10 分钟，多给 60s 余量
POLL_TIMEOUT = 660.0

IDLE = "idle"
WAITING = "waiting"          # 二维码已出，等扫码
EXPORTING = "exporting"      # 扫完了，正在导出/登记
SUCCESS = "success"
ERROR = "error"
CANCELLED = "cancelled"


@dataclass
class LoginState:
    """给页面看的登录状态（**含二维码，不含 token**）。"""

    phase: str = IDLE
    step: str = ""
    message: str = ""
    qr: str = ""                      # data:image/png;base64,...
    uri: str = ""                     # 授权链接（扫不动时的兜底）
    label: str = ""
    token_file: str = ""
    expires_in: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["running"] = self.phase in (WAITING, EXPORTING)
        return d


class AccountLogin:
    """进程级单例：同一时刻只允许一个扫码会话。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = LoginState()
        self._proc: subprocess.Popen | None = None
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None

    # --- 对外 ---

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._state.as_dict()

    def start(self, label: str) -> tuple[bool, str]:
        """开始一个扫码会话。返回 `(是否启动, 提示)`。"""
        label = (label or "").strip()
        if not label:
            return False, "别名不能为空"
        with self._lock:
            if self._state.phase in (WAITING, EXPORTING):
                return False, "已经有一个扫码会话在进行中，先把二维码扫了或取消"
            token_name = R.free_token_name()
            token_file = R.TOKEN_HOME / token_name
            self._state = LoginState(phase=WAITING, step="正在请求二维码…",
                                     label=label, token_file=str(token_file),
                                     started_at=time.time())
            self._cancel.clear()
        self._thread = threading.Thread(target=self._run, args=(label, token_file),
                                        name="qq-login", daemon=True)
        self._thread.start()
        return True, "二维码生成中"

    def cancel(self) -> bool:
        with self._lock:
            if self._state.phase not in (WAITING, EXPORTING):
                return False
            self._cancel.set()
            self._state.phase = CANCELLED
            self._state.message = "已取消（二维码作废，重新登录会生成新的）"
            self._state.qr = ""
            self._state.finished_at = time.time()
            proc = self._proc
        _kill(proc)
        return True

    # --- 内部 ---

    def _set(self, **kw: Any) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self._state, k, v)

    def _cli(self) -> str:
        return load_config().channel.resolve_cli_bin()

    def _spawn(self, args: list[str], timeout: float) -> tuple[int, str, str]:
        """跑一次 CLI，返回 `(rc, stdout, stderr)`。超时按失败处理。"""
        cmd = [self._cli(), *args]
        flags = 0
        if sys.platform == "win32":
            # 不额外弹一个黑框；父进程（exe）自己有控制台
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(  # noqa: S603 - 固定可执行 + 固定参数
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=flags,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "找不到 tencent-channel-cli —— 这台机器没装官方 CLI，"
                "装好后重试（或设 CHANNEL_CLI_BIN 指到它）") from exc
        with self._lock:
            self._proc = proc

        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(proc)
            raise RuntimeError(f"CLI 超时（{int(timeout)}s 没返回）：{' '.join(args)}")
        finally:
            with self._lock:
                self._proc = None
        return (proc.returncode,
                out.decode("utf-8", "replace"),
                err.decode("utf-8", "replace"))

    def _run(self, label: str, token_file: Path) -> None:
        try:
            self._login(label, token_file)
        except Exception as exc:  # noqa: BLE001 - 一律收敛成页面上的一句话
            if self._cancel.is_set():
                return
            self._set(phase=ERROR, step="", qr="",
                      message=f"{type(exc).__name__}: {exc}",
                      finished_at=time.time())

    def _login(self, label: str, token_file: Path) -> None:
        # ---- 1) 拿二维码 ----
        self._set(step="正在请求二维码…")
        rc, out, err = self._spawn(["login", "--json", "--yes"], LOGIN_TIMEOUT)
        data = _json_of(out)
        if data is None or not data.get("data"):
            raise RuntimeError(
                "CLI 没有返回二维码：" + _brief(out or err))
        if not data.get("success", True):
            raise RuntimeError(_err_of(data) or "CLI 拒绝了登录请求")

        d = data["data"]
        qr_b64 = str(d.get("qr_code") or "")
        uri = str(d.get("verification_uri") or "")
        if not qr_b64:
            raise RuntimeError("CLI 返回里没有二维码数据（qr_code 为空）")
        if self._cancel.is_set():
            return
        self._set(
            phase=WAITING, step="等扫码…",
            qr="data:image/png;base64," + _clean_b64(qr_b64),
            uri=uri,
            expires_in=int(d.get("expires_in_s") or 0),
            message="用要加的那个号扫码（别扫错号）；扫完这里会自动继续",
        )

        # ---- 2) 等扫码 ----
        _rc, out, err = self._spawn(["login", "poll-token", "--json"], POLL_TIMEOUT)
        polled = _json_of(out)
        if self._cancel.is_set():
            return
        if polled is not None and not polled.get("success", True):
            raise RuntimeError(_err_of(polled) or "扫码超时或授权被拒绝")
        if polled is None:
            raise RuntimeError("poll-token 没有返回可解析的结果：" + _brief(out or err))

        # ---- 3) 导出 token（明文只落盘，不进页面） ----
        self._set(phase=EXPORTING, step="正在导出 token…", qr="")
        info = CE.export_to(str(token_file))

        # ---- 4) 登记进号池 ----
        self._set(step="正在登记进号池…")
        reg = R.register_account(R.default_accounts_file(), label, token_file)

        verb = "已更新" if reg["updated"] else "已新增"
        self._set(
            phase=SUCCESS, step="",
            message=f"{verb}「{label}」→ {str(token_file).replace(chr(92), '/')}"
                    f"（token {info['length']} 字符，号池共 {reg['total']} 个号）",
            finished_at=time.time(),
        )


# ---------- 小工具 ----------

def _kill(proc: "subprocess.Popen | None") -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def _clean_b64(s: str) -> str:
    """`qr_code` 是裸 base64（实测无 `data:` 前缀）；万一带了就剥掉。"""
    s = s.strip()
    return s.split(",", 1)[1] if s.startswith("data:") and "," in s else s


def _json_of(text: str) -> dict | None:
    """CLI 的 stdout 可能夹日志行 —— 从最后一行能解析的 JSON 里取。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _err_of(obj: dict) -> str:
    e = obj.get("error")
    if isinstance(e, dict):
        return str(e.get("message") or e.get("type") or "")
    return str(e or "")


def _brief(text: str, n: int = 200) -> str:
    t = (text or "").strip().replace("\n", " ")
    return t[:n] + ("…" if len(t) > n else "")
