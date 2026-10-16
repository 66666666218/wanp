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
