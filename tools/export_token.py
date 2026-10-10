# -*- coding: utf-8 -*-
"""从 Windows 凭据管理器导出腾讯频道 CLI 的 Token 到本地文件。

【由使用者本人运行，不是由 AI 代跑】
本脚本只做一件事：把 tencent-channel-cli 登录后写入凭据管理器的 Token，
导出为 qqdrive 可读的本地文件。**不会打印 Token 明文**，也不会上传任何数据。

用法（Windows，任意终端）：
    python tools/export_token.py

可选参数：
    --out PATH     导出路径，默认 ~/.qqdrive/token
    --list-only    只列出凭据条目的【名称】，不读取任何密钥内容

安全说明：
    * Token 等同账号权限，请勿提交进仓库、勿粘贴到聊天窗口。
    * 导出文件默认放在用户目录下，不在 git 仓库内。
    * 用完可以随时删除该文件；Token 失效后重新执行 CLI 登录再导出即可。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys
from ctypes import wintypes

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

# 凭据条目筛选关键字（小写匹配 TargetName / UserName）
# 实测条目名为 "qq-cli:token"（用户名 "token"），另有一条 "qq-cli:device-id"
MATCH_KEYWORDS = ("qq-cli", "qqcli", "tencent-channel", "tencent_channel", "channel-cli")

#: 明确排除的非 Token 条目（同一命名空间下的其他凭据）
EXCLUDE_KEYWORDS = ("device-id",)

CRED_TYPE_GENERIC = 1


class CREDENTIAL_ATTRIBUTEW(ctypes.Structure):
    _fields_ = [
        ("Keyword", wintypes.LPWSTR),
        ("Flags", wintypes.DWORD),
        ("ValueSize", wintypes.DWORD),
        ("Value", ctypes.POINTER(ctypes.c_byte)),
    ]


class CREDENTIALW(ctypes.Structure):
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


def enumerate_credentials() -> list[CREDENTIALW]:
    """列出当前用户的通用凭据。"""
    count = wintypes.DWORD()
    arr = ctypes.POINTER(ctypes.POINTER(CREDENTIALW))()
    ok = advapi32.CredEnumerateW(None, 0, ctypes.byref(count), ctypes.byref(arr))
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, f"CredEnumerateW 失败（错误码 {err}）")
    return [arr[i].contents for i in range(count.value)]


def pick(creds: list[CREDENTIALW]) -> CREDENTIALW | None:
    """挑出腾讯频道 CLI 的 Token 条目。"""
    for c in creds:
        hay = f"{c.TargetName or ''} {c.UserName or ''}".lower()
        if any(k in hay for k in EXCLUDE_KEYWORDS):
            continue
        if any(k in hay for k in MATCH_KEYWORDS):
            return c
    return None


def blob_text(cred: CREDENTIALW) -> str:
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
    """写到本地文件（格式兼容 qqdrive 的 FileTokenProvider）。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# 由 tools/export_token.py 导出 —— 请勿提交进仓库\n")
        fh.write(f"TOKEN={token}\n")
    try:  # 尽量收紧权限（Windows 上为 no-op 也无妨）
        os.chmod(path, 0o600)
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="导出腾讯频道 CLI 的 Token 到本地文件")
    ap.add_argument("--out", default=os.path.expanduser("~/.qqdrive/token"))
    ap.add_argument("--list-only", action="store_true", help="只列出凭据名称，不读取内容")
    ap.add_argument("--all", action="store_true",
                    help="配合 --list-only：列出全部条目（默认只列匹配项）")
    args = ap.parse_args()

    try:
        creds = enumerate_credentials()
    except OSError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        return 1

    print(f"[信息] 凭据管理器中共有 {len(creds)} 条通用凭据")

    if args.list_only:
        # 默认只展示疑似相关的条目，避免把无关凭据刷屏
        shown = creds if args.all else [c for c in creds if pick([c])]
        if not shown:
            print("[信息] 未匹配到腾讯频道 CLI 的条目；可用 --all 查看全部名称")
        for c in shown:
            print(f"  - 名称: {c.TargetName!r}   用户名: {c.UserName!r}")
        return 0

    cred = pick(creds)
    if cred is None:
        print("[失败] 未找到腾讯频道 CLI 的凭据条目。", file=sys.stderr)
        print("       请先执行: tencent-channel-cli login --json", file=sys.stderr)
        print("       再用 --list-only 查看现有条目名称，必要时调整 MATCH_KEYWORDS。",
              file=sys.stderr)
        return 2

    token = blob_text(cred)
    if not token:
        print(f"[失败] 凭据 {cred.TargetName!r} 内容为空", file=sys.stderr)
        return 3

    write_token(args.out, token)

    # 只回显元信息，绝不打印 Token 本身
    print(f"[成功] 已从凭据 {cred.TargetName!r} 导出")
    print(f"       长度: {len(token)} 字符")
    print(f"       保存至: {args.out}")
    print()
    print("接下来：")
    print("   python -m qqdrive probe --json      # 用纯协议通道自检")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
