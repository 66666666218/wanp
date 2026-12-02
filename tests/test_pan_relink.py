# -*- coding: utf-8 -*-
"""网盘"资源还能用"这条链的回归(2026-11-25)。

## 用户在 11-25 点破的事
"网盘虽然被封了,但是里面的资源可以使用啊"。实测把这句话拆成三层:

| 层 | 夸克 #7 | 百度 #8 |
|---|---|---|
| 登录凭据 | 有效 | 有效 |
| 盘里文件 | 在 | 在 |
| 建分享链 | ❌ 41029 封禁分享功能 | ✅ 可建,读者可读 |

所以"网盘全灭"是把**三个不同层面的结论合并**了。而死链重建之所以做不出来,
不是资源没了,是这条路上有**三处代码缺陷**,本文件逐个钉住:

1. **索引看不见资料目录**:`_walk_baidu` 纯广度优先 + `max_items`,3000 条
   名额被相册吃满,`/自动转存`(226 个资料目录)一条都进不去 ⇒ 判重层永远
   匹配不到 ⇒ 全部掉进 `quota_hold`。⇒ `priority` 参数。
2. **建链路径带账号前缀**:`pan_files.path` 是 `[pan8]/自动转存/…`,
   而 `/share/pset` 要真实路径 ⇒ `errno=-3 文件已被删除或移动`。
   ⇒ `real_path()`。
3. **用错号建链**:文件在 `[pan8]`,却拿 #2 的 cookie 去分享 ⇒ 同样是
   `errno=-3`。⇒ `path_tag()` + `cookie_for_tag()`。
4. **通用短名子串假命中**:`ppt模版`(5 字)会被判成任意长标题的 1.00 命中,
   直接发出**错的资源**。⇒ `_title_hit()` 的最短长度闸。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine          # noqa: E402
from sqlalchemy.orm import Session            # noqa: E402

from app.db.models import Base, PanAccount    # noqa: E402
from app.services import pan_accounts, pan_library  # noqa: E402
from app.services.pan_bridge import _norm_title, _title_hit  # noqa: E402


class _FakeBaidu:
    def __init__(self, tree: dict):
        self.tree = tree

    def list_dir(self, path: str):
        return self.tree.get(path, [])


def _item(name: str, isdir: bool, path: str, size: int = 0) -> dict:
    return {"server_filename": name, "isdir": 1 if isdir else 0,
            "path": path, "size": size, "md5": "", "fs_id": name}


def test_priority_dir_wins_over_filling_album() -> None:
    """★ 核心:`max_items` 很小时,资料目录必须优先于相册进索引。

    这正是 11-25 现场:3000 条名额被 `/来自：iPhone/2017~2019` 吃满,
    `/自动转存` 一条都没进去。
    """
    album = [_item(f"IMG_{i}.jpg", False, f"/相册/IMG_{i}.jpg", 100)
             for i in range(30)]
    tree = {
        "/": [_item("相册", True, "/相册"), _item("自动转存", True, "/自动转存")],
        "/相册": album,
        "/自动转存": [_item("考研英语真题.pdf", False, "/自动转存/考研英语真题.pdf", 2048),
                       _item("法硕讲义.pdf", False, "/自动转存/法硕讲义.pdf", 1024)],
    }
    cl = _FakeBaidu(tree)

    plain = pan_library._walk_baidu(cl, max_items=8, depth=3)
    plain_names = {r["name"] for r in plain}
    assert "考研英语真题.pdf" not in plain_names, \
        "无优先目录时相册先吃满名额 —— 这个前提变了,本测试失去意义"

    hot = pan_library._walk_baidu(cl, max_items=8, depth=3,
                                  priority=("/自动转存",))
    hot_names = {r["name"] for r in hot}
    assert {"考研英语真题.pdf", "法硕讲义.pdf"} <= hot_names, \
        f"资料目录没被优先索引:{hot_names}"


def test_priority_dir_matches_subtree() -> None:
    """优先目录要覆盖**整棵子树**,不能只算第一层。"""
    tree = {
        "/": [_item("自动转存", True, "/自动转存")],
        "/自动转存": [_item("子目录", True, "/自动转存/子目录")],
        "/自动转存/子目录": [_item("讲义.pdf", False, "/自动转存/子目录/讲义.pdf")],
    }
    cl = _FakeBaidu(tree)
    rows = pan_library._walk_baidu(cl, max_items=50, depth=3,
                                   priority=("/自动转存",))
    assert any(r["name"] == "讲义.pdf" for r in rows)


def test_real_path_strips_only_the_tag() -> None:
    assert pan_library.real_path("[pan8]/自动转存/讲义.pdf") == "/自动转存/讲义.pdf"
    assert pan_library.real_path("/自动转存/讲义.pdf") == "/自动转存/讲义.pdf"
    #: 文件名里带方括号**不能**被当成标签剥掉
    assert pan_library.real_path("/资料/[合集]真题.pdf") == "/资料/[合集]真题.pdf"


def test_path_tag_reads_tag() -> None:
    assert pan_library.path_tag("[pan8]/自动转存/a.pdf") == "pan8"
    assert pan_library.path_tag("[我的号]/a.pdf") == "我的号"
    assert pan_library.path_tag("/自动转存/a.pdf") == ""


def test_cookie_for_tag_picks_the_holding_account() -> None:
    """★ 文件在 `[pan8]`,就必须用 #8 的 cookie 建链。"""
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    db = Session(eng)
    try:
        from app.infra.credentials import encrypt
        #: ★ 标签是 `label or f"pan{id}"` —— 所以 id 必须和标签对齐,
        #:   这正是线上 `[pan8]` 的来源。
        a2 = PanAccount(id=2, kind="baidu", label="", enabled=True, cookie_fp="fp2",
                        cookie_blob=encrypt("COOKIE-2"), blocked=False)
        a8 = PanAccount(id=8, kind="baidu", label="", enabled=True, cookie_fp="fp8",
                        cookie_blob=encrypt("COOKIE-8"), blocked=True)
        db.add_all([a2, a8])
        db.commit()
        #: 注意 `blocked=True` 的号**照样**可能持有文件(空间满 ≠ 没文件),
        #: 所以这里不能因为 blocked 就把 #8 筛掉。
        assert pan_accounts.cookie_for_tag(db, "baidu", "pan8") == "COOKIE-8"
        assert pan_accounts.cookie_for_tag(db, "baidu", "pan2") == "COOKIE-2"
        assert pan_accounts.cookie_for_tag(db, "baidu", "pan999") == ""
    finally:
        db.close()


