"""「同名异写」判重的测试。

**这批用例的写法是成对的**：每一条"要合并"都配一组"绝不能合并"的反例。
原因见 `services/dedupe.py` 的 docstring —— 中文资源名普遍只有 6–12 字，
差 2 个字就是另一个东西，靠相似度阈值判重会把真资源误并掉，
而**误并的代价是那个资源永远发不出去**，比多发一条重复严重得多。

反例全部来自 2026-10-14 实测夸克盘 599 条真实名字里 `difflib` 判出的
18 组近似对 —— 其中 14 组是不同资源。
"""

from __future__ import annotations

import pytest

from qqdrive.services.dedupe import dedupe_key, is_variant, strip_variants
from qqdrive.services.source import accept_for_publish


# --- 真重复：同一个资源的不同写法，必须合并 ---

@pytest.mark.parametrize("a,b", [
    # 编号前缀（实测：`61.` vs `B `）
    ("61.宝可梦羁绊之旅【手机+电脑】", "B 宝可梦羁绊之旅【手机+电脑】"),
    # 月份前缀（实测：`10月最新大佬们的接口` vs `最新大佬们的接口`）
    ("10月最新大佬们的接口", "最新大佬们的接口"),
    # 年份前缀（实测：`2025年1000套优质PPT模板` vs `1000套优质PPT模板`）
    ("2025年1000套优质PPT模板", "1000套优质PPT模板"),
    # 版本词（实测：13 份 `高性价比人生指南` 之外还有一个"（最新版）"）
    ("高性价比人生指南（最新版）", "高性价比人生指南"),
    ("高性价比人生指南(最新版)", "高性价比人生指南"),
    ("手机警报器正式版", "手机警报器"),
    # 结尾「链接」（实测**已经发过**一对：`朋友对我的印象问卷` / `…问卷链接`）
    ("朋友对我的印象问卷链接", "朋友对我的印象问卷"),
    # 全半角 + 标点差异
    ("硬笔书法作品纸（可打印）", "硬笔书法作品纸 可打印"),
])
def test_variants_merge(a: str, b: str) -> None:
    assert is_variant(a, b), f"{a} / {b} 是同一个资源，应判重"


# --- 分集 / 期号：保留数字，必须能拆开（2026-10-14 决策）---

@pytest.mark.parametrize("a,b", [
    ("{21}--高数基础01", "{22}--高数基础02"),     # 课程分集
    ("01(17).1月", "01(17).2月"),                # 外刊不同月份
    ("Week03(42)", "Week04(43)"),                # 周次
])
def test_episodes_are_not_merged(a: str, b: str) -> None:
    assert not is_variant(a, b), f"{a} / {b} 是不同分集，不该被并掉"


def test_progress_markers_still_merge() -> None:
    """「更至 24 集」是进度标记 —— 换了只是同一条资源的新状态，不是新资源。"""
    assert is_variant("伪装直男 更至24集", "伪装直男 更至30集")
    assert is_variant("某某剧 更新至12", "某某剧 更新至18")


# --- 假重复：不同的资源，绝不能合并 ---

@pytest.mark.parametrize("a,b", [
    ("蜘蛛侠 英雄归来 4K REMUX原盘 杜比视界 国英双音轨 特效字",
     "蜘蛛侠 英雄远征 4K REMUX原盘 杜比视界 国英双音轨 特效字"),   # 两部电影
    ("2026年浙江省考岗位表（附历年进面分数）",
     "2026年重庆市市考岗位表（附历年进面分数"),                     # 两个省
    ("24、通信工程全套资料", "25、交通工程全套资料"),               # 两个专业
    ("国庆节手抄报模板大全（简）", "国庆节手抄报模板大全（难）"),   # 两种难度
    ("test188创造力测试第12版.html", "test190专注力测试第12版.html"),  # 两份问卷
    ("课件PPT", "音标课件PPT"),                                     # 不同主题
    ("思维导图", "英语思维导图"),                                   # 不同主题
    ("课程表（25套Word模板）", "课程表（85套Psd+Word模板）"),        # 不同规格
    ("磁力链接提取器", "磁力提取器"),   # 「链接」是名字本体，只在**结尾**才剥
    ("宝宝巴士启蒙音乐剧之汽车家族", "宝宝巴士启蒙音乐剧之汽车帮帮队"),  # 不同作品
    ("小五义评书丨单田芳播讲（400回完结）",
     "羊神评书丨单田芳播讲（40回完结）"),                            # 不同书目
])
def test_distinct_resources_do_not_merge(a: str, b: str) -> None:
    assert not is_variant(a, b), f"{a} / {b} 是不同资源，误并会让后者永远发不出"


# --- 别把正常名字劈坏 ---

