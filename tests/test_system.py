# -*- coding: utf-8 -*-
"""系统层测试：归一化 / 存储 / 分析 / Agent。

归一化的用例取**真实的云端响应结构**（含 base64 字段），非编造。
"""

from __future__ import annotations

import base64

import pytest

from qqdrive.models.entities import (
    RESOLVE_OK,
    Channel,
    Feed,
    ResourceLink,
)
from qqdrive.services.analyzer import analyze_guild
from qqdrive.services.normalize import (
    decode_b64,
    extract_links,
    normalize_boards,
    normalize_channel_search,
    normalize_feeds,
)
from qqdrive.store.repository import Store


# --- base64 字段（云端真实形态）---

def test_decode_b64_channel_name():
    assert decode_b64(base64.b64encode("视频素材".encode()).decode()) == "视频素材"


def test_decode_b64_passthrough_on_plain():
    assert decode_b64("普通文本") == "普通文本"
    assert decode_b64("") == ""
    assert decode_b64(None) == ""


# --- 频道搜索（云端原始形状）---

def test_normalize_channel_search_raw_shape():
    name_b64 = base64.b64encode("夸克网盘资源馆".encode()).decode()
    data = {"tabContentResult": {"resultItems": [
        {"id": "627586724049914461", "name": name_b64}]}}
    chans = normalize_channel_search(data)
    assert len(chans) == 1
    assert chans[0].guild_id == "627586724049914461"
    assert chans[0].name == "夸克网盘资源馆"


def test_normalize_channel_search_cli_shape():
    data = {"channels": [{"guild_id": "1", "name": "x", "member_count": 5}]}
    chans = normalize_channel_search(data)
    assert chans[0].member_count == 5


# --- 版块（云端嵌套 + base64）---

def test_normalize_boards_raw_shape():
    n = base64.b64encode("影视剧集".encode()).decode()
    data = {"guildInfoList": [{"guildId": "G1",
                               "channelList": [{"channelId": "C1", "channelName": n}]}]}
    boards = normalize_boards(data, "G1")
    assert len(boards) == 1
    assert boards[0].channel_id == "C1"
    assert boards[0].name == "影视剧集"


def test_normalize_boards_cli_shape():
    data = {"channels": [{"channel_id": "C9", "name": "全部"}]}
    assert normalize_boards(data, "G")[0].name == "全部"


# --- 帖子（MCP 完整形状 vs CLI 截断形状）---

def _mcp_feed():
    return {
        "id": "B_1", "feedType": 2, "createTime": "1791644743",
        "poster": {"id": "U1", "nick": "作者"},
        "channelInfo": {"name": "帖子广场", "sign": {"guildId": "G1", "channelId": "C1"}},
        "title": {"contents": [{"type": 1, "textContent": {"text": "标题"}}]},
        "contents": {"contents": [
            {"type": 1, "textContent": {"text": "正文 "}},
            {"type": 3, "urlContent": {"displayText": "夸克网盘分享", "type": 10,
                                       "url": "https://pan.quark.cn/s/abc123"}},
        ]},
        "images": [{}],
    }


def test_normalize_mcp_feed_is_complete():
    feeds = normalize_feeds({"feeds": [_mcp_feed()]})
    assert len(feeds) == 1
    f = feeds[0]
    assert f.feed_id == "B_1"
    assert f.feed_type == 2
    assert f.author == "作者"
    assert f.guild_id == "G1"
    assert f.channel_id == "C1"
    # 纯协议列表已含正文与链接 → 视为已取详情
    assert f.detail_fetched is True
    assert "正文" in f.content


def test_normalize_cli_feed_needs_detail():
    data = {"feeds": [{"feed_id": "B_2", "title": "t", "content_snippet": "截断…",
                       "create_time_raw": 1}]}
    f = normalize_feeds(data)[0]
    assert f.detail_fetched is False        # CLI 列表是摘要 → 仍需详情
    assert f.feed_type == 0                 # CLI 列表不返回 feed_type


# --- 链接抽取 ---

def test_extract_links_hyperlink():
    f = Feed(feed_id="B_1", guild_id="G1", raw=_mcp_feed())
    links = extract_links(f)
    assert [l.kind for l in links] == ["hyperlink"]
    assert links[0].raw == "https://pan.quark.cn/s/abc123"
    assert links[0].pan_type == "quark"


