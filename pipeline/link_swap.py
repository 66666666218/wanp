"""网盘链接替换: 原文盘链 → 我方盘链

设计要点:
1. **占位符优先** —— 洗稿前先把正文里的真实链接换成 [[LINK:0]] 之类的占位符,
   避免 LLM 篡改/丢失链接; 洗稿完成后再回填真实链接。
2. **残留检测** —— 替换后若正文仍出现其他网盘链接, 一律标记出来, 并在出稿前
   强制归一(enforce)成我方链接; 换不掉就没有稿子。
3. 映射来自 redian 的 `pan_urls` ↔ `my_pan_urls`(按行序一一对应)。
4. **识别用宽松匹配** —— 见 core.constants.find_pan_urls。公众号正文里的网盘链接
   大多数不带 scheme("pan.quark.cn/s/xxx 提取码 1234"), 严格 URL 正则会整类漏掉:
   漏掉不只是"少换一条", 而是把别人的链原样发出去。
"""
from __future__ import annotations

import re

from dataclasses import dataclass, field

from core.constants import (PAN_LINK_RE, clean_url, find_pan_urls,
                            fold_width, is_pan_url, normalize_pan,
                            pan_identity, PAN_HOSTS)

_PLACEHOLDER = "[[LINK:%d]]"


@dataclass
class SwapResult:
    text: str
    html: str = ""
    mapping: dict[str, str] = field(default_factory=dict)   # 原链 → 我方链
    replaced: int = 0
    leftover: list[str] = field(default_factory=list)       # 替换后仍残留的他人链接(必须处理)
    notes: list[str] = field(default_factory=list)          # 已被兜底替换的未登记链接(供核对)
    placeholders: dict[str, str] = field(default_factory=dict)  # 占位符 → 我方链

    @property
    def ok(self) -> bool:
        return self.replaced > 0 and not self.leftover


def build_mapping(pan_urls: list[str], my_pan_urls: list[str]) -> dict[str, str]:
    """按行序配对; 数量不等时按索引能配多少配多少。

    ★ my_pan_urls 里可能是**非链接的报错文本**(redian 实测有 23 条存的是
      "⚠️源分享已被封(41031),未转存")。用它当替换目标会把别人的链接换成一段
      报错文字 —— 稿子直接废掉。所以这里必须是链接才配对。
    """
    mapping: dict[str, str] = {}
    for i, src in enumerate(pan_urls):
        if i < len(my_pan_urls) and is_pan_url(my_pan_urls[i]):
            mapping[src.strip()] = my_pan_urls[i].strip()
    return mapping


def _is_pan_link(u: str) -> bool:
    return any(h in u for h in PAN_HOSTS)


def mine_links(my_pan_urls: list[str] | None) -> list[str]:
    """从 redian 的 my_pan_urls 里挑出**真正能用的**我方链接。

    过滤掉报错文本("⚠️源分享已被封")和空值 —— 它们 truthy 但不指向任何资源。
    决策层靠 `not cd.my_pan_urls` 判断"没有我方链接", 所以上游已按这个口径洗过;
    这里再兜一次, 防止别的调用方直接把脏值传进来。
    """
    return [u.strip() for u in (my_pan_urls or []) if is_pan_url(u)]


def mine_norm_set(mine: list[str] | None) -> set[str]:
    # ★ 用 pan_identity 而不是 normalize_pan: my_pan_urls 常带 "(提取码 8888) [百度]"
    #   这类装饰, 整串归一化会和正文里的裸 URL 对不上, 我方链接被误判成别人的。
    return {pan_identity(u) for u in (mine or []) if u and u.strip()}


def is_ours(u: str, mine: list[str] | None) -> bool:
    """这条链接是不是我方的(归一化后比对, 容忍 scheme/大小写/尾斜杠差异)。"""
    return pan_identity(u) in mine_norm_set(mine)


