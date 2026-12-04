# -*- coding: utf-8 -*-
"""★ 我方分享链的**内容体检**(2026-10-20)—— 打得开 ≠ 装的对。

## 它补上哪道缺口
`pan_bridge.verify` 只回答"这条链还打得开吗"(HEAD / stoken)。但
**redian 2026-10-16 出过一次真事故**:别人的原链内容是对的
(`602ff5fc5865` 里就是「三千年等一口将军气(更至77集)」),而
**我们转存后新建的分享里却是另一个资源(中医古籍)**;那条链被当 `our_url`
用了 **69 次**,还经"回库复用"扩散到 **68 个不同标题** ⇒
**客户点开会拿到完全不相干的东西**。

发错内容的链比死链更伤:死链人点一次就走,错链让人看完发现不对,
连带着不信任我们发的**每一条**。所以这道闸必须在**发帖前**过。

## 两道判据必须分开报(抄 redian,合在一起就分不清怎么修)
| 判定 | 含义 | 发帖门禁怎么办 |
|---|---|---|
| `对齐` | 我方链里装的就是原来那个东西 | 放行 |
| `货不对版` | 顶层名字一条都对不上 | **拦**,并提示去重转/重转 |
| `空分享` | 链打得开但里面没有条目 | **拦**(点开也是空的) |
| `打不开` | 探活就没过 | 交给 `verify` 的活体验判 |
| `判不了` | 原分享已失效/清单读不到 | **放行**(不许拿"不知道"拦人) |

## 锚点:为什么拿**原分享的顶层名**对比,而不是登记时的样本
`PanShare.sample` 记的是判重时**递归**拿到的第一个文件名 —— 对百度来说,
那常常是**子目录里**的文件(`2025考研英语/01.mp4`),而我方分享的顶层是
`2025考研英语` 本身。拿两者比会把**明明对得上**的判成货不对版
(redian 第一版就栽在这:"对齐 0/15",而肉眼一看大半是对的)。
原分享的顶层名 vs 我方分享的顶层名 —— 两边同一层,才有的比。
原分享读不到(已失效)时**不猜**:退回 `判不了`,放行。

## ⚠️ 判据是启发式的,别装成权威
每条非"对齐"的结论都带**分享里真实的名字**出来给人复核;
宁可多留几条"待人工看",也不把"对得上"的判死(代价不对称)。
"""
from __future__ import annotations

from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 这些字符 `isalnum()` 为真(CJK 里算"字母"),但在资源名里就是**分隔符** ——
#: 实测分享名写成 `S_死丨刑丨将丨至丨2026丨率丨FLAC`,`丨` 把"死刑将至"逐字切开。
_SEP_CHARS = "丨|·•・、,，。;；:：~≈ "

#: 括号本身剥掉、**内容保留** —— 实测 `乔迁之喜【邀请函】高清电子版`
#: 对上分享名 `乔迁邀请函`:括号里那两个字正是资源名本身。
_BRACKETS = "【】[]（）(){}《》<>「」『』"


def _loose(s: str) -> str:
    """只去标点/空白/emoji,保留其余(含括号里的字)。"""
    return "".join(ch for ch in str(s or "").lower()
                   if ch.isalnum() and ch not in _SEP_CHARS)


def _variants(s: str) -> set[str]:
    """一条名字的两种归一化:去分隔符 / 再去一层括号。

    两种都要:实测 `1000套+优质PPT模版（免费下载/可修改）` 对
    `2025年1000套优质PPT模板` —— 只去分隔符时括号内容干扰字集比例。
    """
    out: set[str] = set()
    base = _loose(s)
    if base:
        out.add(base)
    nobrk = _loose("".join(ch for ch in str(s or "") if ch not in _BRACKETS))
    if nobrk:
        out.add(nobrk)
    return out


