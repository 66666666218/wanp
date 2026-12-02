# -*- coding: utf-8 -*-
"""网盘链接的**单一事实源**(盘链提取 / 提取码 / 盘型判定)。

来源:`D:\\code\\redian\\app\\services\\wechat\\_text.py:157` `_extract_pan_urls`
     + `baidupan_transfer.py:72/84` + `quark_transfer.py:50`

## 改动点(相对上游)
1. 原函数叫 `_extract_pan_urls`(带下划线,私有命名)。本项目它是**跨模块的公共入口**,
   去掉下划线改名 `extract_pan_urls`。**调用点已同步**(见 `tieba_search.py`)。
2. 上游是"从 wechat 子包里 import 两个 transfer 模块" —— 本项目反过来:
   把两个 extract 函数**汇聚到本文件**,其余模块都从这儿取,**避免循环导入**。
3. 新增 `kind_of()`:按域名判盘型。这是本项目 PanBridge 的分发依据,
   上游 `pan_discovery._kind_of` 是私有函数,这里提成公共的。

## ★ 三条不能丢的经验(全是上游踩出来的)
1. **先抽、抽不到再 unquote 重抽**:贴吧正文里的链接常是
   `tiebaclient://…?url=https%3A%2F%2Fpan.baidu.com%2Fs%2F…` 这种**编码过的深链**,
   不反转义一个都抽不出来。
2. **提取码两条路**:URL 里的 `?pwd=` 优先,其次是正文里的"提取码/密码"标记。
3. **只认百度 / 夸克 / 迅雷三家**(本项目范围)。其余盘型一律 `unsupported`。
"""
from __future__ import annotations

import re
import urllib.parse

from .baidupan_transfer import extract_baidu_urls, extract_pwd  # noqa: F401  (对外再导出)
from .quark_transfer import extract_quark_urls  # noqa: F401

__all__ = [
    "extract_pan_urls", "extract_quark_urls", "extract_baidu_urls",
    "extract_pwd", "kind_of", "unquote_deep",
]

#: 迅雷分享链
_XUNLEI_RE = re.compile(r"https?://pan\.xunlei\.com/s/[0-9A-Za-z\-]+")

#: 盘型判定:域名 → 盘型。顺序有意义(先具体后宽泛)
_KIND_RULES: tuple[tuple[str, str], ...] = (
    ("pan.quark.cn", "quark"),
    ("pan.baidu.com", "baidu"),
    ("yun.baidu.com", "baidu"),
    ("pan.xunlei.com", "xunlei"),
)


def unquote_deep(text: str) -> str:
    """反转义一次,失败就原样返回(**不抛** —— 反转义只是"再试一次",不该拖垮整轮)。"""
    try:
        return urllib.parse.unquote(text or "")
    except Exception:  # noqa: BLE001
        return text or ""


def extract_pan_urls(title: str = "", content: str = "") -> list[str]:
    """标题 + 正文里的网盘分享链(**保序去重**)。

    ⚠️ 本函数**不做** unquote —— 那是调用方(如贴吧正文)的事,见 `extract_pan_urls_deep`。
    """
    blob = f"{title or ''} {content or ''}"
    return extract_quark_urls(blob) + extract_baidu_urls(blob)


def extract_pan_urls_deep(title: str = "", content: str = "") -> list[str]:
    """抽链 + **兜底反转义再抽一次**(贴吧正文专用路径)。

    ★ 上游实测:贴吧首楼正文里的链接是 `tiebaclient://` 深链,
    真正的网盘地址藏在查询串里 —— 不 unquote 命中率是 0。
    """
    hits = extract_pan_urls(title, content)
    if hits:
        return hits
    return extract_pan_urls(title, unquote_deep(content))


def kind_of(url: str) -> str:
    """按域名判盘型 → `quark` / `baidu` / `xunlei` / `unsupported`。

    ★ 三家之外的(阿里云盘 / 115 / UC / 蓝奏云…)一律 `unsupported`:
    本项目不扩展盘型,采到就丢弃,**不重试**。
    """
    u = (url or "").strip().lower()
    if not u:
        return "unsupported"
    for host, kind in _KIND_RULES:
        if host in u:
            return kind
    return "unsupported"
