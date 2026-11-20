"""内容红线过滤测试(全离线)。

需求原话: "我们不发影视，短剧，资料之类的文章可以做个过滤"。

这一层的价值全在**准确度**, 所以测试的重点不是"能不能拦", 而是:
  1. 该拦的必须拦住 —— 尤其"只有剧名、没有'短剧'二字"的那类
     (《夫人另有所谋》第一集)。短剧标题最麻烦的就是这个。
  2. **不该拦的一条都不能拦** —— 误伤比漏拦更糟: 它会把"8K动漫壁纸"
     这种正常选题永久挡掉, 而且人只会以为"最近没货了", 根本查不出来。
  3. 开关/白名单/追加词表都要真的生效。
"""
from __future__ import annotations

import pytest

from config.settings import settings
from pipeline import filters


# ---------------------------------------------------------------- 该拦: 影视/短剧
@pytest.mark.parametrize("title,why", [
    ("《左道陈家村》1-68集全集内容可以看了！", "1-68集"),
    ("《夫人另有所谋》第一集", "第一集"),                    # 只有剧名 + 集数
    ("《念念安安》谁懂啊，《伪装直男》第二季来了", "第二季"),      # 只有剧名 + 季
    ("《鳄鱼缅北》1-149集全，一口气看完", "1-149集"),
    ("《清茶湖蓝》1-84集完整版观看教程来啦", "1-84集"),
    ("《三千年等一口将军气》1-98集完整版未删减", "1-98集"),
    ("全集78集一口气炫完", "全集78集"),                      # 前置"全集"
    ("《生化危机爆发夜》130分钟 来了", "130分钟"),              # 电影片长
    ("所有人给我去看这部韩剧！", "韩剧"),
    ("这部短剧太上头了", "短剧"),
    ("最新美剧推荐合集", "美剧"),
    ("更新至23集", "更新至"),
])
def test_blocks_film_and_short_drama(title, why):
    r = filters.blocked_reason(title)
    assert r, f"该拦却没拦: {title} (期望命中 {why})"
    assert "影视" in r or "短剧" in r


def test_blocks_by_weak_word_combination():
    """单个弱词不够, 两个以上才算 —— 这是防误伤的关键设计。"""
    assert filters.blocked_reason("这部剧剧情太上头了") is not None
    # 只有一个弱词时放行(可能是正常内容)
    assert filters.blocked_reason("一张很有剧情感的头像") is None


def test_blocks_piracy_slang():
    """盗版圈暗语: 无雾 = 无码。"无删减"同理。"""
    assert filters.blocked_reason("《伪装直男》无雾版") is not None
    assert filters.blocked_reason("某某电影未删减") is not None


# ---------------------------------------------------------------- 该拦: 文档搬运
@pytest.mark.parametrize("title", [
    "高性价比人生指南 共338页 pdf/epub电子版【可保存】",
    "人情世故指南.PDF电子版【10.15新版】",
    "速取！人情世故指南免费分享～pdf电子版",
    "2027考公资料合集自用整理（持续更新）",
    "立即估分！2026年成人高考真题及答案汇总",
    "某某大学考研真题题库",
    "某课程完整版讲义下载",
    "《高性价比人生指南》原文100页",              # 只有页数, 没有 pdf/资料
    "把人生开销算明白，这份三百多页的手册值得翻翻",   # 中文数字绕过
    "一百页的人生指南，电子版可下载",                # 中文百页
    "十几页的资料整理，建议收藏",                    # 中文十几页
])
def test_blocks_document_dump(title):
    assert filters.blocked_reason(title) is not None, f"该拦却没拦: {title}"


