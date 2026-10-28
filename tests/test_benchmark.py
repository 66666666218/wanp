"""对标画像 + 因子置信度。

这两块修的是同一类问题：**看起来在工作、实际上是常数的信号**。
  - 对标：原来只给候选打个阅读数分，洗稿时完全没用同类文章的信息；
  - 置信度：近期候选 100% 没有阅读数，旧实现返回恒定 40 分，0.14 的权重等于白给。
"""
from __future__ import annotations

from unittest.mock import patch

from pipeline import benchmark as bm
from pipeline import decider
from sources.redian_source import Candidate, Peer


def cd(title="【Photoshop入门到精通课程】最新版PS零基础全套教程", **kw):
    base = dict(article_id=2148, title=title, url="", author="某号", content="x",
                publish_at="", pan_urls=["https://pan.quark.cn/s/aaa"],
                my_pan_urls=["https://pan.quark.cn/s/mine"], read_num=0,
                res_key="aaa", res_repost=3, repost=2, benchmark_id=7)
    base.update(kw)
    return Candidate(**base)


def peers():
    return [
        Peer(1, "【Photoshop入门到精通课程】PS零基础课程初中高全套学习资料（配套素材+笔刷）",
             "号A", 0, "2026-10-01 10:00:00", True, 1.0),
        Peer(2, "【Photoshop入门到精通课程】PS从入门到精通零基础自学高清视频教程 最新整理",
             "号B", 0, "2026-10-05 10:00:00", True, 1.0),
        Peer(3, "PS2026 零基础教程 200 集（附安装包）", "号B", 3200,
             "2026-10-10 10:00:00", False, 0.4),
    ]


# ---------------------------------------------------------------- 画像

def test_no_peers_means_no_hint():
    with patch.object(bm, "similar_articles", return_value=[]):
        p = bm.profile(cd())
    assert p.n_peers == 0
    assert p.enough is False
    assert bm.render(p) == ""


def test_too_few_peers_is_not_enough():
    """2 条同类就总结规律 = 把噪声当规律。"""
    with patch.object(bm, "similar_articles", return_value=peers()[:2]):
        p = bm.profile(cd())
    assert p.n_peers == 2
    assert p.enough is False                     # 阈值是 3，2 条不给参考
    assert bm.render(p) == ""


def test_profile_counts():
    with patch.object(bm, "similar_articles", return_value=peers()):
        p = bm.profile(cd())
    assert p.n_peers == 3
    assert p.n_same_res == 2
    assert p.n_benchmarks == 2          # 号A / 号B
    assert p.read_known == 1
    assert p.read_p50 == 3200


def test_samples_are_masked_not_copied():
    """示例标题必须抹掉与原文共有的长片段, 否则等于教模型抄。"""
    with patch.object(bm, "similar_articles", return_value=peers()):
        p = bm.profile(cd())
    assert p.samples
    for s in p.samples:
        assert "Photoshop入门到精通课程" not in s
    assert any("「资源名」" in s for s in p.samples)


def test_samples_exclude_same_title():
    """与原文标题归一后相同的必须剔除 —— 模型已经看过原标题了。"""
    same = Peer(9, "【Photoshop入门到精通课程】最新版PS零基础全套教程", "号C", 0,
                "2026-10-02 10:00:00", True, 1.0)
    with patch.object(bm, "similar_articles", return_value=[same] + peers()):
        p = bm.profile(cd())
    assert all("最新版PS零基础全套教程" not in s for s in p.samples)


def test_render_warns_about_long_keyword_titles():
    """对标号标题普遍 40-50 字, 不能让模型照抄这个长度。"""
    with patch.object(bm, "similar_articles", return_value=peers()):
        txt = bm.render(bm.profile(cd()))
    assert "15-30 字" in txt
    assert "资源名" in txt and "动作词" in txt
    # 严禁复用片段，但资源名是专有名词必须保留 —— 否则模型会把最有搜索价值的词删掉
    assert "严禁复用" in txt and "资源名是专有名词" in txt
    assert "不参考数据表现" in txt or "中位数" in txt


