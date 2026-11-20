"""成稿自检 —— prompt 里写了"别复读标题/要有信息增量", 但模型不一定照做。

这一层只做**规则复核 + 提示**, 不拦稿: 规则判不出"有没有价值", 硬拦会误杀
正常稿。命中的问题打印给人工, 由人决定要不要重跑。

为什么不全交给 LLM 判: 每篇再调一次模型判断"好不好"既费 token, 又引入新的
不确定性; 而"开头是不是把标题换了个说法""有没有小标题"这类结构问题用规则
就能查得挺准。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from pipeline.rewriter import RewriteOutput

#: 引号内的内容通常是"资源全名"—— prompt 第 10 条要求第一段自然出现一次资源名,
#: 这属于正常写法, 不能算复述标题。比对前先把引号段剔掉。
_QUOTED = re.compile(r"「[^」]{0,40}」|“[^”]{0,40}”|\"[^\"]{0,40}\"|《[^》]{0,40}》|【[^】]{0,40}】")

#: 开头段与标题的字符 3-gram 重合率超过这个值, 且**没有新信息**时, 判为复述标题。
#: 资源稿开头必然带资源名(和标题重合), 单看重合率会大面积误报 —— 实测真库 120 篇
#: 里 7 条命中, 全部是"重复资源名 + 补充新事实"的正常开头。所以必须叠加"新信息"判据。
_OPEN_DUP_RATIO = 0.6
#: 开头段里"不在标题中"的字符数低于这个值, 说明除了资源名什么都没说。
_OPEN_NEW_CHARS = 12
#: 列表项数占正文块的比例超过这个值, 视为"清单体"——信息密度可能不足。
_LIST_RATIO = 0.6


@dataclass
class Notes:
    notes: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.notes)


def _grams(text: str, n: int = 3) -> set[str]:
    t = "".join(ch for ch in text if ch.strip())
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))}


def _new_chars(core: str, title: str) -> int:
    """开头段里有多少字是标题里没有的(按 3-gram 覆盖估算, 再折算成字数)。

    "整个开头段都能在标题的字里找到"就是复读; 只要补了新事实, 这段就有新字的
    3-gram, 计出的新字数会明显 > 0。
    """
    t = "".join(ch for ch in title if ch.strip())
    c = "".join(ch for ch in core if ch.strip())
    tg = _grams(t)
    novel = {c[i:i + 3] for i in range(max(0, len(c) - 2)) if c[i:i + 3] not in tg}
    return len(novel) + 2 if novel else 0   # 每个新 3-gram 覆盖约 1 字, 补头尾 2 字


def opening_restates_title(draft_first_para: str, title: str) -> bool:
    """开头一段是不是只是把标题换个说法又讲了一遍。

    两个条件同时满足才算:
      1. 剔掉引号(资源全名常被引号包着, 是 prompt 要求的正常写法)后, 与标题的
         3-gram 重合率 ≥ 0.6;
      2. 开头段几乎没有标题之外的新内容(< 12 字)。
    只看重合率会误伤"开头点资源名 + 立刻补新事实"的正常稿 —— 实测真库 120 篇
    里 7 条命中全是这种。叠加第 2 条后归零。
    """
    core = _QUOTED.sub("", draft_first_para or "")
    tit = _QUOTED.sub("", title or "")
    a, b = _grams(core), _grams(tit)
    if not a or not b:
        return False
    if len(a & b) / len(b) < _OPEN_DUP_RATIO:
        return False
    return _new_chars(core, tit) < _OPEN_NEW_CHARS


def check(out: RewriteOutput) -> Notes:
    n = Notes()
    paras = [s.text.strip() for s in out.sections
             if s.type == "paragraph" and s.text.strip()
             and not s.text.strip().startswith(("[卡片]", "[获取]"))]
    heads = [s for s in out.sections if s.type == "heading"]
    lists = [s for s in out.sections if s.type == "list"]

    if paras and opening_restates_title(paras[0], out.title):
        n.notes.append("开头基本复述标题 —— 建议第一段直接给结论或差异点, 别重复标题")
    if not heads and len(paras) >= 3:
        n.notes.append("正文没有小标题 —— 手机长文缺少导航, 建议至少 2 个 H2")
    blocks = len(paras) + len(lists)
    if blocks and len(lists) / blocks > _LIST_RATIO:
        n.notes.append(f"清单/要点占比过高({len(lists)}/{blocks}) —— 补一段说明性文字, 别整篇是列表")
    if paras and sum(len(p) for p in paras) / len(paras) < 30:
        n.notes.append("正文段落偏短 —— 信息密度可能不足, 检查是否只是把标题拆成几行")
    return n


def report(n: Notes) -> str:
    return "; ".join(n.notes)