def test_extract_links_kouling_anchored_only():
    """只有锚定引导词的中文串才收 —— 否则普通标题会被整段误收。"""
    noisy = Feed(feed_id="B_3", guild_id="G1",
                 title="《仙剑奇侠传1-3》｜ 仙侠传奇",
                 content="李逍遥为救婶婶踏上仙灵岛，与女娲后人赵灵儿结缘")
    assert [l for l in extract_links(noisy) if l.kind == "kouling"] == []

    real = Feed(feed_id="B_4", guild_id="G1",
                title="喜剧之王（2026）", content="夸↓ 祄并另森二并闭里枫及次汢")
    kous = [l for l in extract_links(real) if l.kind == "kouling"]
    assert len(kous) == 1
    assert kous[0].raw == "祄并另森二并闭里枫及次汢"


# --- 存储层幂等 ---

@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    yield s
    s.close()


def test_store_feed_upsert_is_idempotent(store):
    f = Feed(feed_id="B_1", guild_id="G1", title="t1")
    assert store.upsert_feeds([f]) == (1, 0)
    f2 = Feed(feed_id="B_1", guild_id="G1", title="t2")
    assert store.upsert_feeds([f2]) == (0, 1)
    assert store.list_feeds()[0].title == "t2"


def test_store_detail_flag_not_downgraded(store):
    """已取详情的帖子，不该被后续的列表写入降级回去。"""
    store.upsert_feeds([Feed(feed_id="B_1", guild_id="G1", detail_fetched=True,
                             content="完整正文")])
    store.upsert_feeds([Feed(feed_id="B_1", guild_id="G1", detail_fetched=False)])
    f = store.list_feeds()[0]
    assert f.detail_fetched is True
    assert f.content == "完整正文"      # 正文不被空值覆盖


def test_store_links_dedup(store):
    l1 = ResourceLink(feed_id="B_1", guild_id="G1", kind="kouling", raw="X")
    store.upsert_links([l1])
    l2 = ResourceLink(feed_id="B_1", guild_id="G1", kind="kouling", raw="X",
                      resolve_status=RESOLVE_OK, share_url="S")
    store.upsert_links([l2])
    rows = store.list_links()
    assert len(rows) == 1 and rows[0].share_url == "S"


def test_store_rate_probe(store):
    run = store.start_run("G1")
    run.list_requests, run.rate_limited = 5, 1
    store.finish_run(run)
    probe = store.rate_probe(hours=1)
    assert probe["requests"] == 5 and probe["rate_limited_153"] == 1


# --- 分析 ---

def test_analyze_guild(store):
    store.upsert_channel(Channel(guild_id="G1", name="测试频道"))
    store.upsert_feeds([
        Feed(feed_id="B_1", guild_id="G1", author="A", title="《X》全集",
             content="长" * 100, feed_type=1, images=1, create_time=1700000000),
        Feed(feed_id="B_2", guild_id="G1", author="A", title="《Y》更新",
             feed_type=1, create_time=1700003600),
    ])
    store.upsert_links([
        ResourceLink(feed_id="B_1", guild_id="G1", kind="hyperlink",
                     pan_type="quark", raw="u", resolve_status=RESOLVE_OK),
    ])
    p = analyze_guild(store, "G1")
    assert p.feeds_total == 2
    assert p.authors_total == 1
    assert p.author_concentration == 1.0
    assert p.with_image_ratio == 0.5
    assert p.links.total == 1 and p.links.resolved == 1
    assert any("分发" in s or "社区" in s for s in p.insights)


def test_analyze_empty_guild(store):
    p = analyze_guild(store, "NOPE")
    assert p.feeds_total == 0
    assert p.insights and "请先执行采集" in p.insights[0]


# --- Agent ---

def test_agent_tool_registry_is_read_only():
    """Phase 1 的工具面必须**全只读**。

    判定看 `read_only` 标志，不看名字 —— 名字里带 comment 的
    `backfill_comments` 是读评论，不是发评论。
    """
    from qqdrive.agent.builtin_tools import build_registry
    reg = build_registry()
    assert reg.names()
    for name in reg.names():
        spec = reg.get(name)
        assert spec is not None and spec.read_only is True, f"{name} 不是只读"

    # 明确的写操作不该出现在工具面上
    banned = ("publish-feed", "publish_feed", "do-comment", "do-reply",
              "del-feed", "alter-feed", "move-feed")
    assert not (set(banned) & set(reg.names()))


def test_tool_registry_rejects_unknown():
    import asyncio
    from qqdrive.agent.tools import ToolRegistry
    reg = ToolRegistry()
    r = asyncio.run(reg.call("nope", None))
    assert r.ok is False and "未注册" in r.error


# --- 频道质量评级 ---

def test_quality_high_link_rate_is_grade_a():
    from qqdrive.services.quality import Grade, rate_channel
    q = rate_channel("G", "资源号", feeds=40, feeds_with_link=40, links=40,
                     links_attempted=0, links_resolved=0)
    assert q.grade is Grade.A
    assert q.is_resource_channel is True


