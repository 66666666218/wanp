# -*- coding: utf-8 -*-
"""composer 拟稿测试。

重点验证「我们的简介」（Layer 1）注入逻辑：
    * 有 intro 时，简介独立成段、放在正文**末尾**、与资源信息空行隔开；
    * 没有 intro 时，正文不掺任何简介块；
    * intro 两端空白被 trim；
    * 带提取码 / 附加行时各段位置正确；
    * `intro` 配置项能从环境变量 `PUBLISH_INTRO` 流入（daily 路径的源头）。
"""

from __future__ import annotations

from types import SimpleNamespace

from qqdrive.core.config import PublishConfig
from qqdrive.services.composer import compose, compose_from_link


def test_intro_appended_as_trailing_segment():
    d = compose("兰香如故", "https://pan.quark.cn/s/abc", "8888", style="guide",
                intro="📌 资源每日更新，关注频道第一时间获取更多～")
    # 简介在正文末尾
    assert d.content.endswith("📌 资源每日更新，关注频道第一时间获取更多～")
    lines = d.content.splitlines()
    # 与链接行之间至少有一个空行隔开（不掺在链接行里）
    assert "" in lines
    assert lines[-1].startswith("📌")
    # 链接行在简介之前
    assert lines.index(lines[-1]) > lines.index("https://pan.quark.cn/s/abc  提取码：8888")


def test_intro_absent_when_empty():
    d = compose("兰香如故", "https://pan.quark.cn/s/abc", style="guide")
    assert "📌" not in d.content
    # 无简介时正文以链接收尾
    assert d.content.strip().endswith("https://pan.quark.cn/s/abc")


def test_intro_whitespace_trimmed():
    d = compose("测试", "https://x", intro="   \n  简介块  \n")
    assert d.content.endswith("简介块")


def test_intro_with_passcode_and_extra_line():
    d = compose("测试", "https://x", "1234", style="guide",
                extra_line="备用：搜不到群问我", intro="我们的简介")
    lines = d.content.splitlines()
    # 顺序：[指路] / [链接+提取码] / [附加行] / 空行 / [简介]
    assert lines[-1] == "我们的简介"
    assert "1234" in lines[-4]                       # 链接行带提取码
    assert lines[-3] == "备用：搜不到群问我"           # 附加行在链接行之后、简介之前


def test_intro_flows_from_env(monkeypatch):
    monkeypatch.setenv("PUBLISH_INTRO", "来自环境的简介")
    cfg = PublishConfig()
    assert cfg.intro == "来自环境的简介"


def test_compose_from_link_passes_intro():
    link = SimpleNamespace(display_text="  《某某》全集 ", share_url="https://pan.xunlei.com/s/xyz")
    d = compose_from_link(link, style="guide", intro="来自库的简介")
    assert d.content.endswith("来自库的简介")
    assert "《某某》全集" in d.title


# ---------- 「加群」引流行（PUBLISH_GROUP_INVITE，2026-10-17）----------

def test_group_invite_is_its_own_paragraph_between_link_and_intro():
    """引流行独立成段：链接行之后、简介之前，谁也不挤在一行里。"""
    d = compose("兰香如故", "https://pan.quark.cn/s/abc", "8888", style="guide",
                group_invite="更多资源 + 失效补链，加群：123456789",
                intro="我们的简介")
    lines = d.content.splitlines()
    assert lines[-1] == "我们的简介"
    link_i = next(i for i, x in enumerate(lines) if x.startswith("https://pan.quark.cn"))
    g_i = next(i for i, x in enumerate(lines) if x.startswith("👥"))
    assert link_i < g_i < len(lines) - 1
    assert lines[g_i] == "👥 更多资源 + 失效补链，加群：123456789"
    # 引流行前后都要有空行隔开（不然会跟链接/简介黏成一行）
    assert lines[g_i - 1] == "" and lines[g_i + 1] == ""


def test_group_invite_absent_leaves_content_untouched():
    """不配就不许出现空行/👥 —— 默认行为必须逐字不变。"""
    a = compose("测试", "https://pan.quark.cn/s/x", style="guide")
    b = compose("测试", "https://pan.quark.cn/s/x", style="guide", group_invite="  ")
    assert a.content == b.content
    assert "👥" not in a.content
    assert "\n\n" not in a.content


def test_group_invite_does_not_need_intro():
    d = compose("测试", "https://pan.quark.cn/s/x", style="guide",
                group_invite="加群领全套 → https://qm.qq.com/q/abcd")
    assert d.content.endswith("👥 加群领全套 → https://qm.qq.com/q/abcd")


def test_group_invite_flows_from_env(monkeypatch):
    monkeypatch.setenv("PUBLISH_GROUP_INVITE", "加群：987654321")
    cfg = PublishConfig()
    assert cfg.group_invite == "加群：987654321"


def test_group_invite_defaults_to_empty():
    assert PublishConfig().group_invite == ""


# ---------- 开场句轮换（2026-10-25，降低"模板重复度"） ----------

def test_opener_is_deterministic():
    """同一条资源永远同一句 —— 否则重发时文字会漂移，测试也没法断言。"""
    a = compose("兰香如故", "https://pan.quark.cn/s/x", style="guide")
    b = compose("兰香如故", "https://pan.quark.cn/s/x", style="guide")
    assert a.content == b.content


def test_openers_actually_vary_across_resources():
    """平台判"频繁发布相同、相似形式、内容的广告信息"看的是模板重复度。

    原来每条正文第一行都是同一句，几千条一模一样 —— 等于自己交证据。
    """
    from qqdrive.services.composer import OPENERS, _opener

    seen = {_opener(f"资源{i}") for i in range(200)}
    assert len(seen) == len(OPENERS), f"200 条资源应该覆盖全部 {len(OPENERS)} 种开场，实际 {seen}"
    assert all(x for x in OPENERS), "候选池里不许有空串（会打乱正文行序）"


def test_minimal_style_keeps_no_opener():
    """minimal 是最主流的形态（118 个作者在用）：标题 + 链接，不加任何指路句。"""
    d = compose("兰香如故", "https://pan.quark.cn/s/x", style="minimal")
    assert d.content.startswith("https://pan.quark.cn/s/x")
