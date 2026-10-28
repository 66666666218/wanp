"""全局常量(避免各模块各写一份, 改一处漏一处)"""
from __future__ import annotations

import re

# 网盘域名: 用于识别正文中的网盘链接。
# 注意用域名片段匹配即可, 网盘短链/落地页形式多变, 精确匹配会漏。
PAN_HOSTS = (
    "pan.quark.cn", "quark.cn", "pan.baidu.com", "yun.baidu.com", "pan.xunlei.com",
    "xunlei.com", "drive.uc.cn", "uc.cn", "123pan.com", "123912.com",
    "caiyun.139.com", "cloud.189.cn", "pan.huawei.com", "lanzou",
    "weiyun.com", "115.com", "aliyundrive.com", "alipan.com",
    "docs.qq.com", "pan.bilibili.com", "tianyi",
)

# 正文链接识别 —— ★ 必须只吃 ASCII URL 字符集(RFC 3986)。
# 旧正则写成 `[^\s"'<>）)】\]]+`, 中文和句号不在排除集里, 于是
# "https://pan.quark.cn/s/abc。下载后建议…" 会被整段吞成一个"URL"。
# 后果不只是识别脏数据: 换链时 replace(这个超长串, 我方链接) 会把链接后面
# **整句话一起删掉**。全量审计时实测 5/32 篇被这条正则吃掉过正文。
URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")
_URL_TAIL = ".,;:!?)]}'\">，。；：！？、）】》"

_URL_CHARS = r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*"


def clean_url(u: str) -> str:
    """去掉链接尾部粘连的标点(句末的句号/右括号等)。"""
    return (u or "").rstrip(_URL_TAIL)


def find_urls(text: str) -> list[str]:
    """抽出所有链接(去重保序)。"""
    out: list[str] = []
    for m in URL_RE.finditer(text or ""):
        u = clean_url(m.group(0))
        if u and u not in out:
            out.append(u)
    return out


# ---------------------------------------------------------------- 网盘链接(宽松)
# ★ 为什么除了 find_urls 还要再来一套:
#   公众号正文里的网盘链接**大多数不带 scheme**。实测这些写法 find_urls 一条都
#   看不见(8 个真实形态里 5 个失效):
#
#       pan.quark.cn/s/abc123 提取码 1234          ← 最常见
#       www.pan.baidu.com/s/1AbCd
#       https：//pan.quark.cn/s/abc                ← 全角冒号
#       ｈｔｔｐｓ://pan.quark.cn/s/abc              ← 全角字母
#       https%3A%2F%2Fpan.quark.cn%2Fs%2Fabc       ← 编码过的跳转
#
#   看不见的后果是双重的: 换链换不掉(别人的链留下来), 审计也查不出(以为干净)。
#   链接是这篇稿唯一的变现入口, 所以这里必须另建一套宽松识别。
#
# 实现技巧: 先把**全角 ASCII 折叠成半角**(1:1 映射, 长度不变 → 匹配位置可以直接
# 映射回原文), 再用宽松正则匹配。这样全角冒号/全角字母不用在正则里逐个列。

_FW_MAP = {chr(0xFF01 + i): chr(0x21 + i) for i in range(94)}   # ！-～ → !-~


def fold_width(s: str) -> str:
    """全角 ASCII → 半角。**1:1 映射, 长度不变**, 所以匹配偏移可直接用于原文。"""
    return (s or "").translate(_FW_MAP)


# 域名按长度倒序, 保证 pan.quark.cn 先于 quark.cn 命中。
# ★ 刻意剔除没有点号的片段(lanzou / tianyi): 它们会把 "lanzou" 这种裸词当成链接,
#   替换时误伤正文。改用真实完整域名补回来 —— 蓝奏云是资源号最常用的盘之一,
#   漏掉它等于整类稿子都查不出别人的链。
_PAN_EXTRA_HOSTS = (
    "lanzou.com", "lanzoux.com", "lanzoui.com", "lanzouo.com", "lanzoup.com",
    "lanzouw.com", "lanzouy.com", "lanzouj.com", "lanzoue.com", "lanzouv.com",
    "cowtransfer.com", "wetransfer.com", "jianguoyun.com", "h5.cloud.189.cn",
)
_PAN_HOST_ALT = "|".join(
    re.escape(h) for h in sorted(
        {h for h in PAN_HOSTS if "." in h} | set(_PAN_EXTRA_HOSTS),
        key=len, reverse=True)
)