def test_quality_pending_links_do_not_downgrade():
    """回归：**还没尝试解析**不能说成"解析失败"。

    2026-10-11 实测踩过：分母用了全部线索，导致 510 条 pending 把
    100% 含线索率的好频道误降到 C 档。
    """
    from qqdrive.services.quality import Grade, rate_channel
    q = rate_channel("G", "资源号", feeds=40, feeds_with_link=40, links=40,
                     links_attempted=0, links_resolved=0)
    assert q.grade is Grade.A, "pending 不该触发降档"
    assert "尚未尝试解析" in q.reason


def test_quality_low_resolve_rate_downgrades_when_attempted():
    """已尝试且成功率低，才该降档。"""
    from qqdrive.services.quality import Grade, rate_channel
    q = rate_channel("G", "死链条", feeds=40, feeds_with_link=30, links=30,
                     links_attempted=20, links_resolved=2)
    assert q.grade is Grade.C
    assert "疑似死链" in q.reason


def test_quality_small_sample_unknown():
    from qqdrive.services.quality import Grade, rate_channel
    q = rate_channel("G", "新号", feeds=3, feeds_with_link=3, links=3,
                     links_attempted=0, links_resolved=0)
    assert q.grade is Grade.UNKNOWN


def test_quality_non_resource_channel_is_d():
    from qqdrive.services.quality import Grade, rate_channel
    q = rate_channel("G", "闲聊群", feeds=40, feeds_with_link=1, links=1,
                     links_attempted=1, links_resolved=1)
    assert q.grade is Grade.D
    assert q.is_resource_channel is False


# --- 评论承载（第四种方式，2026-10-11 实测）---

#: 真实评论 content（base64），解码后是「我用夸克网盘给你分享了…」
_REAL_COMMENT_1 = ("CpEBCAESABqKAQqHAeaIkeeUqOWkuOWFi+e9keebmOe7meS9oOWIhuS6q+S6huOAjEQg"
                   "5paX44CN77yM54K55Ye76ZO+5o6l5oiW5aSN5Yi25pW05q615YaF5a6577yM5omT5byA"
                   "44CM5aS45YWLQVBQ44CN5Y2z5Y+v6I635Y+W44CCCi9+MDdmNjNhcGpjYn46Lw==")


def test_decode_comment_content_base64():
    from qqdrive.services.normalize import decode_comment_content
    text = decode_comment_content(_REAL_COMMENT_1)
    assert "我用夸克网盘给你分享了" in text
    assert "/~07f63apjcb~:/" in text


def test_decode_comment_content_passthrough_plain():
    from qqdrive.services.normalize import decode_comment_content
    assert decode_comment_content("普通评论") == "普通评论"
    assert decode_comment_content("") == ""


def test_normalize_comments_raw_shape():
    from qqdrive.services.normalize import normalize_comments
    data = {"vecComment": [{"id": "c_1", "content": _REAL_COMMENT_1,
                            "createTime": "1791648233",
                            "postUser": {"nick": "某人"}}]}
    cs = normalize_comments(data)
    assert len(cs) == 1
    assert cs[0]["author"] == "某人"
    assert "/~07f63apjcb~:/" in cs[0]["text"]


def test_extract_links_from_comments():
    """正文没线索时，评论就是资源所在 —— 被判'非资源号'的频道多半栽在这。"""
    from qqdrive.services.normalize import (extract_links_from_comments,
                                            normalize_comments)
    data = {"vecComment": [{"id": "c_1", "content": _REAL_COMMENT_1}]}
    feed = Feed(feed_id="B_9", guild_id="G1")
    links = extract_links_from_comments(normalize_comments(data), feed)
    assert len(links) == 1
    assert links[0].kind == "comment_kouling"
    # ASCII 正则捕获到 ~ 为止；后面的 `:/` 由 kouling.derive_fields 补回
    assert links[0].raw == "/~07f63apjcb~"


def test_extract_links_from_comments_empty():
    from qqdrive.services.normalize import extract_links_from_comments
    assert extract_links_from_comments([], Feed(feed_id="B", guild_id="G")) == []


# --- 存储迁移 ---

