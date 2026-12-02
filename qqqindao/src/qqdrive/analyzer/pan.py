"""网盘标识与口令识别。

对齐 PanSou 的 cloud_types 命名，便于将来直接对接其链接检测接口。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: 网盘类型 → 域名/路径特征正则
PAN_URL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("quark", re.compile(r"pan\.quark\.cn/s/[0-9a-zA-Z]+", re.I)),
    ("baidu", re.compile(r"pan\.baidu\.com/s/[0-9a-zA-Z_\-]+", re.I)),
    ("aliyun", re.compile(r"(?:aliyundrive|alipan)\.com/s/[0-9a-zA-Z]+", re.I)),
    ("115", re.compile(r"(?:115|115cdn|anxia)\.com/s/[0-9a-zA-Z]+", re.I)),
    ("123", re.compile(r"123(?:pan|684|865|912)\.com/s/[0-9a-zA-Z\-]+", re.I)),
    ("tianyi", re.compile(r"cloud\.189\.cn/t/[0-9a-zA-Z]+", re.I)),
    ("uc", re.compile(r"drive\.uc\.cn/s/[0-9a-zA-Z]+", re.I)),
    ("xunlei", re.compile(r"pan\.xunlei\.com/s/[0-9a-zA-Z]+", re.I)),
    ("pikpak", re.compile(r"(?:mypikpak\.com|pikpak)", re.I)),
    ("magnet", re.compile(r"magnet:\?xt=urn:btih:[0-9a-zA-Z]+", re.I)),
    ("ed2k", re.compile(r"ed2k://\|file\|[^\|]+\|\d+\|[0-9a-fA-F]{32}\|", re.I)),
)

#: 频道自有分享短链（非网盘资源）
QQ_SHARE_RE = re.compile(r"pd\.qq\.com/s/[0-9a-zA-Z]+", re.I)

#: 网盘口令：/~xxxxxxxx~/ 或 /~xxxxxxxx~:/
#: 实测样本：/~4e553bMP5e~:/  /~c3a03bMO8c~:/  /~117e3bMxGm~:/
TOKEN_RE = re.compile(r"/~([0-9a-zA-Z]{6,16})~:?/")

#: 提取码
PASSWORD_RE = re.compile(r"(?:提取码|密码|访问码|pwd)\s*[:：=]?\s*([0-9a-zA-Z]{4,8})", re.I)

#: 通用 URL
URL_RE = re.compile(r"https?://[^\s，,。）)】\]<>\"']+")

#: 裸 URL（正文里直接出现的 http，非 markdown 内联语法的一部分）
INLINE_LINK_RE = re.compile(r"\[(?P<text>[^\]\n]{1,60})\]\((?P<url>[^)\n]{1,300})\)")


@dataclass(frozen=True, slots=True)
class PanHit:
    """一条网盘资源线索。"""

    pan_type: str
    value: str            # URL 或口令
    kind: str             # "url" | "token"
    password: str | None = None


def find_pan_urls(text: str) -> list[PanHit]:
    """从文本中抽取明文网盘链接。"""
    hits: list[PanHit] = []
    for pan_type, pattern in PAN_URL_PATTERNS:
        for m in pattern.finditer(text):
            hits.append(PanHit(pan_type=pan_type, value=m.group(0), kind="url"))
    return hits


def find_tokens(text: str) -> list[PanHit]:
    """抽取网盘口令 `/~xxx~/`。

    口令的实际网盘归属无法从格式判断（夸克/百度都用这种形态），
    因此 pan_type 标为 "unknown_token"，由上游按频道画像推断。
    """
    return [PanHit(pan_type="unknown_token", value=m.group(0), kind="token")
            for m in TOKEN_RE.finditer(text)]


def find_password(text: str) -> str | None:
    """抽取提取码。"""
    m = PASSWORD_RE.search(text)
    return m.group(1) if m else None


def find_qq_share(text: str) -> list[str]:
    """抽取频道自有分享短链（非资源，用于溯源）。"""
    return [m.group(0) for m in QQ_SHARE_RE.finditer(text)]


def pan_label(pan_type: str) -> str:
    """网盘类型的中文名。"""
    return {
        "quark": "夸克网盘", "baidu": "百度网盘", "aliyun": "阿里云盘",
        "115": "115网盘", "123": "123网盘", "tianyi": "天翼云盘",
        "uc": "UC网盘", "xunlei": "迅雷网盘", "pikpak": "PikPak",
        "magnet": "磁力链接", "ed2k": "电驴链接",
        "unknown_token": "未知口令",
    }.get(pan_type, pan_type)