# ---------------------------------------------------------------- 不该拦(误伤保护)
@pytest.mark.parametrize("title,why", [
    ("200张+精选8k横屏超清动漫壁纸（高清无水印，可自取）", "壁纸豁免动漫"),
    ("2026新版《贫困证明模板》（word电子版可编辑可打印）", "模板豁免文档"),
    ("1000套+优质PPT模版（免费下载/可修改）", "模板"),
    ("2026新版学生《实习证明》模板｜word版可下载打印", "模板"),
    ("2026年个人借条模板word（电子版可下载编辑）", "模板"),
    ("700+中文字体无偿分享（可自取下载安装）", "字体"),
    ("小众宝藏！Folia 音乐播放器，沉浸式歌词效果", "软件"),
    ("最近爆火的【刺绣打字机】直达链接", "工具"),
    ("你的隐藏天赋测试入口（附链接）", "测试"),
    ("2027国考岗位表下载！（35691人）", "岗位表不算文档搬运"),
    ("手机技巧设置大全 免费学习资源分享", "单靠'大全'不够"),
    ("最新小鼻嘎拼豆图纸合集（900张图纸）", "图纸"),
    ("身高差模拟器教程入口分享", "教程"),
    ("2026全年高清日历台历计划表模板", "模板"),
    ("翻到第一页看看这份攻略", "第一页是正常表述, 不是文档搬运"),
])
def test_does_not_block_normal_topics(title, why):
    r = filters.blocked_reason(title)
    assert r is None, f"误伤了({why}): {title} → {r}"


def test_doc_strong_word_beats_template_exemption():
    """标题里明写"电子书/资料包"就是搬运, 不能靠加个"模板"洗白。"""
    assert filters.blocked_reason("电子书模板") is not None
    assert filters.blocked_reason("资料包合集") is not None


# ------------------------------------------------------- 该拦: 盗版站 / 破解(按资源本身判)
@pytest.mark.parametrize("title,why", [
    ("Zlibrary访问地址实测与使用建议", "zlibrary"),           # 号3封号当天的真实标题
    ("Z-Library最新镜像站整理", "z-library"),
    ("鸠摩搜书怎么用？电子书搜索教程", "鸠摩搜书"),
    ("人人影视又回来了", "人人影视"),
    ("茶杯狐资源站入口", "茶杯狐"),
    ("librarygenesis 无空格写法也要拦", "去空格后匹配"),
    ("Anna's Archive 使用指南", "annas archive"),
])
def test_blocks_piracy_site(title, why):
    """盗版站判定**不看标题措辞** —— 换一百种说法都躲不掉(2026-11-20 号3封号复盘)。"""
    r = filters.blocked_reason(title)
    assert r, f"该拦却没拦: {title} (期望命中 {why})"
    assert "盗版" in r


@pytest.mark.parametrize("title", [
    "某软件注册机下载",
    "这款游戏keygen获取方法",
    "破解补丁使用教程",
    "序列号生成器分享",
])
def test_blocks_crack_strong(title):
    assert filters.blocked_reason(title) is not None, f"该拦却没拦: {title}"


def test_crack_weak_needs_two():
    """单个"破解/绿色版"放行 —— "绿色版"在软件站是"免安装"的中性说法, 单杀会误伤。"""
    assert filters.blocked_reason("这个软件有绿色版吗") is None
    assert filters.blocked_reason("完全破解的软件") is None
    # 两个弱词组合才拦
    assert filters.blocked_reason("绿色版免安装 破解版") is not None


def test_piracy_not_swallowed_by_doc_rule():
    """命中盗版站时, 原因要是"盗版资源站", 不能报成普通的"文档搬运"。"""
    r = filters.blocked_reason("Zlibrary 电子书下载")
    assert r is not None
    assert "盗版" in r
    assert "文档" not in r


@pytest.mark.parametrize("title", [
    "Word贫困证明模板（电子版可下载）",
    "200张+精选8k横屏超清动漫壁纸",
    "某正规软件使用教程",
])
def test_piracy_rule_does_not_false_positive(title):
    """新增的盗版/破解层不能误伤这三条已验证的正常稿。"""
    assert filters.blocked_reason(title) is None, f"误伤: {title} → {filters.blocked_reason(title)}"


# ---------------------------------------------------------------- 配置
def test_switch_off_disables_everything(monkeypatch):
    monkeypatch.setattr(settings, "block_content", False)
    assert filters.blocked_reason("最新短剧 1-68集全集") is None