def test_store_migration_adds_later_column(tmp_path):
    """老库没有后加的列时，Store 应自动补上而不是报错。"""
    import sqlite3
    from qqdrive.store.repository import Store
    db = tmp_path / "old.db"
    # 模拟"老版本建的库"：有基础列，但缺后加的 comment_requests
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE collect_run (
        id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, started_at INTEGER NOT NULL,
        finished_at INTEGER, list_requests INTEGER NOT NULL DEFAULT 0,
        detail_requests INTEGER NOT NULL DEFAULT 0, feeds_new INTEGER NOT NULL DEFAULT 0,
        feeds_updated INTEGER NOT NULL DEFAULT 0, rate_limited INTEGER NOT NULL DEFAULT 0,
        errors_json TEXT NOT NULL DEFAULT '[]')""")
    con.commit()
    con.close()

    s = Store(str(db))          # 应触发迁移
    try:
        run = s.start_run("G1")
        run.comment_requests = 3
        s.finish_run(run)        # 不报 no such column
        assert s.rate_probe(hours=1)["requests"] == 3
    finally:
        s.close()


# --- 发帖形式分析 ---

def test_mask_kouling_hides_tokens():
    """模板里不该出现具体口令 —— 否则同一模板会因口令不同而被拆成无数条。"""
    from qqdrive.services.format_analysis import mask_kouling
    assert mask_kouling("斗破苍穹 夸↓ 亝并并三三并闭侬七哦斯忛") == "斗破苍穹 夸↓{口令}"
    assert mask_kouling("雷霆令 跨壳：亝词一另三并闭木无") == "雷霆令 跨壳{口令}"
    assert mask_kouling("链接 /~07f63apjcb~:/") == "链接 {口令}"


def test_platform_default_titles_filtered():
    """平台自动填的标题不是"人写的模板"，必须排除。"""
    from qqdrive.services.format_analysis import is_platform_default
    assert is_platform_default("分享图片") is True
    assert is_platform_default("向你分享了一个小游戏") is True
    assert is_platform_default("") is True
    assert is_platform_default("《仙剑奇侠传》") is False


def test_parse_title_slots():
    from qqdrive.services.format_analysis import parse_title_slots
    s = parse_title_slots("【韩剧】我的大叔 【2K单集2~3G内封简中字幕】")
    assert s.category == "韩剧"
    assert "2K" in s.specs
    assert s.name == "我的大叔"


def test_parse_title_slots_status_and_guide():
    from qqdrive.services.format_analysis import parse_title_slots
    s = parse_title_slots("死有对证 4K 全25集 已完结 国粤双语TVB最新法医剧")
    assert "4K" in s.specs
    assert s.status
    s2 = parse_title_slots("兰香如故  夸↓ 祄二已词枫并闭木提及无汢")
    assert s2.guide == "夸↓"
    assert s2.name == "兰香如故"


def test_slot_stats_reports_ratios():
    from qqdrive.services.format_analysis import slot_stats
    feeds = [
        Feed(feed_id="1", guild_id="G", author="A", title="[韩剧]我的大叔 4K 完结"),
        Feed(feed_id="2", guild_id="G", author="B", title="斗破苍穹 夸↓ 某口令"),
    ]
    st = slot_stats(feeds)
    assert st["posts"] == 2
    assert st["with_spec_ratio"] == 0.5      # 只有第一条带 4K
    assert st["with_guide_ratio"] == 0.5
    assert st["with_category_ratio"] == 0.5
    assert "4K" in st["top_specs"]


def test_analyze_formats_ranks_by_authors_not_posts(tmp_path):
    """★ 排序必须按作者数 —— 否则一个人刷帖就能霸榜。"""
    from qqdrive.services.format_analysis import analyze_formats
    store = Store(str(tmp_path / "f.db"))
    try:
        # 作者 A 刷 10 条同形式；作者 B/C/D 各发 1 条另一种形式
        feeds = [Feed(feed_id=f"a{i}", guild_id="G", author="刷帖的人",
                      title=f"片子{i} 4K 完结") for i in range(10)]
        feeds += [Feed(feed_id=f"b{i}", guild_id="G", author=f"作者{i}",
                       title=f"【剧集】片子{i}") for i in range(3)]
        store.upsert_feeds(feeds)
        rep = analyze_formats(store, "G")
    finally:
        store.close()
    # 3 个不同作者的形式应排在 1 个作者刷 10 条的形式前面
    assert rep.forms[0].authors >= 3, rep.forms[0]
    assert rep.forms[0].posts == 3


def test_analyze_formats_empty(store):
    from qqdrive.services.format_analysis import analyze_formats
    rep = analyze_formats(store, "NOPE")
    assert rep.feeds == 0 and rep.notes


# --- 夸克转存：可用性判据（2026-10-11 实测踩坑的回归）---

def test_is_usable_item_rejects_torrent():
    """★ 回归：搜索命中的 7 条全是 .torrent 种子，被当成"盘里已有"，
    结果跳过转存、把 0 字节种子建成分享链发出去。"""
    from qqdrive.services.quark import is_usable_item
    assert is_usable_item({"file_name": "兰香如故[...].torrent", "file_type": 1,
                           "size": 0}) is False
    assert is_usable_item({"file_name": "说明.txt", "file_type": 1,
                           "size": 100}) is False


def test_is_usable_item_rejects_ad_and_small_files():
    from qqdrive.services.quark import is_usable_item
    assert is_usable_item({"file_name": "请先看这个.mp4", "file_type": 1,
                           "size": 10 ** 8}) is False
    assert is_usable_item({"file_name": "电影.mkv", "file_type": 1,
                           "size": 1024}) is False          # 小于 1MiB
    assert is_usable_item({"file_name": "推广教程.mp4", "file_type": 1,
                           "size": 10 ** 8}) is False


def test_is_usable_item_accepts_real_content():
    from qqdrive.services.quark import is_usable_item
    assert is_usable_item({"file_name": "我的大叔", "file_type": 0}) is True
    assert is_usable_item({"file_name": "电影.mkv", "file_type": 1,
                           "size": 2 * 1024 ** 3}) is True


def test_parse_share_url():
    from qqdrive.services.quark import parse_share_url
    assert parse_share_url("https://pan.quark.cn/s/5eb013b7bfce") == ("5eb013b7bfce", "")
    assert parse_share_url("https://pan.quark.cn/s/abc123?pwd=k9m2") == ("abc123", "k9m2")


def test_parse_share_url_rejects_garbage():
    import pytest
    from qqdrive.services.quark import QuarkError, parse_share_url
    with pytest.raises(QuarkError):
        parse_share_url("https://example.com/x")


def test_quark_drive_requires_cookie():
    import pytest
    from qqdrive.services.quark import QuarkAuthError, QuarkDrive
    with pytest.raises(QuarkAuthError):
        QuarkDrive("")


# --- 频道匹配 ---

def test_classify_channel_from_name():
    """频道名比帖子标题可靠 —— 这是本项目实际可用的分类信号。"""
    from qqdrive.services.matching import classify_channel
    assert classify_channel("四六级资料分享") == "学习资料"
    assert classify_channel("红果短剧免费看") == "短剧"
    assert classify_channel("二次元动漫资源库") == "动漫"
    assert classify_channel("夸克网盘影视4k专区") == "影视"
    assert classify_channel("夸克网盘资源共享站") == "网盘综合"
    assert classify_channel("某个没听过的名字") == "未分类"


def test_classify_content_is_weak_by_design():
    """如实记录：资源标题基本判不出类别（实测 76% 落到「其他」）。

    这条测试是**防止未来有人误以为它能用**。
    """
    from qqdrive.services.matching import classify_content
    assert classify_content("闪电侠") == "其他"          # 是电影，但标题没说
    assert classify_content("G 诡秘之主 特别篇（2026）") == "其他"
    # 只有标题里明说了才判得出
    assert classify_content("【韩剧】我的大叔") == "韩剧"


def test_suggest_targets_falls_back_to_generic(tmp_path):
    """资源判不出类别时，兜底推「网盘综合」号，而不是不给建议。"""
    from qqdrive.services.matching import suggest_targets
    store = Store(str(tmp_path / "m.db"))
    try:
        store.upsert_channel(Channel(guild_id="G1", name="夸克网盘资源共享站"))
        store.upsert_feeds([Feed(feed_id=f"f{i}", guild_id="G1",
                                 author=f"A{i}", title=f"片子{i}")
                            for i in range(12)])
        r = suggest_targets(store, "闪电侠", ["G1"])
    finally:
        store.close()
    assert r["classified_as"] == "其他"
    assert r["matched_by"].startswith("兜底")
    assert r["candidates"] and r["candidates"][0]["guild_id"] == "G1"


# --- 拟稿器 ---

def test_compose_guide_style():
    from qqdrive.services.composer import compose
    d = compose("我的大叔", "https://pan.quark.cn/s/abc", "", style="guide")
    assert d.title == "我的大叔"
    assert "https://pan.quark.cn/s/abc" in d.content
    assert d.feed_type == 2          # 有标题 → 长贴


def test_compose_with_passcode_and_specs():
    from qqdrive.services.composer import compose
    d = compose("兰香如故", "https://pan.quark.cn/s/x", "k9m2",
                style="full", specs=("4K", "HDR"))
    assert "4K" in d.title and "HDR" in d.title
    assert "提取码：k9m2" in d.content


def test_compose_rejects_missing_link():
    from qqdrive.services.composer import compose
    d = compose("某资源", "", style="minimal")
    assert any("没有分享链" in n for n in d.notes)


def test_weighted_len_matches_platform_rule():
    """平台口径：中文=1，英文/数字=0.5。"""
    from qqdrive.services.composer import weighted_len
    assert weighted_len("中文四字") == 4.0
    assert weighted_len("abcd") == 2.0
    assert weighted_len("中a") == 1.5


# --- 发布护栏（本项目第一个写操作，护栏必须钉死）---

def test_publish_guard_blocks_non_whitelisted():
    from qqdrive.services.publisher import PublishGuard
    g = PublishGuard(allowed_guilds={"OURS"}, daily_limit_per_target=5)
    assert g.check("OURS", "C1") == ""
    reason = g.check("SOMEONE_ELSE", "C1")
    assert reason and "白名单" in reason


def test_publish_guard_empty_whitelist_blocks_everything():
    """白名单为空 = 拒绝一切 —— 配置忘了改不该变成"发到别人频道"。"""
    from qqdrive.services.publisher import PublishGuard
    g = PublishGuard(allowed_guilds=set())
    assert g.check("ANY", "ANY") != ""


def test_publish_guard_daily_limit():
    from qqdrive.services.publisher import PublishGuard
    g = PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=2)
    g.record("G", "C"); g.record("G", "C")
    assert g.check("G", "C") != ""
    assert g.check("G", "OTHER") == ""      # 不同目标不互相影响


def test_publish_args_shape_matches_measured():
    """★ 回归：publish_feed 的实参是三层结构，jsonFeed 必须是**字符串**。"""
    import json
    from qqdrive.channels.mcp_args import build_mcp_args, mcp_tool_name
    assert mcp_tool_name("publish-feed") == "publish_feed"
    a = build_mcp_args("publish-feed", {
        "guild_id": "G1", "channel_id": "C1", "title": "T", "content": "行1\n行2",
        "feed_type": 2})
    assert set(a) == {"client_content", "feed", "jsonFeed"}
    assert isinstance(a["jsonFeed"], str)          # ← 字符串，不是对象
    assert a["feed"]["channelInfo"]["sign"] == {"channel_id": "C1", "guild_id": "G1"}
    jf = json.loads(a["jsonFeed"])
    assert jf["feed_type"] == 2
    assert jf["title"]["contents"][0]["text_content"]["text"] == "T"
    assert len(jf["contents"]["contents"]) == 2    # 两行 → 两段
    assert isinstance(jf["patternInfo"], str)


# --- 发布去重（实测暴露：连跑几轮后频道里出现重复帖）---

def test_resource_key_collapses_variants():
    from qqdrive.services.composer import resource_key as K
    assert K("兰香如故") == K("兰香如故 全47集 4K")
    assert K("葬送的芙莉莲") == K("葬送的芙莉莲 4K 内封")
    assert K("给你梦想") == K("给你梦想 1080P 超清 中字")
    assert K("战栗杀机") == K("动漫 战栗杀机")       # 类别词前缀
    assert K("罗马假日") == K("《罗马假日》")


def test_resource_key_does_not_collide_different():
    """★ 保守的关键：不同资源绝不能撞键 —— 撞了会让真资源永不发布。"""
    from qqdrive.services.composer import resource_key as K
    names = ["兰香如故", "葬送的芙莉莲", "给你梦想", "战栗杀机",
             "罗马假日", "我的大叔", "功夫女足"]
    keys = [K(n) for n in names]
    assert len(set(keys)) == len(names), f"撞键: {keys}"
    assert all(keys), "不能归一化成空串"


def test_resource_key_empty():
    from qqdrive.services.composer import resource_key
    assert resource_key("") == ""
    assert resource_key("   ") == ""


def test_store_publish_dedup(tmp_path):
    from qqdrive.services.composer import resource_key
    store = Store(str(tmp_path / "p.db"))
    try:
        k = resource_key("兰香如故")
        assert store.was_published("G", "C", k) is False
        store.record_publish("G", "C", k, resource_name="兰香如故", feed_id="B_1")
        assert store.was_published("G", "C", k) is True
        # 不同目标互不影响
        assert store.was_published("G", "OTHER", k) is False
        assert store.was_published("OTHER", "C", k) is False
    finally:
        store.close()


async def test_publisher_skips_duplicate(tmp_path):
    """同一个资源第二次发布应被跳过，且标记为 duplicated（不是失败）。"""
    from qqdrive.channels.base import BaseChannelClient
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher

    class Fake(BaseChannelClient):
        name = "fake"
        def __init__(self): self.calls = 0
        async def call(self, action, arguments):
            self.calls += 1
            return {"feed_id": f"B_{self.calls}", "share_url": "https://x"}

    store = Store(str(tmp_path / "p.db"))
    fake = Fake()
    try:
        pub = Publisher(store, fake, PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=9))
        d = compose("兰香如故", "https://pan.quark.cn/s/1", style="guide")
        r1 = await pub.publish("G", "C", d)
        r2 = await pub.publish("G", "C", d)
        assert r1.ok and r1.duplicated is False
        assert r2.ok is False and r2.duplicated is True
        assert fake.calls == 1, "第二次不该真的调用发布接口"
        # ⚠️ 单号模式**没有号名**（空串），日志就不打 `[号名]` 前缀 ——
        #    打出来既噪音，又容易让人误以为"多号已启用"。
        assert r1.account == ""
    finally:
        store.close()


def test_dedup_is_per_channel_not_global():
    """★ 需求方明确：**单个频道内去重，不同频道可以发相同资源**。

    去重键是 (guild_id, channel_id, resource_key)，不是全局 resource_key。
    """
    import tempfile, os
    from qqdrive.services.composer import resource_key
    d = tempfile.mkdtemp()
    store = Store(os.path.join(d, "x.db"))
    try:
        k = resource_key("兰香如故")
        store.record_publish("G1", "C1", k)
        assert store.was_published("G1", "C1", k) is True
        # 同频道不同版块 → 可以发
        assert store.was_published("G1", "C2", k) is False
        # 不同频道 → 可以发
        assert store.was_published("G2", "C1", k) is False
        assert store.was_published("G2", "C2", k) is False
    finally:
        store.close()


# --- 发布防护：版块黑名单 + 熔断（2026-10-11 外部投放实测暴露）---

async def test_publisher_blocks_permission_denied_target(tmp_path):
    """★ 回归：版块「暂无权限」应记入黑名单，之后不再重复撞。

    实测：夸克网盘资源共享社区 / 「夸克资源」版块 → `当前暂无权限`。
    版块列表接口**不返回权限信息**，只能撞一次记一次。
    """
    from qqdrive.channels.base import BaseChannelClient
    from qqdrive.core.errors import ChannelError
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher

    class Denied(BaseChannelClient):
        name = "denied"
        def __init__(self): self.publish_calls = 0
        async def call(self, action, arguments):
            # ⚠️ 必须**分开应答**：入群查询是 2026-10-16 加的"账号没入群"判别，
            #    它成功返回"号在群里"才说明这是**版块级**拒绝（该拉黑）。
            if action == "get-my-join-guild-info":
                return {"msgRspSortGuilds": [{"uint64GuildId": "G"}]}
            self.publish_calls += 1
            raise ChannelError("当前暂无权限")

    store = Store(str(tmp_path / "p.db"))
    fake = Denied()
    try:
        pub = Publisher(store, fake, PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        d = compose("某资源", "https://pan.quark.cn/s/1", style="minimal")
        r1 = await pub.publish("G", "C", d)
        assert r1.ok is False and r1.blocked is True
        assert fake.publish_calls == 1
        assert store.is_blocked("G", "C")

        # 第二次直接走黑名单，不该再发请求
        d2 = compose("另一个资源", "https://pan.quark.cn/s/2", style="minimal")
        r2 = await pub.publish("G", "C", d2)
        assert r2.blocked is True
        assert fake.publish_calls == 1, "记了黑名单后不该再发请求"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_publisher_does_not_block_when_account_not_joined(tmp_path):
    """★ 「暂无权限」但**发帖号不在频道里** ⇒ 绝不拉黑版块。

    回归点（2026-10-16 实测）：QQ 对"版块永久不可发"和"你这个号没入群"回的是
    **同一句话** `当前暂无权限`。多号轮换把两个未入群的号推上来后，
    21:14–21:20 一轮**误拉黑 9 个好版块** —— 之后这些版块再也不会被选中，
    而版块本身是好的（补齐入群就能发）。
    """
    from qqdrive.channels.base import BaseChannelClient
    from qqdrive.core.errors import ChannelError
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher

    class NotJoined(BaseChannelClient):
        name = "not-joined"
        def __init__(self): self.publish_calls = 0
        async def call(self, action, arguments):
            if action == "get-my-join-guild-info":
                return {"msgRspSortGuilds": [{"uint64GuildId": "OTHER"}]}
            self.publish_calls += 1
            raise ChannelError("当前暂无权限")

    store = Store(str(tmp_path / "p.db"))
    fake = NotJoined()
    try:
        pub = Publisher(store, fake,
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        d = compose("某资源", "https://pan.quark.cn/s/1", style="minimal")
        r1 = await pub.publish("G", "C", d)

        assert r1.ok is False
        assert r1.account_not_joined is True, "要标成账号问题，便于日志单列"
        assert r1.blocked is False, "**不能**算版块不可发"
        assert not store.is_blocked("G", "C"), "★ 版块是好，绝不能进黑名单"
        assert "未入群" in r1.error or "不在该频道" in r1.error, "错误文案要能自解释"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_publisher_blocks_when_join_info_unavailable(tmp_path):
    """查不出来入群信息时 ⇒ **退回原行为（拉黑）**，宁可保守也别把功能弄哑。"""
    from qqdrive.channels.base import BaseChannelClient
    from qqdrive.core.errors import ChannelError
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher

    class Broken(BaseChannelClient):
        name = "broken"
        async def call(self, action, arguments):
            raise ChannelError("当前暂无权限")

    store = Store(str(tmp_path / "p.db"))
    try:
        pub = Publisher(store, Broken(),
                        PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99))
        d = compose("某资源", "https://pan.quark.cn/s/1", style="minimal")
        r1 = await pub.publish("G", "C", d)
        assert r1.blocked is True and r1.account_not_joined is False
        assert store.is_blocked("G", "C")
    finally:
        store.close()


async def test_publisher_circuit_breaker_on_repeated_rate_limit(tmp_path):
    """★ 回归：同一目标连续限流到上限即熔断。

    实测那个 bug：一次限流把整个备选池耗尽（失败时"已发计数"不增，
    脚本一直拿下一个资源重试）。
    """
    from qqdrive.channels.base import BaseChannelClient
    from qqdrive.core.errors import RateLimitError
    from qqdrive.services.composer import compose
    from qqdrive.services.publisher import PublishGuard, Publisher

    class Busy(BaseChannelClient):
        name = "busy"
        def __init__(self): self.calls = 0
        async def call(self, action, arguments):
            self.calls += 1
            raise RateLimitError("操作过于频繁，请稍候再试")

    store = Store(str(tmp_path / "p.db"))
    fake = Busy()
    try:
        pub = Publisher(store, fake, PublishGuard(allowed_guilds={"G"}, daily_limit_per_target=99),
                        max_attempts_per_target=2)
        for i in range(5):
            d = compose(f"资源{i}", f"https://pan.quark.cn/s/{i}", style="minimal")
            await pub.publish("G", "C", d)
        assert fake.calls == 2, f"熔断后不该继续发请求，实际 {fake.calls}"
        assert pub.tripped("G", "C")
    finally:
        store.close()


def test_publish_gap_default_is_conservative():
    """发帖间隔默认必须保守。

    实测（2026-10-11）：
      · 发**自己的**频道：10/30/60 秒间隔均未限流
      · 发**别人的**频道（普通成员）：3 秒间隔连发 2 条即「操作过于频繁」
    取 30 秒覆盖两种场景。下限断言设 30，防止将来被改回个位数。
    """
    from qqdrive.core.config import PublishConfig
    cfg = PublishConfig()
    assert cfg.gap_seconds >= 30, f"发帖间隔 {cfg.gap_seconds}s 过于激进（实测 3s 会限流）"


def test_aggregate_board_counts_as_permanently_unpostable():
    """★ 回归：「全部」是聚合版块，报 `请选择发表的版块` —— 属于**永久**不可发，
    应进黑名单而不是被当作临时失败反复重试。"""
    from qqdrive.services.publisher import is_permission_error
    assert is_permission_error("发表失败，请选择发表的版块") is True
    assert is_permission_error("当前暂无权限") is True
    # 限流是临时的，不能记黑名单
    assert is_permission_error("操作过于频繁，请稍候再试") is False


def test_survival_tracking(tmp_path):
    """存活率是**本项目唯一拿得到的真实反馈**（平台不给点赞/评论数）。

    实测它抓到了「二次元动漫资源库」管理员把我们 6 条帖子全删了，
    而「全网影视」5 条全留 —— 这个区别决定了该往哪投。
    """
    store = Store(str(tmp_path / "s.db"))
    try:
        store.record_survival("G1", "C1", "k1", feed_id="B_1", resource_name="甲", alive=True)
        store.record_survival("G1", "C1", "k2", feed_id="B_2", resource_name="乙", alive=False)
        store.record_survival("G2", "C1", "k3", feed_id="B_3", resource_name="丙", alive=True)
        rep = {r["guild_id"]: r for r in store.survival_report()}
        assert rep["G1"]["total"] == 2 and rep["G1"]["alive"] == 1
        assert rep["G1"]["rate"] == 0.5
        assert rep["G2"]["rate"] == 1.0
        # 重复记录同一 key 是更新而不是新增
        store.record_survival("G1", "C1", "k2", feed_id="B_2", alive=True)
        rep = {r["guild_id"]: r for r in store.survival_report()}
        assert rep["G1"]["total"] == 2 and rep["G1"]["alive"] == 2
    finally:
        store.close()