def test_title_hit_rejects_generic_short_name() -> None:
    """★ `ppt模版`(5 字)不许命中任意长标题 —— 那会发出错的资源。"""
    title = _norm_title("ppt模版最新版素材大全办公模板设计精美简约汇报课件")
    assert _title_hit(title, _norm_title("ppt模版")) is False
    assert _title_hit(title, _norm_title("中国风笔刷")) is False


def test_title_hit_accepts_embedded_resource_name() -> None:
    """合法形态:帖子标题里**内嵌**完整资源名(实测模板)。"""
    title = _norm_title(
        "电子版 考研 考试资料 大学教材 PDF 网盘分享 需要的尽快保存到自己网盘,"
        "以便阅读。「全新版大学英语视听说教程1 王敏华 PDF」")
    fn = _norm_title("全新版大学英语视听说教程1 王敏华")
    assert _title_hit(title, fn) is True


def test_title_hit_rejects_unrelated() -> None:
    assert _title_hit(_norm_title("考研英语真题"), _norm_title("盗梦空间4K")) is False


def test_space_full_still_means_can_build_link() -> None:
    """★ 核心口径:"空间满"只挡**转存**,不挡**建链**。

    以前面板把两者混成一句"不可用",于是"百度空间满 + VIP 掉"被读成
    "整个网盘侧全灭";实际 `/share/pset` 不占空间,盘里已有的资源照样能发。
    """
    from app.services.pan_supply import account_state, can_build_link

    full = PanAccount(kind="baidu", label="", enabled=True, cookie_fp="f1",
                      cookie_blob="", blocked=True,
                      blocked_reason="空间将满(剩 0MB)")
    banned = PanAccount(kind="quark", label="", enabled=True, cookie_fp="f2",
                        cookie_blob="", blocked=True,
                        blocked_reason="分享功能封禁(41029)")
    off = PanAccount(kind="baidu", label="", enabled=True, cookie_fp="f3",
                     cookie_blob="", blocked=False,
                     blocked_reason="已退役:与#8同一账号")
    assert account_state(full) == "blocked", "空间满仍然不能转存"
    assert can_build_link(full) is True, "空间满的号**能建链** —— 这是本次的核心结论"
    assert can_build_link(banned) is False, "分享权被封的号建不了链"
    assert can_build_link(off) is False, "退役号不该被当成可用"


def test_supply_summary_counts_link_only_accounts() -> None:
    """面板必须把"只能建链"的号单独计数,否则结论会误导成全灭。"""
    from app.services import pan_supply

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    db = Session(eng)
    try:
        db.add_all([
            PanAccount(id=2, kind="baidu", label="", enabled=True, cookie_fp="f1",
                       cookie_blob="", blocked=True,
                       blocked_reason="空间将满(剩 0MB)"),
            PanAccount(id=7, kind="quark", label="", enabled=True, cookie_fp="f2",
                       cookie_blob="", blocked=True,
                       blocked_reason="分享功能封禁(41029)"),
        ])
        db.commit()
        s = pan_supply.summary(db)
        assert s["accounts"]["link_only"] == 1, s["accounts"]
        assert s["ok"] is False, "不能转存时不该报 ok"
        assert "仍可用盘内已有资源建链" in s["note"], s["note"]
    finally:
        db.close()