def swap(
    text: str,
    html: str = "",
    pan_urls: list[str] | None = None,
    my_pan_urls: list[str] | None = None,
    use_placeholder: bool = False,
) -> SwapResult:
    """执行替换。

    use_placeholder=True 时, 正文里的我方链接先写成 [[LINK:n]] 供 LLM 使用,
    之后调用 `restore_placeholders` 回填。
    """
    mine = mine_links(my_pan_urls)
    mapping = build_mapping(pan_urls or [], mine)
    res = SwapResult(text=text, html=html, mapping=mapping)

    # 1) 已知原链 → 我方链
    for i, (src, dst) in enumerate(mapping.items()):
        if src and (src in text or (html and src in html)):
            ph = _PLACEHOLDER % i
            final = ph if use_placeholder else dst
            res.placeholders[ph] = dst
            res.text = text.replace(src, final)
            if html:
                res.html = html.replace(src, final)
            text = res.text
            html = res.html
            res.replaced += 1

    # 2) 兜底: 正文里出现、但不在映射表中的盘链(落地页短链 / 无 scheme 写法 /
    #    原文里有但我方只登记了一条的情况), 直接换成我方链接
    found: list[str] = []
    for blob in (res.text, res.html or ""):
        found += find_pan_urls(blob)
    unknown = [u for u in dict.fromkeys(found) if not is_ours(u, mine)]
    # ★ 这里不能要求 mapping 非空: redian 存在"有 pan_urls、my_pan_urls 只转存了一部分"
    #   甚至"my_pan_urls 有值但 pan_urls 为空"的数据。早先的 `if unknown and mapping`
    #   会让这些稿子**把别人的网盘链接原样发出去**——既是变现泄漏, 也在给别人引流。
    mine_pool = list(mapping.values()) or mine
    if unknown and mine_pool:
        first_mine = mine_pool[0]
        ph0 = _PLACEHOLDER % 0
        res.placeholders.setdefault(ph0, first_mine)
        for u in unknown:
            if u not in res.text and u not in res.html:
                continue                                   # 已被上一轮换掉
            res.text = res.text.replace(u, ph0 if use_placeholder else first_mine)
            if res.html:
                res.html = res.html.replace(u, ph0 if use_placeholder else first_mine)
            res.replaced += 1
        # 这些是"正文里出现、但 redian 没登记的盘链", 已被替换成我方链,
        # 记进 notes 供人工核对(不是 leftover —— leftover 指替换后仍残留的他人链)
        res.notes.extend(unknown[:5])

    # 3) 残留检测: 替换完成后仍存在的他人链
    # ★ 必须无条件执行。旧实现把它挂在 `if not use_placeholder` 下, 而流水线**始终**
    #   用占位符模式, 等于残留检测从来没跑过。
    res.leftover.extend([u for u in find_pan_urls(res.text) if not is_ours(u, mine)])

    return res


def find_pan_links(text: str) -> list[str]:
    """抽出正文里所有网盘链接(去重保序)。宽松匹配, 含无 scheme 写法。"""
    return find_pan_urls(text)


def audit(text: str, mine: list[str] | None = None) -> list[str]:
    """出稿/投放前最后一道闸: 正文里不该出现**不是我方**的网盘链接。

    换链阶段已经替换过一次, 但 LLM 可能编出新链接、或某些形态漏网。
    链接是这篇稿唯一的变现入口, 发出去一个别人的链就是白白给别人引流。
    返回疑似他人的盘链列表(空 = 干净)。
    """
    return [u for u in find_pan_urls(text) if not is_ours(u, mine)]


