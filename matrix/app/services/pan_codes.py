# -*- coding: utf-8 -*-
"""★ 从帖子正文里,给**每一条**盘链取它自己的提取码。

## 为什么不能直接用 `extract_pwd(text, url)`(2026-10-19 真号踩到)
`vendor.baidupan_transfer.extract_pwd` 的取法是:
1. 先看 URL 里的 `?pwd=`;
2. 否则**在整段文本里搜第一个**"提取码/密码"。

第 2 条在一帖多链时是错的:一篇知乎文章常挂 5-8 条链,每条各带一个码。
整段搜"第一个"会把**第一条链的码**返给所有链 —— 转存时对方回
"提取码错误",而我们的错误分类会把它读成"链接失效",记成终态 `skipped`,
**这些链就永久废掉了**,还不会重试。

## 判据:只看这条链后面一小段
定位这条链在正文里的位置(用 share id 尾部匹配,容忍正文被截断),
然后只取**紧跟其后**的一小段窗口来搜码,窗口遇到下一条链的域名就截断。
窗口里没有码 → 返回空。**宁可空着,也不猜** —— 猜错比不知道更贵。

## ★ 三种盘型都要能取码(2026-10-24 夜审第 1 轮)
以前 share id 定位只认百度 `/s/1` 开头 —— 夸克(`/s/<任意 id>`)、迅雷
(`/s/<任意 id>`)的分享 id 不恒以 1 开头,于是这两家的正文提取码**永远
取不到**。而夸克分享是**可以设提取码**的(vendor `quark_transfer` 的
`sharepage/token` 收 passcode):库里 339 条夸克链只要带码,转存就必然
stoken 401 报"提取码错误"—— 而我们从来没把码找出来过。现在按
`/s/<id>` 路径末段统一定位,百度行为不变(回归断言锁着)。
"""
from __future__ import annotations

import re

#: 提取码:四位字母数字。中文冒号/英文冒号/空格/等号都见过
_PWD_RE = re.compile(r"(?:提取码|访问码|密码|pwd)[：:\s=]*([0-9A-Za-z]{4})",
                     re.IGNORECASE)
#: URL 内嵌的提取码
_URL_PWD_RE = re.compile(r"[?&]pwd=([0-9A-Za-z]{4})")
#: 下一条链的起点(窗口到这里就停,避免吃掉别人的码)
_NEXT_LINK_RE = re.compile(r"(?:pan\.baidu\.com|pan\.quark\.cn|pan\.xunlei\.com|"
                           r"链接[:：]|https?://)", re.IGNORECASE)

#: 链后面看多少个字符。百度/夸克的码基本紧跟链接;留 60 够用又不容易越界
WINDOW = 60


def code_for_link(text: str, url: str) -> str:
    """取这条链自己的提取码;取不到返回空串(**不猜**)。"""
    text = text or ""
    url = url or ""

    # 1) URL 自带 ?pwd= 最可靠
    m = _URL_PWD_RE.search(url)
    if m:
        return m.group(1)

    if not text:
        return ""

    # 2) 按 share id 尾部定位。正文常被截断成 "s/1_xQpZBQWhd…",
    #    所以只拿尾部 10 个字符去匹配(太少会误命中,太多会匹配不上)
    #    ★ 三种盘型一个形状(2026-10-24 夜审):百度 `/s/1<id>`(id 恒以
    #    1 开头)、夸克/迅雷 `/s/<id>`(id 形状不定)。以前只匹配 `/s/1`
    #    ⇒ 夸克/迅雷的码永远取不到;取路径末段后百度窗口位置不变
    #    (尾部同样落在 id 第 10 字之后,回归断言锁着这条等价性)。
    m = re.search(r"/s/([0-9A-Za-z_\-]+)", url)
    tail = (m.group(1) if m else "")[:10]
    if not tail:
        return ""
    pos = text.find(tail)
    if pos < 0:
        return ""

    window = text[pos + len(tail): pos + len(tail) + WINDOW]
    cut = _NEXT_LINK_RE.search(window)
    if cut:
        window = window[:cut.start()]

    m = _PWD_RE.search(window) or _URL_PWD_RE.search(window)
    return m.group(1) if m else ""


# ★ `codes_for_links`(批量版)2026-10-22 删了:全库零引用,而它的存在
#   会让"取码规则"看起来有两条(`code_for_link` / `codes_for_links`),
#   改一处漏一处。批量在调用点一句推导式就够了 —— 规则只留一份。
