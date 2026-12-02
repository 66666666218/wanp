# -*- coding: utf-8 -*-
"""主题级去重（2026-11-27 用户问「发帖质量能否优化」）。

钉的坑：
1. 字面 bigram Jaccard 抓不住「换皮重发」——「考研网课老师怎么选：主流
   搭配对比」vs「网课老师怎么选？各科主流选择对比」只有 0.40，但读者
   看到的是同一篇。所以必须有独立的标题主题判据。
2. 套话（「我踩过的坑你别踩」「说点实在的」「有人要…我攒了…」）是账号
   固定口吻，两篇不同主题的稿都会带，不能拿它判撞题。
3. 但**整句标题只换一两个字**（「…攒了一堆」vs「…攒了一批」）恰恰
   就是重复，剔完套话什么都不剩时要有兜底判据。
4. 主题相近但内容不同的稿（四六级答题卡 vs 考研答题卡）必须放行。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.similarity import (  # noqa: E402
    topic_collision, topic_containment, topic_signature,
)

# (候选, 历史, 是否应判撞) —— 全部取自自有物料/发布记录的真实标题
CASES = [
    # 同题换皮：必须拦
    ("考研网课老师怎么选：主流搭配对比",
     "网课老师怎么选？各科主流选择对比", True),
    ("择校三个误区，我踩过的坑你别踩",
     "择校三个误区，踩一个都够呛", True),
    ("有人要考研资料吗 我攒了一堆",
     "有人要考研资料吗 我攒了一批", True),
    ("公共课资料怎么选，说几句大实话",
     "说点公共课复习资料选择的实话，踩过坑的都懂", True),
    # 不同题：必须放行
    ("考研全年时间线，我踩过的坑你别踩",
     "择校三个误区，我踩过的坑你别踩", False),
    ("英语四六级模拟答题卡模板",
     "考研答题卡合集｜公共课+专业课全覆盖", False),
    ("六级词汇PDF 现在备正好",
     "考研全年时间线，我踩过的坑你别踩", False),
    ("考研选网课老师，别只看名气：我踩过的3个坑和一张真实对比表",
     "公共课资料怎么选，说几句大实话", False),
    ("有人要考研资料吗 我攒了一堆",
     "有人要设计素材吗 我攒了一批", False),
    ("六级词汇PDF 现在备正好",
     "英语四六级模拟答题卡模板", False),
]


@pytest.mark.parametrize("candidate,history,should_hit", CASES)
def test_topic_collision_on_real_titles(candidate, history, should_hit):
    hit = topic_collision(candidate, [history])
    assert (hit is not None) is should_hit, (
        f"{candidate!r} vs {history!r}: "
        f"ratio={topic_containment(candidate, history)[0]:.2f}, "
        f"期望撞题={should_hit}, 实际={hit!r}")


def test_empty_and_short_inputs_are_ignored():
    """没有有效主题词时宁可放行，不许靠猜拦稿。"""
    assert topic_collision("随便", []) is None
    assert topic_signature("考研资料") == set()
    assert topic_collision("考研资料", ["考研资料整理好了"]) is None


def test_stopwords_are_removed_but_topic_anchor_kept():
    sig = topic_signature("我踩过的坑你别踩，说点大实话")
    # 套话全部剔掉后不足 3 词 → 空集，正是我们想要的
    assert sig == set()
    # "资料"是主题锚点，不能因为它常见就停掉
    assert "资料" in topic_signature("公共课资料怎么选")


def test_collision_returns_the_actual_hit():
    """返回撞的是哪条，方便日志里定位，而不是只给 bool。"""
    first = "六级词汇PDF 现在备正好"
    second = "考研网课老师怎么选：主流搭配对比"
    assert topic_collision(second, [first, second]) == second