def enforce(text: str, mine: list[str] | None) -> tuple[str, int, list[str]]:
    """把我方以外的网盘链接**就地换成我方链接**, 返回 (新文本, 换了几处, 换不掉的)。

    为什么是"换"而不是"报错":
      链接没换干净是数据问题, 不是稿子写坏了。这时候让用户看到"投放失败"、稿子作废、
      token 白花, 是最差的结果。能在出稿阶段自动归一, 就不该留到投放时才炸。
      只有在**一条我方链接都没有**时才无解 —— 那种情况必须判失败, 因为发出去就是
      给别人引流。

    保留最后一次校验的意义: 换完仍残留(理论上不该发生)才算真的失败。
    """
    links = mine_links(mine)
    if not links:
        return text, 0, find_pan_urls(text)
    target = links[0]
    n = 0
    out = text or ""
    for u in find_pan_urls(out):
        if is_ours(u, links):
            continue
        # 反复出现也要全换掉, 不只是第一次
        times = out.count(u)
        out = out.replace(u, target)
        n += times
    return out, n, [u for u in find_pan_urls(out) if not is_ours(u, links)]


def restore_placeholders(text: str, placeholders: dict[str, str]) -> str:
    for ph, real in placeholders.items():
        text = text.replace(ph, real)
    # LLM 可能把占位符写成 [[LINK: 0]] / 【LINK:0】等变体, 容错处理
    import re

    for m in re.finditer(r"\[?\[?\s*LINK\s*[:：]\s*(\d+)\s*\]?\]?", text):
        idx = int(m.group(1))
        key = _PLACEHOLDER % idx
        if key in placeholders:
            text = text.replace(m.group(0), placeholders[key])

    # ★ 兜底: 模型完全可能编出 `[[LINK:5]]` 这种不存在的序号。上面只回填已知序号,
    #   编出来的会**原样留在正文里发出去**——读者看到 "[[LINK:5]]", 而且这条稿子
    #   的变现入口也没了。所以剩下的一律指向第一个可用链接, 一个都没有就删掉标记。
    import re as _re

    leftovers = list(_re.finditer(r"\[\[?\s*LINK\s*[:：]\s*\d+\s*\]?\]?", text))
    if leftovers:
        fallback = next((v for v in placeholders.values() if v), "")
        for m in reversed(leftovers):
            text = text[:m.start()] + fallback + text[m.end():]
    return text


# ---------------------------------------------------------------- 标签校正/去重
# 实测问题（2026-10-27 成稿复盘）：
#   原文有两个盘（夸克 + 迅雷），redian 只给了我们一条链接。换链时两条都换成了
#   同一条夸克链接，但**标签文本还是原来的**，读者看到
#       「夸克网盘：https://pan.quark.cn/s/xxx」
#       「迅雷网盘：https://pan.quark.cn/s/xxx」
#   两个盘名指向同一个地址 —— 既误导读者，也显得稿子是机器拼的。
# 这里在回填/归一之后做最后一次修正：按真实域名改盘名，同一条链接只留一处。

_PAN_BRANDS = (
    ("drive.uc.cn", "UC"), ("uc.cn", "UC"),
    ("pan.quark.cn", "夸克"), ("quark.cn", "夸克"),
    ("pan.baidu.com", "百度"), ("yun.baidu.com", "百度"),
    ("pan.xunlei.com", "迅雷"), ("xunlei.com", "迅雷"),
    ("aliyundrive.com", "阿里云"), ("alipan.com", "阿里云"),
    ("123pan.com", "123"), ("123912.com", "123"),
    ("lanzou", "蓝奏"), ("cloud.189.cn", "天翼"), ("h5.cloud.189.cn", "天翼"),
    ("caiyun.139", "移动"), ("weiyun.com", "微云"), ("115.com", "115"),
    ("pan.huawei.com", "华为"), ("pan.bilibili.com", "B站"),
)
_LABEL_BEFORE_RE = re.compile(
    r"(?P<full>(?P<label>夸克|百度|迅雷|阿里云盘|阿里云|阿里|123|蓝奏|UC|天翼|移动|联通|电信|华为|B站)"
    r"\s*(?:网盘|云盘|盘)?\s*(?:下载|获取|地址|链接)?)\s*[:：]?\s*$", re.I)
