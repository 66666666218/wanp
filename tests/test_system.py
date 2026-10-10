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
    from qqdrive.agent.builtin_tools import build_registry
    reg = build_registry()
    assert reg.names()
    assert all(s.read_only for s in
               [reg.get(n) for n in reg.names()])
    # 写操作不该出现在工具面上
    assert not any("publish" in n or "comment" in n or "del" in n for n in reg.names())


def test_tool_registry_rejects_unknown():
    import asyncio
    from qqdrive.agent.tools import ToolRegistry
    reg = ToolRegistry()
    r = asyncio.run(reg.call("nope", None))
    assert r.ok is False and "未注册" in r.error