def _lcs(a: str, b: str) -> int:
    """最长公共**子串**长度(不是子序列)—— 名字加装饰后仍会留下连续的真名。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def aligned(a: str, b: str) -> bool:
    """这两条名字说的是**同一个资源**吗(容得下 emoji/分隔符/年份/简繁差异)。

    三条**并列**判据,满足一条即算对得上(抄 redian 2026-10-16 实测校准):
      ① 归一化后**互含**;
      ② **最长公共子串 ≥ 4 字**(名字被 `丨` 切开时仍能留下连续的一段);
      ③ **字集互包**:一边的字 ≥70% 出现在另一边(**或**反过来 ≥80%)。
         两个方向都要 —— 资源名与标题**谁是"长"的那一边不固定**。
    ⚠️ 字集判据带**长度下限**(≥4 字):否则 `合集`/`资源` 这种短词会乱命中。
    ⚠️ **判错的代价不对称**:把"对得上"判成"货不对版"只是多一条待人工看的行;
       反过来会让人**以为链是好的**。所以宁严不宽,且每条结论都带原文。
    """
    for t in _variants(a):
        for n in _variants(b):
            if not t or not n:
                continue
            if t in n or n in t:
                return True
            if _lcs(t, n) >= 4:
                return True
            st, sn = set(t), set(n)
            if len(st) >= 4 and len(st & sn) / len(st) >= 0.7:
                return True
            if len(sn) >= 4 and len(st & sn) / len(sn) >= 0.8:
                return True
    return False


def probe_share(kind: str, url: str, pwd: str = "",
                st: Settings | None = None) -> dict:
    """列一条分享的**顶层**条目(只读)。→ `{"ok","names","reason"}`。

    ★ 只读顶层,不递归:这道闸问的是"我方链的第一层装的是不是原来那个东西",
      递归会把子目录里的文件也拿出来当证据,反而对不上(见模块 docstring)。
    ★ 拿不到就 `ok=False` + 原因:**不许**把"读不到"当成"空的"。
    """
    st = st or get_settings()
    # ★ cookie 走账号池(2026-10-25):只读探我方分享的顶层,不挑账号
    from app.services.pan_accounts import primary_cookie

    if kind == "baidu":
        ck = (primary_cookie("baidu", st) or "").strip()
        if not ck:
            return {"ok": False, "names": [],
                    "reason": "没有可用的百度 cookie(账号池和 .env 都空着)"}
        from vendor.baidupan_transfer import BaiduPanClient

        try:
            raw = BaiduPanClient(ck).list_share_files(url, password=(pwd or ""))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "names": [],
                    "reason": f"{type(exc).__name__}: {exc}"[:160]}
        names = [str(x.get("server_filename") or "").strip() for x in (raw or [])]
    elif kind == "quark":
        ck = (primary_cookie("quark", st) or "").strip()
        if not ck:
            return {"ok": False, "names": [],
                    "reason": "没有可用的夸克 cookie(账号池和 .env 都空着)"}
        from vendor.quark_transfer import QuarkTransfer

        c = QuarkTransfer(ck)
        try:
            # ⚠️ 走私有方法而不是公开的 `list_share_files(share_url)`:
            #    公开门面只从 **URL** 里取提取码,而我们自己建的夸克链
            #    (`pan.our_url`)常常不带 `?pwd=` —— 不带就过不了 stoken。
            #    `vendor/` 禁改 ⇒ 不能在 vendor 加带 pwd 的公开门面,
            #    只能在 app 侧调(`pan_bridge.verify` 已有同一先例)。
            share_id, url_pwd = c._parse_share(url)
            stoken = c._get_stoken(share_id, url_pwd or (pwd or ""))
            raw = c._list_share_files(share_id, stoken)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "names": [],
                    "reason": f"{type(exc).__name__}: {exc}"[:160]}
        names = [str(x.get("file_name") or "").strip() for x in (raw or [])]
    else:
        return {"ok": False, "names": [], "reason": f"{kind} 探活未接入"}
    return {"ok": True, "names": [n for n in names if n], "reason": ""}


def content_verdict(pan, st: Settings | None = None) -> tuple[str, str]:
    """我方链里装的**还是原来那个东西**吗 → `(判定, 说明)`。

    判定 ∈ {对齐, 货不对版, 空分享, 打不开, 判不了}(见模块 docstring 的表)。
    """
    from vendor.pan_urls import kind_of

    st = st or get_settings()
    k = pan.kind or kind_of(pan.our_url or pan.origin_url)
    mine = probe_share(k, pan.our_url, pan.pwd, st)
    if not mine.get("ok"):
        # 我方链读不到:可能是链死了,也可能是接口抖。
        # 活不活由 verify 的 HEAD/stoken 判,这里**不重复判**也不抢结论。
        return "判不了", mine.get("reason") or "我方分享读不到"
    names = mine["names"]
    if not names:
        return "空分享", "我方分享里没有顶层条目(点开也是空的)"

    # 锚点:原分享的顶层名。读不到 ⇒ 判不了(**放行**,不猜)。
    origin = probe_share(k, pan.origin_url, getattr(pan, "src_pwd", "") or "", st)
    if not origin.get("ok"):
        return "判不了", (f"原分享读不到({(origin.get('reason') or '')[:60]}),"
                          f"无从对比 —— 放行")
    anchors = [n for n in origin["names"] if n]
    if not anchors:
        return "判不了", "原分享顶层也是空的,没有可对比的名字"

    hits = [n for n in names if any(aligned(n, a) for a in anchors)]
    if hits:
        return "对齐", f"我方:{hits[0][:40]} ↔ 原:{anchors[0][:40]}"
    return ("货不对版",
            f"我方:{names[0][:30]} | 原:{anchors[0][:24]}(一条名字都对不上)")
