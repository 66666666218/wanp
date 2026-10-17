"""从 Windows 凭据管理器导出腾讯频道 CLI 的 Token。

为什么放在 `src/` 而不是只留在 `tools/`：
    运营台的「扫码登录新号」最后一步也要导出 token，而 **exe 里没有 `tools/`
    目录**（PyInstaller 只打 `src/`）。所以实现必须在 src，`tools/export_token.py`
    退化成薄壳子调用这里 —— 一份实现，两个入口，不会各改各的。

安全口径（沿用原工具的纪律）：
    * **绝不把 token 返回给调用方**，连日志里都不出现明文，只回长度与目标条目名；
    * 落盘格式与 `FileTokenProvider` 兼容（`TOKEN=...`），权限尽量收紧；
    * 只读凭据，不写凭据 —— 登录动作是官方 CLI 做的。
"""

from __future__ import annotations

import ctypes
import os

try:  # 仅 Windows 有 advapi32 / wintypes
    from ctypes import wintypes

    _AVAILABLE = True
except (ImportError, AttributeError):  # pragma: no cover - 非 Windows
    wintypes = None  # type: ignore[assignment]
    _AVAILABLE = False


class CredExportError(RuntimeError):
    """导出失败（没登录 / 凭据为空 / 系统不支持）。"""


#: 凭据条目筛选关键字（小写匹配 TargetName / UserName）
#: 实测条目名为 "qq-cli:token"（用户名 "token"），另有一条 "qq-cli:device-id"
MATCH_KEYWORDS = ("qq-cli", "qqcli", "tencent-channel", "tencent_channel", "channel-cli")

#: 明确排除的非 Token 条目（同一命名空间下的其他凭据）
EXCLUDE_KEYWORDS = ("device-id",)

CRED_TYPE_GENERIC = 1

_ADVAPI32 = None


def _advapi() -> "ctypes.WinDLL":
    global _ADVAPI32
    if _ADVAPI32 is None:
        _ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    return _ADVAPI32


if _AVAILABLE:
    class CREDENTIAL_ATTRIBUTEW(ctypes.Structure):  # noqa: D101
        _fields_ = [
            ("Keyword", wintypes.LPWSTR),
            ("Flags", wintypes.DWORD),
            ("ValueSize", wintypes.DWORD),
            ("Value", ctypes.POINTER(ctypes.c_byte)),
        ]

    class CREDENTIALW(ctypes.Structure):  # noqa: D101
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.POINTER(CREDENTIAL_ATTRIBUTEW)),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]
else:  # pragma: no cover
    CREDENTIAL_ATTRIBUTEW = None  # type: ignore[assignment]
    CREDENTIALW = None  # type: ignore[assignment]


def enumerate_credentials() -> list:
    """列出当前用户的通用凭据。"""
    if not _AVAILABLE:
        raise CredExportError("当前系统不支持 Windows 凭据管理器")
    count = wintypes.DWORD()
    arr = ctypes.POINTER(ctypes.POINTER(CREDENTIALW))()
    ok = _advapi().CredEnumerateW(None, 0, ctypes.byref(count), ctypes.byref(arr))
    if not ok:
        err = ctypes.get_last_error()
        raise CredExportError(f"CredEnumerateW 失败（错误码 {err}）")
    return [arr[i].contents for i in range(count.value)]


def pick(creds: list):
    """挑出腾讯频道 CLI 的 Token 条目。"""
    for c in creds:
        hay = f"{c.TargetName or ''} {c.UserName or ''}".lower()
        if any(k in hay for k in EXCLUDE_KEYWORDS):
            continue
        if any(k in hay for k in MATCH_KEYWORDS):
            return c
    return None


def blob_text(cred) -> str:
    """读取凭据内容（不打印）。"""
    size = cred.CredentialBlobSize
    if not size:
        return ""
    raw = ctypes.string_at(cred.CredentialBlob, size)
    for enc in ("utf-8", "utf-16-le", "latin-1"):
        try:
            text = raw.decode(enc).strip("\x00").strip()
            if text:
                return text
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace").strip()


def write_token(path: str, token: str) -> None:
    """写到本地文件（格式兼容 `FileTokenProvider`）。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# 由运营台 / tools/export_token.py 导出 —— 请勿提交进仓库\n")
        fh.write(f"TOKEN={token}\n")
    try:  # 尽量收紧权限（Windows 上为 no-op 也无妨）
        os.chmod(path, 0o600)
    except OSError:
        pass


def export_to(path: str) -> dict:
    """把当前凭据里的 token 写到 `path`。

    Returns:
        `{"target": 条目名, "length": 字符数, "path": 落盘路径}` —— **不含明文**。

    Raises:
        CredExportError: 没登录 / 条目为空 / 系统不支持。
    """
    creds = enumerate_credentials()
    cred = pick(creds)
    if cred is None:
        raise CredExportError(
            "未找到腾讯频道 CLI 的凭据条目。请先扫码登录"
            "（tencent-channel-cli login --json）")
    token = blob_text(cred)
    if not token:
        raise CredExportError(f"凭据 {cred.TargetName!r} 内容为空")
    write_token(path, token)
    return {"target": cred.TargetName, "length": len(token), "path": str(path)}
