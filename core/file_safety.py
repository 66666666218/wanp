"""文件路径安全：只允许读写指定根目录内的文件。

用途：
- 预览/下载接口的 html_path/md_path 来自数据库，不能盲信；
- 正文图片支持本地路径，但绝不能读 `C:\\Windows\\...` 之类任意文件。
"""
from __future__ import annotations

from pathlib import Path


class UnsafePath(ValueError):
    """路径越界或不是普通文件。"""


def safe_file(path_value: str | Path, root: str | Path) -> Path:
    """把 path_value 解析成绝对路径，并确认它在 root 目录之内。

    相对路径按当前工作目录解析（与项目原有 `Path(html_path)` 行为一致）。
    """
    if not path_value:
        raise UnsafePath("路径为空")
    p = Path(path_value)
    if not p.is_absolute():
        p = Path.cwd() / p
    try:
        rp = p.resolve(strict=False)
        rootp = Path(root).resolve(strict=False)
    except OSError as exc:
        raise UnsafePath(f"路径无法解析: {exc}") from exc
    try:
        rp.relative_to(rootp)
    except ValueError as exc:
        raise UnsafePath(f"路径不在允许目录内: {rp}") from exc
    if not rp.is_file():
        raise UnsafePath(f"文件不存在: {rp}")
    return rp
