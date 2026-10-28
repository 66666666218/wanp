"""事实一致性回检 —— 成稿里出现的"硬事实", 原文里到底有没有。

## 为什么需要这一层

洗稿提示词已经写了"不得编造原文没有的具体参数", 但模型不一定遵守, 而现有
质量闸门只查了三件事: 像不像原文(originality)、像不像 AI(aiflavor)、合不合规
(compliance)。**没有一道闸门检查"这个数字/文件格式/提取码是不是真的"**。

对资源号来说这是最伤信任的错误: 原文 300 页写成 500 页、写着有 8GB 实际没有、
编一个提取码, 读者转存时立刻发现。比"文风像 AI"严重得多。

## 做法

复用 `pipeline.skeleton.extract()` 的规则抽取(纯正则、零网络、毫秒级),
只比**高信号的硬事实**:

  - 带规格单位的数量: 页/套/张/份/款/册/集/GB/MB/KB/元/篇/人/题
  - 《书名号》里的专有名称
  - 提取码/密码/口令

不比对日期(草稿里"今年/去年"这类改写太常见, 误报率高), 也不比对普通数字
(列表序号、版本号没有信息量)。

## 定位

**只告警, 不自动改写、不阻断出稿。** 原因:
  1. 草稿可能合理地引入原文没有的对比信息("比常见的 200 页版本更全");
  2. 自动改写会把句子改坏, 而事实错误需要人判断"是原文漏了, 还是模型编了"。
所以结果写进日志, 由作者在投草稿前确认。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from pipeline.skeleton import extract

#: 出现这些单位的数量才当作"资源规格"去核对。
#: 刻意不含 个/种/类/字/次/节 —— 它们多是行文数量, 不是资源事实。
SPEC_UNITS: tuple[str, ...] = (
    "页", "套", "张", "份", "款", "册", "集", "GB", "MB", "KB", "元", "篇", "人", "题",
)

#: 空格和千分位逗号在不同写法里会变, 归一后再比。
_WS = re.compile(r"[\s,，]")


def _key(s: str) -> str:
    return _WS.sub("", (s or "")).lower()


def _specs(sk) -> list[str]:
    out: list[str] = []
    for n in sk.numbers:
        k = _key(n)
        if any(k.endswith(u.lower()) for u in SPEC_UNITS):
            out.append(k)
    return out


@dataclass
class FactCheck:
    checked: bool = False               # 是否真的比对了(没有原文时 False)
    unknown: list[str] = field(default_factory=list)   # 成稿有、原文没有的硬事实
    missing: list[str] = field(default_factory=list)   # 原文有、成稿没提的硬事实
    note: str = ""

    @property
    def ok(self) -> bool:
        return not self.unknown and not self.missing


def check(draft: str, source: str) -> FactCheck:
    """比对成稿与素材里的硬事实。

    source: 原文全文; 调用方应把**原标题**也拼进来 —— 标题里的"338页/1000套"
    往往在正文里不重复出现, 只拿正文比会把正常使用标题数据误判成编造。
    """
    if not (source or "").strip() or not (draft or "").strip():
        return FactCheck(checked=False, note="没有原文, 跳过事实核对")

    ds, ss = extract(draft), extract(source)
    src_specs = set(_specs(ss))
    src_titles = {_key(t) for t in ss.titles}
    src_codes = {_key(c) for c in ss.codes}
    draft_specs = set(_specs(ds))
    draft_titles = {_key(t) for t in ds.titles}
    draft_codes = {_key(c) for c in ds.codes}

    unknown: list[str] = []
    for n in draft_specs:
        if n not in src_specs:
            unknown.append(n)
    for t in ds.titles:
        if _key(t) not in src_titles:
            unknown.append(t)
    for c in ds.codes:
        if _key(c) not in src_codes:
            unknown.append(c)

    # 反向核对: 原文有、成稿完全没提的硬事实。
    # ★ 不要求 100% 覆盖(原文常有一堆无关数字), 但连"多少页/什么格式/提取码"
    #   都没写, 读者拿到稿子也不知道资源里有什么。只提示, 不阻断。
    missing: list[str] = []
    for n in ss.numbers:
        k = _key(n)
        if k in src_specs and k not in draft_specs:
            missing.append(k)
    for t in ss.titles:
        if _key(t) in src_titles and _key(t) not in draft_titles:
            missing.append(t)
    for c in ss.codes:
        if _key(c) in src_codes and _key(c) not in draft_codes:
            missing.append(c)

    unknown = list(dict.fromkeys(unknown))
    missing = list(dict.fromkeys(missing))
    return FactCheck(
        checked=True,
        unknown=unknown[:8],
        missing=missing[:8],
        note=("硬事实一致" if not unknown and not missing else
              ("成稿有原文没有的硬事实" if unknown else "原文有硬事实未被成稿提及")),
    )


def report(fc: FactCheck) -> str:
    if not fc.checked:
        return "事实核对 跳过(无原文)"
    if fc.ok:
        return "事实核对 通过"
    parts = []
    if fc.unknown:
        parts.append("成稿新增: " + "、".join(fc.unknown[:5]))
    if fc.missing:
        parts.append("原文未提: " + "、".join(fc.missing[:5]))
    return "事实核对 " + " | ".join(parts)