_LABEL_BRANDS = {"阿里云盘": "阿里云", "阿里云": "阿里云", "阿里": "阿里云"}
#: 盘名改正后统一写成这种标准标签（"阿里云盘"不能写成"阿里云网盘"）
_LABEL_CANON = {
    "夸克": "夸克网盘", "百度": "百度网盘", "迅雷": "迅雷网盘",
    "阿里云": "阿里云盘", "123": "123云盘", "蓝奏": "蓝奏云",
    "UC": "UC网盘", "天翼": "天翼云盘", "移动": "移动云盘",
    "联通": "联通云盘", "电信": "电信云盘", "华为": "华为云盘",
    "B站": "B站",
}


def pan_brand(url: str) -> str:
    """按域名判断这条链接属于哪个网盘。"""
    u = fold_width(url or "").lower()
    for host, brand in _PAN_BRANDS:
        if host in u:
            return brand
    return ""


def normalize_labels(text: str, seen: set[str] | None = None) -> tuple[str, int]:
    """修正盘名标签 + 去掉重复链接。

    seen: 跨段落共享的"已出现过链接"集合。同一篇稿子里同一条链接只留第一次，
    后面重复的整行删掉（正文里常出现"获取方式"和文末各贴一遍）。
    返回 (新文本, 改动处数)。文本只剩标点/空白的，返回空串由排版层跳过。
    """
    if not text:
        return text, 0
    seen = seen if seen is not None else set()
    folded = fold_width(text)
    edits: list[tuple[int, int, str]] = []

    for m in PAN_LINK_RE.finditer(folded):
        seg = clean_url(m.group(0))
        if len(seg) < 8 or "." not in seg:
            continue
        start = m.start()
        end = m.start() + len(seg)
        url = text[start:end]
        key = normalize_pan(url)
        if not key:
            continue
        # 往前看一小段，找 "夸克网盘：" 这类标签
        w0 = max(0, start - 16)
        lm = _LABEL_BEFORE_RE.search(folded[w0:start])
        brand = pan_brand(url)

        if key in seen:
            # 重复链接：连标签一起删掉，避免同一条地址出现两次
            cut_from = w0 + lm.start() if lm else start
            edits.append((cut_from, end, ""))
            continue
        seen.add(key)

        if lm and brand:
            label = lm.group("label")
            want = _LABEL_BRANDS.get(label, label)
            if want != brand:
                # 把「盘名 + 网盘/云盘 + 下载」整段换成标准写法；
                # 只替换品牌词会把 "阿里云盘" 换成 "夸克"（丢了"云盘"）。
                ls, le = w0 + lm.start(), w0 + lm.end()
                canon = _LABEL_CANON.get(brand, f"{brand}网盘")
                edits.append((ls, le, f"{canon}："))

    if not edits:
        return text, 0
    out = text
    for s, e, rep in sorted(edits, reverse=True):
        out = out[:s] + rep + out[e:]
    # 删完只剩标点/空白 → 当成空段落，排版层会跳过
    if not re.sub(r"[\s。，,；;：:、!！?？|｜\-—_（）()]+", "", out):
        return "", len(edits)
    return out, len(edits)


# 模型有时会写"另一个备用入口是。"却没给第二个链接（或本来就只有一条链接）。
# 留着就是一句断头话，读者以为漏了东西。这里只清理**后面确实没有链接**的引导语。
# ★ 必须带"是/在/如下"才删: "获取方式：" 可能是一个正常的小标题,
#   后面下一段才是链接; 只清理"…入口是。"这种没有下文的断头句。
_DANGLING_LINK_RE = re.compile(
    r"(?:[，,；;]\s*)?(?:(?:另一个|第二个|另外|备用)\s*){0,2}"
    r"(?:入口|链接|地址|获取方式|获取地址)\s*(?:是|在|如下)\s*"
    r"(?:[。；;]\s*$|[:：]\s*$)")


def clean_dangling_links(text: str) -> tuple[str, int]:
    """删掉"另一个备用入口是。"这类没有下文的链接引导语。"""
    if not text:
        return text, 0
    out, n = _DANGLING_LINK_RE.subn("", text)
    if n:
        out = out.rstrip(" ，,；;。")
    return out, n
