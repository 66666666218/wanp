"""回归: 重试过的文章永远出不了稿（2026-11-24 事故）。

`_rewrite_with_retry` 里 `first_out[i - 1]` 用的是调用方传入的**全局版本号**
（`base_no + 槽位`，其中 `base_no = next_variant_no(article_id) - 1` = 历史
最大版本号），而 `first_out` 只有 `len(plan)`（2~3）项。文章只要失败过几次，
版本号就会超出列表长度 → `IndexError: list index out of range` → 这一版判失败
→ 版本号再变大，形成死循环。

实测影响：麦穗(article 14326) variant_no 滚到 8、duangduang(13228) 滚到 18，
连续 20 条出稿任务全部同一个错误、零产出，且每轮照烧一遍 LLM token。

修复：`first_out` 的索引改用**本轮槽位**，全局版本号只用于日志/落库/slug。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import runner  # noqa: E402


class _FakeCtx:
    """走到 first_out 取值这一步只需要这几个属性。"""

    cd = None
    sw = None
    art = None
    vimages: list = []
    base_extra = ""


def test_first_out_indexed_by_slot_not_global_version():
    """全局版本号 9、本轮只出 2 版时，必须取 slot 对应的那一项。

    往 first_out 里放异常哨兵：函数取到后会立刻 `raise out`（见
    `_rewrite_with_retry` 里 `if isinstance(out, Exception): raise out`），
    因此不用跑后面的闸门链，就能确定它到底取了第几项。
    """
    slot1 = RuntimeError("取到了 slot=1")
    slot2 = RuntimeError("取到了 slot=2")
    first_out = [slot1, slot2]

    # 修复后：传 slot=1，即使全局版本号 i=9 也取第 1 项
    with pytest.raises(RuntimeError) as ei:
        runner._rewrite_with_retry(
            _FakeCtx(), vstyle="practical", temp=None,
            i=9, slot=1, first_out=first_out)
    assert ei.value is slot1

    with pytest.raises(RuntimeError) as ei:
        runner._rewrite_with_retry(
            _FakeCtx(), vstyle="practical", temp=None,
            i=10, slot=2, first_out=first_out)
    assert ei.value is slot2


def test_old_behavior_would_have_raised_index_error():
    """把旧写法（用全局版本号当索引）复现出来，确认这就是事故现场。"""
    first_out = [object(), object()]
    with pytest.raises(IndexError):
        first_out[9 - 1]        # 旧代码: first_out[i - 1]，i = base_no + 槽位


def test_next_variant_no_growth_is_what_triggers_it(tmp_path, monkeypatch):
    """版本号随历史失败递增 —— 这就是越界必然发生的原因。

    用真实 `db.next_variant_no` 语义（MAX(variant_no)+1）建一个两版 plan，
    断言：历史版本号越大，旧写法的索引越界越严重，而新写法始终安全。
    """
    plan_len = 2
    for history_max in (0, 2, 8, 18):
        base_no = history_max          # next_variant_no(...) - 1
        first_out = [object() for _ in range(plan_len)]
        for slot in range(1, plan_len + 1):
            no = base_no + slot        # 全局版本号：可能远大于 plan_len
            assert first_out[slot - 1] is not None      # 新写法：永远安全
            if no > plan_len:                            # 旧写法：必然越界
                with pytest.raises(IndexError):
                    first_out[no - 1]
