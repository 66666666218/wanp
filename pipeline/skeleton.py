"""事实骨架 —— 洗稿前把原文"拆成事实", 让写稿的模型手里没有原句可抄。

## 为什么要有这一层（这是本项目原创度的根因）

洗稿提示词已经把"不许整句照搬"写了三遍, 但 `#2577`(原文 644 字, 国考岗位表)
三版原创度只有 87/85/83, 最长连续照搬 60 字。原因不在提示词不够狠 ——
**原文全文就在 prompt 里**, 模型面对 644 字的事实密集文本, 最省力的做法
就是贴着原句改写; 而原文只有 213 字的 `#2534`(PPT 模板)三版都是 99 分。

规律: **原文越长越容易照搬**。expand 模式的原文区间正好卡在最坏的一段。

## 做法（思路参考 qu-ai-wei 的"先锁事实、再重排结构"，但这里做得更彻底）

    原文 → ① 规则抽事实骨架(数字/日期/文件名/书名/提取码/链接占位符)
          → ② LLM 压成 5-8 条要点(每条 ≤20 字, 禁止完整句)
          → ③ 写稿模型只拿到【骨架 + 要点】, 拿不到原文

没有原句可抄, 照搬率必然降。代价是模型可能编造 —— 所以第二步要求把原文里
所有数字/日期/文件名/提取码**一条不漏**地留在骨架里, 写稿提示词也仍然禁止编造。

## 安全边界

- 压缩失败(网络/JSON/空结果) → 返回 `[]`, 调用方回退到"原文全文"老路, 不影响出稿。
- 骨架抽取纯正则, 无依赖、无网络、可离线测。
- 同一篇的 3 个版本共用一次压缩结果(模块级缓存), 不让 token 成本翻三倍。
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field

# ---- 事实抽取正则 ------------------------------------------------------------
# ★ 这些不是"分词", 是"必须一字不差保留下来的东西"。抽漏了模型就会编/写模糊。

_NUM = re.compile(
    r"\d[\d,]*(?:\.\d+)?\s*"
    r"(?:万|亿|千)?\s*"
    r"(?:人|页|套|张|个|份|款|集|册|本|题|条|部|组|门|期|次|张图|MB|GB|KB|元|"
    r"字|篇|种|类|节|块|首|支|句|家|所|届|轮)")
_DATE = re.compile(r"\d{4}\s*年(?:\s*\d{1,2}\s*月)?(?:\s*\d{1,2}\s*日)?|"
                   r"\d{1,2}\s*月\s*\d{1,2}\s*日")
_DOC = re.compile(
    r"(?:Excel|excel|EXCEL|PDF|pdf|Word|word|WORD|PPT|ppt|PPTX|pptx|"
    r"EPUB|epub|TXT|txt|ZIP|zip|RAR|rar|MP4|mp4|WPS|wps|CSV|csv|"
    r"XLSX|xlsx|DOCX|docx|JPG|jpg|PNG|png)")
_TITLE = re.compile(r"《[^》\n]{1,40}》")
_CODE = re.compile(r"(?:提取码|密码|口令)\s*[:：]?\s*([A-Za-z0-9]{4,8})")
_LINK = re.compile(r"\[\[LINK:\s*\d+\s*\]\]")


def _uniq(seq) -> list[str]:
    out, seen = [], set()
    for x in seq:
        k = str(x).strip()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


@dataclass
class Skeleton:
    """原文里"不许丢"的事实。渲染成文本后喂给写稿模型。"""
    numbers: list[str] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)
    docs: list[str] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.numbers or self.dates or self.docs or self.titles
                    or self.codes or self.links)

    def text(self) -> str:
        parts = []
        if self.titles:
            parts.append("专有名称: " + "、".join(self.titles))
        if self.numbers:
            parts.append("数字与数量: " + "、".join(self.numbers))
        if self.dates:
            parts.append("时间: " + "、".join(self.dates))
        if self.docs:
            parts.append("文件格式: " + "、".join(self.docs))
        if self.codes:
            parts.append("提取码/口令: " + "、".join(self.codes))
        if self.links:
            parts.append("链接占位符(必须原样保留): " + "、".join(self.links))
        return "\n".join(parts) if parts else "（原文没有可抽取的硬事实）"


def extract(text: str) -> Skeleton:
    """纯规则抽取, 不联网。宁可多抽(重复项会去重), 不能漏。"""
    t = text or ""
    return Skeleton(
        numbers=_uniq(m.group(0).strip() for m in _NUM.finditer(t)),
        dates=_uniq(m.group(0).strip() for m in _DATE.finditer(t)),
        docs=_uniq(m.group(0).strip() for m in _DOC.finditer(t)),
        titles=_uniq(m.group(0).strip() for m in _TITLE.finditer(t)),
        codes=_uniq(m.group(1).strip() for m in _CODE.finditer(t)),
        links=_uniq(m.group(0).strip() for m in _LINK.finditer(t)),
    )


# ---- 要点压缩(需要 LLM, 但结果按内容缓存) -----------------------------------

_CACHE: dict[tuple, list[str]] = {}
_CACHE_MAX = 200
#: 批量出稿时多个请求线程会同时查/写这份 LLM 结果缓存
_lock = threading.Lock()


def cache_key(title: str, text: str) -> tuple:
    return (title or "", len(text or ""), (text or "")[:120])


def cached(key: tuple) -> list[str] | None:
    with _lock:
        v = _CACHE.get(key)
    return list(v) if v else None


def remember(key: tuple, points: list[str]) -> None:
    with _lock:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = list(points)


def clear_cache() -> None:
    with _lock:
        _CACHE.clear()


def render_brief(skel: Skeleton, points: list[str], title: str = "") -> str:
    """给写稿模型的"素材" —— 只有事实和要点, 没有一句原话。"""
    lines = []
    if title:
        lines.append(f"原选题方向: {title}")
    lines.append("【已知硬事实(必须准确使用, 不许改动)】")
    lines.append(skel.text() if skel else "（无）")
    if points:
        lines.append("")
        lines.append("【内容要点(按自己的话重新组织, 不要照抄下面任何一条的字面)】")
        for i, p in enumerate(points, 1):
            lines.append(f"{i}. {p}")
    return "\n".join(lines)