def test_extra_words_block(monkeypatch):
    monkeypatch.setattr(settings, "block_extra", "网盘破解,盗版")
    assert filters.blocked_reason("某某网盘破解版") is not None
    assert "BLOCK_EXTRA" in filters.blocked_reason("盗版软件合集")


def test_allow_list_wins(monkeypatch):
    """白名单优先级最高 —— 词表误伤时靠它救单条。"""
    t = "《家有儿女》这类短剧合集"
    assert filters.blocked_reason(t) is not None
    monkeypatch.setattr(settings, "block_allow", "家有儿女")
    assert filters.blocked_reason(t) is None


def test_empty_title_passes():
    assert filters.blocked_reason("") is None
    assert filters.blocked_reason(None) is None


# ---------------------------------------------------------------- 统计
def test_summarize_groups_by_reason():
    got = filters.summarize([
        "最新短剧 1-68集",           # 影视
        "某PDF电子书",              # 文档
        "1000套PPT模板",            # 放行
    ])
    assert got.get("影视/短剧类内容") == 1
    assert got.get("文档/资料搬运类内容") == 1
    assert sum(got.values()) == 2


def test_summarize_does_not_split_piracy_by_site():
    """盗版原因串带 " —— 平台处罚重灾区", 统计 key 必须收敛成一类, 不能按站点被拆散。"""
    got = filters.summarize([
        "Zlibrary访问地址实测",
        "鸠摩搜书怎么用",
        "人人影视回归",
    ])
    assert got.get("盗版资源站内容") == 3, got


# ---------------------------------------------------------------- 接入点
def test_decider_writes_block_not_note(monkeypatch):
    """命中红线必须写 `blocks`(硬拦), 不能写 `notes`。

    ★ 写 notes 是"这轮先让一让", 配额填不满时会被放出来 —— 而这类内容是
      侵权投诉重灾区, 不能因为今天没货就发。
    """
    from pipeline import decider
    from sources.redian_source import Candidate

    cd = Candidate(article_id=999001, title="最新短剧 1-68集全集",
                   url="https://mp.weixin.qq.com/s/x", author="a", content="x",
                   publish_at="", pan_urls=[],
                   my_pan_urls=["https://pan.quark.cn/s/abc"],
                   res_key="k999", score=99.0, origin="redian")
    monkeypatch.setattr(decider, "list_candidates", lambda **kw: [cd])
    ds = decider.evaluate(days=7, pool=10)
    assert len(ds) == 1
    assert any("影视" in b for b in ds[0].blocks), ds[0].blocks
    assert ds[0].action == "skip"


def test_runner_refuses_without_my_link():
    """没有我方盘链的资源稿, 手工 run 也必须拒绝(不能白写/替别人引流)。"""
    from pipeline import runner
    from sources.redian_source import Candidate

    cd = Candidate(article_id=999003, title="正常资源分享", url="u", author="",
                   content="x", publish_at="", pan_urls=[], my_pan_urls=[],
                   res_key="k", score=90.0, origin="redian")
    with pytest.raises(RuntimeError, match="没有我方可用网盘链接"):
        runner.process(cd)


def test_runner_process_refuses_blocked_topic(monkeypatch):
    """`main.py run` 走 batch() 直接拿候选, **不经过 decider** —— 出稿层必须自己拦。"""
    from pipeline import runner
    from sources.redian_source import Candidate

    cd = Candidate(article_id=999002, title="某PDF电子书 338页",
                   url="u", author="", content="x", publish_at="", pan_urls=[],
                   my_pan_urls=["p"], res_key="k", score=90.0, origin="redian")
    out = runner.process(cd)
    assert out == [], "命中红线的稿不该出"


def test_runner_allows_when_explicitly_forced(monkeypatch):
    """手工强制出稿时留后门(allow_blocked), 但不能是默认行为。"""
    import inspect

    from pipeline import runner

    sig = inspect.signature(runner.process)
    assert sig.parameters["allow_blocked"].default is False