def test_render_says_low_reads_means_title_matters_less():
    with patch.object(bm, "similar_articles", return_value=peers()):
        txt = bm.render(bm.profile(cd()))
    assert "正文价值比标题更重要" not in txt     # 阅读 3200 > 500，不该说"量级不大"
    # 换一批低阅读的
    low = [Peer(i, f"标题{i}", "号A", 50, "2026-10-01 10:00:00", False, 0.3) for i in range(3)]
    with patch.object(bm, "similar_articles", return_value=low):
        txt2 = bm.render(bm.profile(cd()))
    assert "正文价值比标题更重要" in txt2


# ---------------------------------------------------------------- 撞车

def test_title_clash_detects_copy():
    with patch.object(bm, "similar_articles", return_value=peers()):
        p = bm.profile(cd())
    p.samples = ["【Photoshop入门到精通课程】PS零基础课程初中高全套学习资料"]
    seg, n = bm.title_clash("【Photoshop入门到精通课程】PS零基础速成", p)
    assert n >= bm.CLASH_CHARS
    assert "Photoshop" in seg


def test_title_clash_passes_original_title():
    with patch.object(bm, "similar_articles", return_value=peers()):
        p = bm.profile(cd())
    p.samples = ["【Photoshop入门到精通课程】PS从入门到精通零基础全套"]
    seg, n = bm.title_clash("PS零基础自学课程+软件安装包", p)
    assert n < bm.CLASH_CHARS
    assert seg == ""


# ---------------------------------------------------------------- 因子置信度

def test_combined_score_unchanged_when_all_confident():
    """conf 全为 1 时, 必须与旧公式 Σ(score×weight) 完全一致。"""
    fs = [decider.Factor("a", "A", 80, 0.26, ""),
          decider.Factor("b", "B", 60, 0.18, ""),
          decider.Factor("c", "C", 50, 0.14, ""),
          decider.Factor("d", "D", 70, 0.14, ""),
          decider.Factor("e", "E", 90, 0.12, ""),
          decider.Factor("f", "F", 40, 0.08, ""),
          decider.Factor("g", "G", 100, 0.08, "")]
    assert abs(decider.combined_score(fs) - sum(f.score * f.weight for f in fs)) < 0.05


def test_low_confidence_factor_loses_weight():
    """bench 因子置信度 0.3 时, 它的 0.14 权重应该让位, 而不是继续按 0.14 计入。"""
    base = [decider.Factor("supply", "S", 60, 0.4, "")]
    sure = base + [decider.Factor("bench", "B", 100, 0.6, "", 1.0)]
    shaky = base + [decider.Factor("bench", "B", 100, 0.6, "", 0.1)]
    # 同样一条 100 分的 bench: 置信度低时对总分的影响应显著变小
    assert decider.combined_score(sure) > decider.combined_score(shaky)


def test_f_bench_uses_read_num_when_available():
    s, note, conf = decider._f_bench(cd(read_num=5000))
    assert conf == 1.0
    assert "5000" in note
    assert s > 50


def test_f_bench_lowers_confidence_without_read_num():
    s, note, conf = decider._f_bench(cd(read_num=0, res_repost=1, repost=1))
    assert conf == 0.3
    assert "无阅读数" in note
    assert "降权" in note


def test_f_bench_uses_coverage_as_weak_signal():
    s1, _, c1 = decider._f_bench(cd(read_num=0, res_repost=9, repost=1))
    s2, _, c2 = decider._f_bench(cd(read_num=0, res_repost=3, repost=1))
    assert s1 > s2 and c1 > c2        # 覆盖面强的可信一点, 分也高一点


def test_title_clash_can_ignore_the_resource_name():
    """同行都在发同一个资源, 资源名重合是事实, 不是撞车。

    不剔除的话, 系统会把「演唱会座位模拟器」当成 8 字重合, 逼模型改名 ——
    等于主动放弃主页列表里的搜索入口。
    """
    p = bm.Profile(samples=["演唱会座位模拟器 入口直达链接 【自取】"])
    new = "演唱会座位模拟器：各场馆实拍视角一键查（入口）"
    _, raw = bm.title_clash(new, p)
    assert raw >= bm.CLASH_CHARS
    seg, n = bm.title_clash(new, p, ignore="演唱会座位模拟器")
    assert n < bm.CLASH_CHARS and seg == ""