PAN_LINK_RE = re.compile(
    # 前缀: 正常 scheme / URL 编码过的 scheme(%3A%2F%2F) / 无 scheme
    r"(?:https?://|https?%3a%2f%2f)?"
    # 子域: 允许 www. 以及 lanzoux 这类"域名片段真身是别的后缀"的写法
    r"(?:[A-Za-z0-9-]+\.)*"
    r"(?:" + _PAN_HOST_ALT + r")" + _URL_CHARS,
    re.I,
)


def find_pan_urls(text: str) -> list[str]:
    """宽松抽取正文里的网盘链接(含无 scheme / 全角写法), 返回**原文片段**。

    刻意比 find_urls 宽 —— 审计场景宁可多报, 也不许漏掉一条别人的链。
    但仍要求片段里含 "."(真域名), 否则 `lanzou`、`tianyi` 这类域名片段会把
    "lanzou" 这种裸词当成链接, 替换时误伤正文。
    """
    out: list[str] = []
    if not text:
        return out
    folded = fold_width(text)
    for m in PAN_LINK_RE.finditer(folded):
        seg = clean_url(m.group(0))
        if len(seg) < 8 or "." not in seg:
            continue
        raw = text[m.start():m.start() + len(seg)]   # 折叠等长 → 偏移可用
        if raw and raw not in out:
            out.append(raw)
    return out


def normalize_pan(u: str) -> str:
    """归一化网盘链接用于**比对**: 补/去 scheme、去 www.、去尾斜杠、统一小写。

    不归一化的话, 同一条链接的几种写法会被判成"别人的":
        https://pan.quark.cn/s/abc   vs   pan.quark.cn/s/abc/   vs   PAN.QUARK.CN/s/abc
    """
    s = fold_width((u or "").strip())
    s = re.sub(r"^https?%3a%2f%2f", "", s, flags=re.I)
    s = re.sub(r"^https?://", "", s, flags=re.I)
    s = re.sub(r"^www\.", "", s, flags=re.I)
    s = s.rstrip("/").rstrip("，。；：！？、）】》")
    return s.lower()


def is_pan_url(u: str) -> bool:
    """这条字符串是不是一个网盘链接(用于过滤 my_pan_urls 里的脏值)。"""
    return bool(find_pan_urls(u or ""))


def pan_identity(u: str) -> str:
    """网盘链接的**身份**: 先抽出行内真正的 URL, 再归一化。

    ★ 为什么不能拿整串去 normalize_pan:
      redian 的 my_pan_urls 实测存成这种带装饰的写法
          "https://pan.baidu.com/s/1d6V2wbaOOV04Kr5lD0lANA (提取码 8888) [百度]"
      整串归一化后是 "pan.baidu.com/s/xxx (提取码 8888) [百度]",
      而正文里回填出来的是裸 URL "pan.baidu.com/s/xxx" —— 两者对不上,
      于是**我自己的链接被判成别人的**: enforce 把裸 URL 换成带装饰的整串,
      下一轮又从整串里抽出裸 URL, 越换越残留, 最后整篇稿被"链接不干净"拒掉
      (实测 #2431 81.9 分的三版全废, token 白烧)。

      提取码/来源标注是要展示给读者的(百度盘没提取码等于废链), 所以保留整串做
      **替换目标**, 只在**比对**时剥掉装饰。
    """
    links = find_pan_urls(u or "")
    return normalize_pan(links[0] if links else u)


# 成稿最小字数: 低于此值视为洗稿失败(LLM 返回了空壳)
MIN_DRAFT_CHARS = 200