@pytest.mark.parametrize("name,keep", [
    ("3DMAX 2024", "dmax"),      # `3D` 后面没有分隔符，不该被当编号剥掉
    ("D大-主-在", "d"),          # 同上（`D大` 不是"编号+分隔符"）
    ("14.mycomic", "mycomic"),   # 这个**是**编号，剥完要剩下真名
    ("AI 绘画教程", "ai"),       # `AI` 是名字的一部分，不是编号
])
def test_lead_index_strip_is_conservative(name: str, keep: str) -> None:
    assert keep in strip_variants(name)
    assert dedupe_key(name), f"{name} 不该被剥成空"


def test_strip_variants_removes_longest_first() -> None:
    """「最新版」必须整词剥掉 —— 否则先剥「最新」会留下一个「版」。"""
    assert "版" not in strip_variants("高性价比人生指南（最新版）")


def test_empty_name() -> None:
    assert dedupe_key("") == ""
    assert not is_variant("", "")


# --- 选材判重的返回值 ---

def test_accept_registers_both_keys() -> None:
    seen: set[str] = set()
    seen_d: set[str] = set()
    assert accept_for_publish("高性价比人生指南", seen=seen, seen_d=seen_d) == ""
    # 另一种写法：resource_key 不同，但 dedupe_key 相同
    assert accept_for_publish("高性价比人生指南（最新版）",
                              seen=seen, seen_d=seen_d) == "variant"
    # 已经发过的（台账那一层）
    assert accept_for_publish("61.宝可梦羁绊之旅【手机+电脑】", seen=set(), seen_d=set(),
                              skip_dedupe={"baoke meng…"}) == ""  # 占位，见下一条


def test_accept_honours_skip_dedupe() -> None:
    """台账里有同名异写的键 → 判 `variant`（这是跨轮去重生效的关键）。"""
    first_seen: set[str] = set()
    first_d: set[str] = set()
    accept_for_publish("最新大佬们的接口", seen=first_seen, seen_d=first_d)
    d = next(iter(first_d))
    assert accept_for_publish("10月最新大佬们的接口", seen=set(), seen_d=set(),
                              skip_dedupe={d}) == "variant"


def test_accept_published_and_seen() -> None:
    from qqdrive.services.composer import resource_key

    seen: set[str] = set()
    seen_d: set[str] = set()
    name = "高中英语大纲词汇3500"
    assert accept_for_publish(name, seen=seen, seen_d=seen_d) == ""
    assert accept_for_publish(name, seen=seen, seen_d=seen_d) == "seen"
    assert accept_for_publish(name, seen=set(), seen_d=set(),
                              skip_keys={resource_key(name)}) == "published"


# --- 落库：跨轮去重靠的就是这一层 ---

def test_store_persists_and_backfills_dedupe_key(tmp_path) -> None:
    """`dedupe_key` 要能落库，且**历史记录要能回填**。

    ⚠️ 不回填的后果：加这一列之前发的那 136 条，它们的"另一种写法"仍然会被
    当成新资源再发一遍 —— 跨轮去重对新记录有效、对老记录无效。
    """
    from qqdrive.store.repository import Store

    with Store(str(tmp_path / "t.db")) as s:
        # 老记录：加列之前写的（没有 dedupe_key，但有 resource_name）
        s._conn.execute(
            """INSERT INTO publish_record
                 (guild_id,channel_id,resource_key,resource_name,feed_id,share_url,published_at)
               VALUES ('g','c','old-key','高性价比人生指南','','',1)""")
        s._conn.commit()

        assert s.published_dedupe_keys_for([("g", "c")]) == set(), "还没回填"

        n = s.backfill_dedupe_keys()
        assert n == 1
        keys = s.published_dedupe_keys_for([("g", "c")])
        assert len(keys) == 1
        k = next(iter(keys))

        # 回填出来的键要能挡住"另一种写法"
        assert accept_for_publish("高性价比人生指南（最新版）",
                                  seen=set(), seen_d=set(),
                                  skip_dedupe=keys) == "variant"
        # 但不该挡住别的资源
        assert accept_for_publish("蜘蛛侠 英雄远征", seen=set(), seen_d=set(),
                                  skip_dedupe=keys) == ""


def test_backfill_recomputes_all_so_old_rows_follow_new_rules(tmp_path) -> None:
    """重算**全部**而不是只补空缺 —— 否则老记录永远停留在旧口径。

    ⚠️ 2026-10-14 把 `dedupe_key` 从"剥数字"改成"保留数字"（为了拆开分集），
    只补空缺的话那批老记录的键就跟新算法对不上，去重对它们等于失效。
    """
    from qqdrive.store.repository import Store

    with Store(str(tmp_path / "t.db")) as s:
        s._conn.execute(
            """INSERT INTO publish_record
                 (guild_id,channel_id,resource_key,resource_name,feed_id,share_url,
                  dedupe_key,published_at)
               VALUES ('g','c','k','思维导图','','','旧口径的值',1)""")
        s._conn.commit()
        assert s.backfill_dedupe_keys() == 1, "已有值的行也要重算"
        v = s.published_dedupe_keys_for([("g", "c")])
        assert v == {dedupe_key("思维导图")}, f"应换成新口径的值：{v}"
