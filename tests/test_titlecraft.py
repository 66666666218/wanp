"""标题工艺测试（全离线）。

核心断言：
1. 资源名抽取要稳（不能把"演唱会座位模拟器"抽成"演唱会"）；
2. 修补后必须同时有资源名和动作词，且不超过 30 字；
3. 小样本不生成"本号规律"（n<5 时不能假装学到了东西）。
"""
import pytest

from pipeline import titlecraft as tc


@pytest.mark.parametrize("src,expected", [
    ("最近爆火的高性价比人生指南PDF最新版（附下载链接）", "高性价比人生指南PDF"),
    ("演唱会座位模拟器 入口直达链接 【自取】", "演唱会座位模拟器"),
    ("【身高差模拟器】教程入口链接", "身高差模拟器"),
    ("21.2k Star | Win11 原版镜像8.9G，用这工具一键砍到 4.8G，旧电脑也能满血复活",
     "Win11 原版镜像8.9G"),
    ("美爆了 | 24小时动态壁纸，Win也支持了，支持5K显示！", "24小时动态壁纸"),
    ("孙宇晨：《我的女友景甜》无删减完整版", "我的女友景甜"),
    ("刺绣打字机直达链接入口", "刺绣打字机"),
])
def test_resource_name_keeps_the_distinctive_part(src, expected):
    assert tc.resource_name(src) == expected


def test_core_present_tolerates_space_and_suffix_differences():
    assert tc.core_present("Win11原版镜像，真的能瘦一半", "Win11 原版镜像8.9G")
    assert tc.core_present("高性价比人生指南PDF", "高性价比人生指南PDF")
    # 把最有辨识度的前半截丢了 → 判定缺资源名
    assert not tc.core_present("这份指南PDF适合谁", "高性价比人生指南PDF")


def test_audit_flags_missing_core_and_entry():
    src = "演唱会座位模拟器 入口直达链接 【自取】"
    issues = tc.audit("演唱会选座不踩坑：帮你提前看视角", src, None, True)
    assert any("缺资源名" in x for x in issues)
    assert any("缺动作词" in x for x in issues)


def test_audit_passes_a_well_formed_title():
    src = "演唱会座位模拟器 入口直达链接 【自取】"
    assert tc.audit("演唱会座位模拟器：各场馆实拍视角一键查（入口）", src, None, True) == []


def test_compose_keeps_core_and_entry_within_limit():
    src = "最近爆火的高性价比人生指南PDF最新版（附下载链接）"
    out = tc.compose("603条建议标了成本收益，这份指南PDF适合谁", src, None, 0, True)
    assert "高性价比人生指南PDF" in out
    assert tc.has_entry(out)
    assert 10 <= len(out) <= tc.MAX_CHARS
    assert tc.audit(out, src, None, True) == []


def test_compose_does_not_cut_english_word_in_half():
    src = "21.2k Star | Win11 原版镜像8.9G，用这工具一键砍到 4.8G，旧电脑也能满血复活"
    out = tc.compose("Win11镜像瘦一半，Tiny11 Builder实测可用", src, None, 0, True)
    assert "Win11 原版镜像8.9G" in out
    assert not out.endswith("Builde") and "Builde" not in out
    assert len(out) <= tc.MAX_CHARS


def test_compose_never_returns_the_source_title_verbatim():
    src = "孙宇晨：《我的女友景甜》无删减完整版"
    out = tc.compose(src, src, None, 0, True)
    assert tc._norm(out) != tc._norm(src)


def test_apply_keeps_good_title_untouched():
    src = "刺绣打字机直达链接入口"
    title = "刺绣打字机网页版：输入文字直接生成刺绣图（入口）"
    assert tc.apply(title, src, None, None, 0, True) == (title, [])


def test_small_samples_do_not_invent_a_pattern(monkeypatch):
    monkeypatch.setattr(tc, "_snapshot_rows",
                        lambda account_id, days: [("标题带【自取】", 900),
                                                  ("标题带【自取】", 800)])
    p = tc.profile(6)
    assert p.n == 2
    assert not p.bracket_worth, "n<5 不能当成规律"


def test_profile_detects_bracket_pattern(monkeypatch):
    rows = [("身高差模拟器 附链接 【自取】", 1000)] * 6 + \
           [("普通标题", 10)] * 10
    monkeypatch.setattr(tc, "_snapshot_rows", lambda account_id, days: rows)
    p = tc.profile(6)
    assert p.bracket_worth


def test_render_hint_names_the_resource_and_action_word():
    src = "最近爆火的高性价比人生指南PDF最新版（附下载链接）"
    hint = tc.render_hint(None, src, tc.TitleProfile(), True)
    assert "高性价比人生指南PDF" in hint
    assert "入口" in hint
    assert "15-30" in hint or "10-30" in hint


def test_clean_body_names_collapses_quoted_full_title():
    text = "有个叫「演唱会座位模拟器抢票前先看视角再下单」的工具，能用。"
    out, n = tc.clean_body_names(text, "演唱会座位模拟器")
    assert n == 1
    assert "「演唱会座位模拟器」" in out
    assert "抢票前先看视角再下单」" not in out


def test_clean_body_names_keeps_real_resource_titles():
    text = "这次讲《我的女友景甜》完整版资源。"
    out, n = tc.clean_body_names(text, "我的女友景甜")
    assert n == 0 and out == text


def test_compose_tidies_empty_brackets_from_clipping():
    src = "最近爆火的高性价比人生指南PDF最新版（附下载链接）"
    out = tc.compose("高性价比人生指南PDF下载地址（官方版）｜388页 【 】", src, None, 0, True)
    assert "【 】" not in out and "【】" not in out
    assert out.endswith("388页") or "｜388页" in out
