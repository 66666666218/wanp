# -*- coding: utf-8 -*-
"""小型 PC 安装包：运行时从本站下载完整包，再按桌面软件方式安装。

为什么这样做：
- 完整包 520MB，直传到服务器太慢；
- 客户从本站下载 520MB 很快，安装体验仍是「双击 exe → 自动装好」。

打包产物：dist/matrix-setup.exe（约 10MB）
"""
from __future__ import annotations

import os
import tempfile
import urllib.request
from pathlib import Path

import portable_installer as pi

DEFAULT_URL = "https://wanp.tian1she.xyz/dl/matrix"
_orig_install = pi.install
_downloaded: Path | None = None


def download(log=print) -> Path:
    global _downloaded
    if _downloaded is not None and _downloaded.exists():
        return _downloaded
    url = os.environ.get("MATRIX_DOWNLOAD_URL", DEFAULT_URL)
    tmp = Path(tempfile.gettempdir()) / "matrix-full-download.zip"
    log(f"正在从本站下载安装包（约 520MB）：{url}")
    req = urllib.request.Request(url, headers={"User-Agent": "MatrixSetup/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, \
                open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            last = -1
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if total:
                    pct = done * 100 // total
                    if pct // 10 > last:
                        last = pct // 10
                        log(f"下载进度：{pct}%")
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise OSError(f"下载安装包失败：{exc}（检查网络后重试）") from exc
    min_size = int(os.environ.get("MATRIX_MIN_SIZE", str(50 * 1024 * 1024)))
    if tmp.stat().st_size < min_size:
        tmp.unlink(missing_ok=True)
        raise OSError("下载到的文件太小，可能不是完整安装包，请重试")
    log("下载完成")
    _downloaded = tmp
    return tmp


def _payload_from_web() -> Path:
    if _downloaded is None or not _downloaded.exists():
        raise OSError("安装包尚未下载完成")
    return _downloaded


def install_from_web(log=print):
    download(log=log)
    pi.payload_zip = _payload_from_web
    try:
        return _orig_install(log=log)
    finally:
        if _downloaded is not None:
            try:
                _downloaded.unlink(missing_ok=True)
            except OSError:
                pass


# 让原版 GUI/静默流程调用我们的安装函数
pi.install = install_from_web


def main() -> int:
    return pi.main()


if __name__ == "__main__":
    raise SystemExit(main())
