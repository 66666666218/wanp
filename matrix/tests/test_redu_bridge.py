# -*- coding: utf-8 -*-
"""业务库(redu)取材链路(2026-11-23)。

这一组钉的是**"什么源能变成帖子"**,每条都对应一次实测踩到的坑:

1. **去引流**:公众号正文 79% 的字是"入口放下面⬇️复制链接打开夸克" ——
   不洗就是给平台送导流证据;但按**词**删会留残句,必须按**句**删。
2. **标题清洗**:`(直接下载可打印)` 要整段去掉,按词删会留"(直接"。
3. **标题修复**:LLM 会把「26年12月」写成「年12月」(实测),残句要退回源标题。
4. **整蛊识别**:库里有一批恶搞包,标题干净、正文才露馅
   ("没想到这根本不是复习资料…看看他们什么反应")。不拦的下场是 LLM
   拿它编出一整套假资料("同济第七版/马文蔚大物")。
5. **只读闸**:这是用户的生产库,非 SELECT 一律拒,不靠数据库权限。
6. **有据可依**:`grounded=True` 的 prompt 里必须有"禁止编造版本/页数"。
7. **库存/去重**:已用过的 `external_ref` 不再生成。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, Material  # noqa: E402
from app.infra import redu_db  # noqa: E402
from app.services import redu_bridge as rb  # noqa: E402


# ---------------------------------------------------------------------------
# 1. 去引流
# ---------------------------------------------------------------------------
def test_strip_promo_drops_url_and_promo_sentences() -> None:
    raw = (
        "四六级备考资料整理好了。\n"
        "入口放下面啦，快来查收👇👇\n"
        "链接：https://pan.quark.cn/s/539c79a07c62\n"
        "复制上面的链接，打开「夸克」APP获取。\n"
        "记得转存哦，防止找不到。\n"
        "这批资料包含讲义、词汇表和历年真题三个部分，按科目分好了。\n"
    )
    kept = rb.strip_promo(raw)
    joined = "。".join(kept)
    assert "pan.quark.cn" not in joined
    assert "复制" not in joined
    assert "转存" not in joined
    assert "👇" not in joined
    # 干货那句必须还在
    assert "历年真题" in joined
    assert "按科目分好了" in joined


def test_strip_promo_keeps_sentence_intact_not_word_level() -> None:
    """按**句**删,不是按词删。

    按词删会把"免费"从正常句子里抠掉,留下"资料 领取 需要的"这种残句
    —— 以前就是这么踩的。所以只要整句没命中引流模式,句子要完整保留。
    """
    raw = "这套免费公开的讲义是我自己整理的，内容按章节排好了。"
    kept = rb.strip_promo(raw)
    assert len(kept) == 1
    assert kept[0] == "这套免费公开的讲义是我自己整理的，内容按章节排好了"


def test_strip_promo_on_empty_returns_empty() -> None:
    assert rb.strip_promo("") == []
    assert rb.strip_promo("   \n  ") == []


# ---------------------------------------------------------------------------
# 2. 标题清洗
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expect_has,expect_not", [
    ("【2026教资】笔试备考资料大合集（直接下载可打印）【已更新】",
     "笔试备考资料大合集", "直接下载"),
    ("无广 | 奶娃学期中复习资料pdf电子版（自取）",
     "复习资料", "自取"),
    ("26年12月四六级备考资源 合集（免费领取）",
     "26年12月四六级备考资源", "免费领取"),
])
def test_clean_title_strips_hawking_tail(raw: str, expect_has: str,
                                         expect_not: str) -> None:
    got = rb.clean_title(raw)
    assert expect_has in got
    assert expect_not not in got
    # 不能留悬空括号(按词删的典型后遗症)
    assert "（" not in got and "(" not in got


def test_clean_title_keeps_year_prefix() -> None:
    """年份是资源时效的唯一凭据,不能被当标签删掉。"""
    assert rb.clean_title("26年12月四六级备考资源 合集").startswith("26年12月")


# ---------------------------------------------------------------------------
# 3. 标题修复
# ---------------------------------------------------------------------------
def test_fix_title_rejects_broken_head() -> None:
    """实测:LLM 把「26年12月四六级…」写成「年12月四六级,我囤的这套够用了」。"""
    assert rb.fix_title("年12月四六级，我囤的这套资料够用了",
                        "26年12月四六级备考资源") == "26年12月四六级备考资源"


def test_fix_title_rejects_too_short_or_empty() -> None:
    assert rb.fix_title("四六级资料", "26年12月四六级备考资源") == "26年12月四六级备考资源"
    assert rb.fix_title("", "回退标题") == "回退标题"


def test_fix_title_keeps_good_title() -> None:
    good = "26年12月四六级｜这套资料我按模块理好了"
    assert rb.fix_title(good, "回退标题") == good


def test_pick_title_falls_through_to_next_candidate() -> None:
    """第一个候选是残句时,要**继续试第二个**,不能直接退回源标题。

    实测 LLM 的第一候选经常丢掉年份,但第二、第三候选是好的 ——
    只试第一个等于把另外两个白扔。
    """
    titles = ["年12月四六级，我囤的这套资料够用了",
              "26年12月四六级：按模块理好的资料清单",
              "四六级资料我攒了一整套"]
    assert rb.pick_title(titles, "26年12月四六级备考资源") == "26年12月四六级：按模块理好的资料清单"


def test_pick_title_falls_back_when_all_broken() -> None:
    titles = ["年12月四六级", "月四六级资料", ""]
    assert rb.pick_title(titles, "26年12月四六级备考资源") == "26年12月四六级备考资源"


def test_pick_title_handles_empty_list() -> None:
    assert rb.pick_title([], "回退标题") == "回退标题"


# ---------------------------------------------------------------------------
# 4. 整蛊识别
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("body", [
    "小编的学委发了期中复习资料，没想到这根本不是复习资料，快分享给你的朋友看看他们是什么反应。",
    "本资源为网络趣味二创素材，仅供娱乐玩梗，请勿商用。",
    "目录一览：绪言 第一章 观察与辨认。快转发给你的搭子，考考他会不会辨认。",
    "这是一个整蛊文件，发给朋友试试。",
])
def test_decoy_detected(body: str) -> None:
    assert rb._DECOY_RE.search(body), body


@pytest.mark.parametrize("body", [
    "这批讲义按科目分好了，听力阅读写作翻译各一块，适合第一轮打基础。",
    "历年真题含了 26 年 6 月那套，前面年份的也在，刷题够用。",
])
def test_decoy_not_false_positive(body: str) -> None:
    assert not rb._DECOY_RE.search(body), body


# ---------------------------------------------------------------------------
# 5. 只读闸
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("sql", [
    "delete from wechat_articles where id=1",
    "update wechat_articles set title='x'",
    "drop table users",
    "insert into users(username) values('x')",
])
def test_readonly_guard_blocks_writes(sql: str) -> None:
    with pytest.raises(PermissionError):
        redu_db._assert_readonly(sql)


@pytest.mark.parametrize("sql", [
    "select 1",
    "SELECT count(*) from wechat_articles",
    "  select id from wechat_articles limit 1  ",
    "show tables",
    "desc wechat_articles",
    "explain select 1",
])
def test_readonly_guard_allows_reads(sql: str) -> None:
    redu_db._assert_readonly(sql)     # 不抛即通过


def test_readonly_guard_blocks_multi_statement() -> None:
    """分号后跟内容 = 多语句。pymysql 默认不允许多语句,但别靠驱动兜底。"""
    with pytest.raises(PermissionError):
        redu_db._assert_readonly("select 1; delete from users")


def test_query_rejects_write_before_connecting(monkeypatch) -> None:
    """写语句必须在**连库之前**就被拒 —— 不能先连上再判。"""
    called = {"n": 0}

    def _boom(*a, **kw):
        called["n"] += 1
        raise AssertionError("不该走到建连")

    monkeypatch.setattr(redu_db, "_connect", _boom)
    with pytest.raises(PermissionError):
        redu_db.query("delete from users")
    assert called["n"] == 0


# ---------------------------------------------------------------------------
# 6. 有据可依模式
# ---------------------------------------------------------------------------
def test_grounded_prompt_forbids_fabrication(monkeypatch) -> None:
    """`grounded=True` 必须把"不许编版本号/页数/目录"写进 prompt。

    实测事故:93 字的源,LLM 编出"同济第七版高数、马文蔚大物、马原2023修订版"。
    """
    from vendor import llm_client

    seen = {}

    def fake_chat(base_url, api_key, model, system, user, timeout=0):
        seen["user"] = user
        return "标题一\n标题二\n标题三\n\n正文内容"

    monkeypatch.setattr(llm_client, "_chat", fake_chat)
    llm_client.draft("http://x", "k", "m", topic="四六级资料",
                     resource="讲义和词汇表", grounded=True)
    prompt = seen["user"]
    assert "严禁编造" in prompt
    assert "版本" in prompt and "页数" in prompt


def test_draft_without_link_forbids_fake_pointer(monkeypatch) -> None:
    """正文不带链接时,稿子里不能出现"链接放评论区"这种假指路。

    我们按 link_mode 在发布层处理链接,正文提了就是骗读者。
    """
    from vendor import llm_client

    seen = {}

    def fake_chat(base_url, api_key, model, system, user, timeout=0):
        seen["user"] = user
        return "标题一\n标题二\n标题三\n\n正文内容"

    monkeypatch.setattr(llm_client, "_chat", fake_chat)
    llm_client.draft("http://x", "k", "m", topic="四六级资料", my_link="")
    assert "评论区" in seen["user"]      # 明确禁止提到它
    assert "不要出现任何链接" in seen["user"]


# ---------------------------------------------------------------------------
# 7. 入库过滤(不连库、不调 LLM)
# ---------------------------------------------------------------------------
@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = Session(eng)
    yield s
    s.close()


def _cand(ref: str, *, keep: int = 500, delivery: bool = True,
          decoy: bool = False, title: str = "26年12月四六级备考资源") -> dict:
    return {"ref": ref, "id": int(ref.split(":")[-1]), "title": title,
            "raw_title": title, "body": "这批资料包含讲义、词汇表和历年真题。" * 20,
            "keep": keep, "delivery": delivery, "decoy": decoy,
            "read_num": 100, "quality": 4, "pan_types": "夸克网盘"}


def test_build_skips_decoy_and_news(db: Session, monkeypatch) -> None:
    """整蛊包和资讯型都必须被跳过,且**原因分类计数**要能看见。

    不能笼统返回"没有可用选题" —— 那样人根本不知道是库空了还是规则太严。
    """
    cands = [_cand("redu:art:1", decoy=True), _cand("redu:art:2", delivery=False),
             _cand("redu:art:3", keep=10)]
    monkeypatch.setattr(rb, "candidates", lambda **kw: cands)
    got = rb.build_materials(db, limit=2, dry_run=True)
    assert got["ok"] is True
    assert got["created"] == []
    assert got["skipped"]["整蛊"] == 1
    assert got["skipped"]["资讯"] == 1
    assert got["skipped"]["短"] == 1


def test_build_skips_already_used_ref(db: Session, monkeypatch) -> None:
    """`external_ref` 撞了就不再生成 —— 库里同一条源被采集过 20 次。"""
    db.add(Material(title="旧稿", body="x" * 100, domain="考研资料",
                    state="pending", external_ref="redu:art:7",
                    created_at=datetime.now()))
    db.commit()
    monkeypatch.setattr(rb, "candidates", lambda **kw: [_cand("redu:art:7")])
    got = rb.build_materials(db, limit=1, dry_run=True)
    assert got["created"] == []
    assert got["skipped"]["已用"] == 1


def test_build_reports_unreachable_without_raising(db: Session, monkeypatch) -> None:
    """库连不上要**返回 ok=False 并带原因**,不许抛 —— 调用方是定时作业。"""
    def _boom(**kw):
        raise redu_db.ReduUnavailable("SSH 隧道建立失败")

    monkeypatch.setattr(rb, "candidates", _boom)
    got = rb.build_materials(db, limit=1, dry_run=True)
    assert got["ok"] is False
    assert "redu 库不可达" in got["reason"]


def test_build_writes_external_ref(db: Session, monkeypatch) -> None:
    """入库必须写 `external_ref`,否则下次同步会重复生成同一条。"""
    from vendor import llm_client

    monkeypatch.setattr(rb, "candidates", lambda **kw: [_cand("redu:art:99")])
    monkeypatch.setattr(llm_client, "draft", lambda *a, **kw: {
        "titles": ["26年12月四六级：我理好的资料清单"],
        "content": ("去年这时候我也在准备四六级，东一份西一份存了一堆，"
                    "临到复习发现文件名全是乱的。后来按讲义、词汇、真题三个模块"
                    "重新归类，重复的删掉，才理清楚。讲义按听力阅读写作翻译分好，"
                    "词汇拆成核心和高频两份，真题含了最新那套，刷题够用。"
                    "资料都整理好放文件里了，需要的拿走就行。")})
    got = rb.build_materials(db, limit=1, dry_run=False, platform="zhihu")
    assert len(got["created"]) == 1
    row = db.query(Material).first()
    assert row is not None
    assert row.external_ref == "redu:art:99"
    assert row.platform_hint == "zhihu"
    assert row.state == "pending"


def test_build_respects_domain_whitelist(db: Session, monkeypatch) -> None:
    """赛道白名单:库里 90% 是壁纸/小游戏,不设白名单等于灌垃圾。

    这条用"游戏"域(不在白名单)验证会被跳过。
    """
    c = _cand("redu:art:55", title="原神卡组强度表")
    c["body"] = "原神卡组强度表，本期深渊满星配队推荐。" * 20
    monkeypatch.setattr(rb, "candidates", lambda **kw: [c])
    got = rb.build_materials(db, limit=1, dry_run=True)
    assert got["created"] == []
    assert got["skipped"]["赛道"] == 1


def test_dry_run_does_not_touch_db(db: Session, monkeypatch) -> None:
    from vendor import llm_client

    monkeypatch.setattr(rb, "candidates", lambda **kw: [_cand("redu:art:100")])
    monkeypatch.setattr(llm_client, "draft", lambda *a, **kw: {
        "titles": ["四六级资料清单"],
        "content": "讲义按科目分好了，词汇拆成两份，真题含最新那套，刷题够用。" * 4})
    rb.build_materials(db, limit=1, dry_run=True, platform="weibo")
    assert db.query(Material).count() == 0
