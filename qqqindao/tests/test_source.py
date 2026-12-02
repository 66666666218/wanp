# -*- coding: utf-8 -*-
"""素材源测试（不发网络请求）。

重点是迅雷源的**过滤与去重** —— 实测盘里 97 个顶层目录中约一半是脚手架
（`A开头游戏`×26、`压缩包使用教程`、`dy代发轻松奶茶💰`），
不挡的话一多半帖子会是这些东西。
"""

from __future__ import annotations

import pytest

from qqdrive.services import source
from qqdrive.services import xunlei as xl


# --- 目录名过滤 ---

@pytest.mark.parametrize("name", [
    "A开头游戏", "V字开头游戏", "按照游戏首字母找对应的游戏🔥🔥",
    "压缩包使用教程", "有问题联系群主【🐧群Q群】~", "如遇到问题请加群询问",
    "dy代发轻松奶茶💰", "壁纸", "峰峻颜值排行入口",
    "朋友对我的印象调查问卷", "切记先保存再下载",
])
def test_looks_like_resource_rejects_scaffolding(name: str) -> None:
    assert source.looks_like_resource(name) is False


@pytest.mark.parametrize("name", [
    "青蛇传", "驭鬼者论坛", "《长发绾君心》【完结+番外】", "梦想之路",
    "我的世界自然之需（pc+手机端）",
])
def test_looks_like_resource_keeps_real_names(name: str) -> None:
    assert source.looks_like_resource(name) is True


def test_looks_like_resource_rejects_too_short() -> None:
    assert source.looks_like_resource("剧") is False
    assert source.looks_like_resource("") is False


def test_looks_like_resource_rejects_bare_generic() -> None:
    assert source.looks_like_resource("资源宝库合集") is False


# --- 硬性成人素材（需求方口径：默认跳过）---

@pytest.mark.parametrize("name", [
    "F-浮力汇总（🥩🚗）", "gl🥩🥩🥩🥩超稀有！（大c度）(1)(1)", "权臣黄果🚗",
    "W-伪装z男（更至24无雾版新增小日记17.19无☁有声版）", "W-伪装z男（更至21+🈚️遮+国庆碎片）",
    "朝朝入梦海wai浮.力.合.集🔥",
])
def test_hard_adult_names_are_skipped_by_default(name: str) -> None:
    assert source.looks_like_resource(name) is False, "默认必须挡掉"
    assert source.looks_like_resource(name, allow_adult=True) is True, "--allow-adult 要能放行"


@pytest.mark.parametrize("name", [
    "双男主AI剧【200部】", "Y-一行向野【BL】1-23", "⭐望川BL完结", "耽美短剧合集",
])
def test_soft_markers_are_NOT_filtered(name: str) -> None:
    """需求方口径：「擦边的没事可以留着这些漫剧」。

    `BL` / `双男主` 是**题材取向**不是成人内容 —— 一并挡掉会把
    「旭旭男频最🔥」（64 个子项里 17 个 BL 分集）这种正经漫剧合集整包砍掉。
    """
    assert source.is_adult(name) is False
    assert source.looks_like_resource(name) is True


def test_bl_does_not_match_inside_english_words() -> None:
    for name in ("BLAZBLUE 格斗", "table 模板", "部落冲突"):
        assert source.is_adult(name) is False


def test_hard_marker_does_not_catch_normal_names() -> None:
    """标记词不能误伤正常资源名。"""
    for name in ("青蛇传", "驭鬼者论坛", "梦想之路", "冒险岛国际服", "我的世界自然之需"):
        assert source.is_adult(name) is False
        assert source.looks_like_resource(name) is True


def test_xunlei_pool_skips_adult_unless_allowed(monkeypatch) -> None:
    items = [
        {"name": "F-浮力汇总（🥩🚗）", "kind": "drive#folder", "id": "A1"},
        {"name": "青蛇传", "kind": "drive#folder", "id": "D1"},
    ]
    shared = _fake_xunlei(monkeypatch, items)

    out = source.XunleiSource().pool(5)
    assert [r.name for r in out] == ["青蛇传"]
    assert shared == ["D1"], "擦边素材不该被建链（建链也是写操作）"

    shared.clear()
    out = source.XunleiSource(allow_adult=True).pool(5)
    assert [r.name for r in out] == ["浮力汇总", "青蛇传"]
    assert shared == ["A1", "D1"]


# --- 迅雷源 ---

def _fake_xunlei(monkeypatch, items: list[dict], *,
                 kids: dict[str, list[str]] | None = None,
                 list_fails: bool = False) -> list[str]:
    """装一个假的迅雷模块，返回被建链的 id 列表。

    `kids`：目录 id → 子项名（内容级过滤要下探一层）。
    """
    monkeypatch.setattr(xl, "available", lambda: (True, "ok"))
    monkeypatch.setattr(xl, "list_candidates",
                        lambda limit=30, deep=True: list(items))

    def _list_dir(fid: str) -> list[dict]:
        if list_fails:
            raise xl.XunleiError("列目录失败")
        return [{"name": n} for n in (kids or {}).get(str(fid), ["正片.mp4"])]

    monkeypatch.setattr(xl, "list_dir", _list_dir)

    shared: list[str] = []

    def _share(item: dict, with_intro: bool = True) -> xl.XunleiShareResult:
        shared.append(str(item["id"]))
        return xl.XunleiShareResult(ok=True, share_url=f"u/{item['id']}",
                                    code="c", resource=str(item["name"]))

    monkeypatch.setattr(xl, "share_item", _share)
    return shared


_ITEMS = [
    {"name": "A开头游戏", "kind": "drive#folder", "id": "J1"},
    {"name": "压缩包使用教程", "kind": "drive#folder", "id": "J2"},
    {"name": "青蛇传", "kind": "drive#folder", "id": "D1"},
    {"name": "青蛇传(1)", "kind": "drive#folder", "id": "D2"},   # 去重（同一资源）
    {"name": "驭鬼者论坛", "kind": "drive#folder", "id": "D3"},
    {"name": "某个文件.zip", "kind": "drive#file", "id": "F1"},   # 只发目录
]


def test_xunlei_pool_filters_and_dedupes(monkeypatch) -> None:
    shared = _fake_xunlei(monkeypatch, _ITEMS)
    out = source.XunleiSource().pool(5)

    assert shared == ["D1", "D3"], "脚手架/文件/重复都不该建链"
    assert [r.name for r in out] == ["青蛇传", "驭鬼者论坛"]
    assert out[0].share_url == "u/D1"
    assert out[0].origin == "青蛇传", "origin 留原始目录名，便于排查"


def test_xunlei_pool_stops_at_need(monkeypatch) -> None:
    """要 1 条就只建 1 条链 —— 建链是**写操作**，不能顺手建一堆。"""
    shared = _fake_xunlei(monkeypatch, _ITEMS)
    out = source.XunleiSource().pool(1)

    assert len(out) == 1
    assert shared == ["D1"]


def test_xunlei_pool_skips_failed_share(monkeypatch) -> None:
    _fake_xunlei(monkeypatch, _ITEMS)

    def _boom(item: dict, with_intro: bool = True) -> xl.XunleiShareResult:
        if item["id"] == "D1":
            return xl.XunleiShareResult(ok=False, reason="建链失败")
        return xl.XunleiShareResult(ok=True, share_url="u", code="c")

    monkeypatch.setattr(xl, "share_item", _boom)
    out = source.XunleiSource().pool(5)

    assert [r.name for r in out] == ["驭鬼者论坛"], "失败的跳过，不中断整批"


def test_xunlei_pool_raises_when_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(xl, "available", lambda: (False, "凭据未配置"))
    with pytest.raises(source.SourceError, match="凭据未配置"):
        source.XunleiSource().pool(1)


def test_xunlei_pool_empty_when_all_scaffolding(monkeypatch) -> None:
    _fake_xunlei(monkeypatch, [{"name": "A开头游戏", "kind": "drive#folder", "id": "J1"}])
    assert source.XunleiSource().pool(5) == []


# --- 内容级过滤（目录名干净 ≠ 内容干净）---

def test_xunlei_pool_skips_folder_with_adult_child(monkeypatch) -> None:
    """实测踩过：`最新漫剧分享（ai漫剧）` 名字人畜无害，里面却有 `4.浮力汇总（🥩🚗）`。"""
    items = [
        {"name": "最新漫剧分享（ai漫剧）(2)", "kind": "drive#folder", "id": "D1"},
        {"name": "青蛇传", "kind": "drive#folder", "id": "D2"},
    ]
    shared = _fake_xunlei(monkeypatch, items, kids={
        "D1": ["1.第一集.mp4", "2.第二集.mp4", "4.浮力汇总（🥩🚗）"],
        "D2": ["第一集.mp4", "第二集.mp4"],
    })

    out = source.XunleiSource().pool(5)

    assert [r.name for r in out] == ["青蛇传"]
    assert shared == ["D2"], "内容含擦边的目录不该被建链"


def test_adult_child_rule_is_any_not_ratio(monkeypatch) -> None:
    """只要**一个**子项命中就跳过 —— 分享是整包给出去的，比例没有意义。"""
    items = [{"name": "旭旭男频最🔥「保存后看」", "kind": "drive#folder", "id": "D1"}]
    _fake_xunlei(monkeypatch, items, kids={
        "D1": [f"第{i}集.mp4" for i in range(63)] + ["4.浮力汇总（🥩🚗）"],
    })

    assert source.XunleiSource().pool(1) == []


def test_bl_children_do_not_block_the_folder(monkeypatch) -> None:
    """软标记不挡 —— 「旭旭男频最🔥」64 个子项里 17 个是 BL 分集，仍应可用。"""
    items = [{"name": "旭旭男频最🔥「保存后看」", "kind": "drive#folder", "id": "D1"}]
    shared = _fake_xunlei(monkeypatch, items, kids={
        "D1": [f"第{i}集.mp4" for i in range(47)] + ["⭐望川BL完结", "⭐替身巨星（欧美）BL完结"],
    })

    out = source.XunleiSource().pool(1)

    assert len(out) == 1 and shared == ["D1"]


def test_allow_adult_bypasses_content_check(monkeypatch) -> None:
    items = [{"name": "最新漫剧分享（ai漫剧）(2)", "kind": "drive#folder", "id": "D1"}]
    shared = _fake_xunlei(monkeypatch, items, kids={"D1": ["4.浮力汇总（🥩🚗）"]})

    out = source.XunleiSource(allow_adult=True).pool(1)

    assert len(out) == 1 and shared == ["D1"]


def test_unreadable_folder_is_treated_as_dirty(monkeypatch) -> None:
    """列目录硬失败 → 按"不干净"处理。看不清楚就别发。"""
    items = [{"name": "青蛇传", "kind": "drive#folder", "id": "D1"}]
    shared = _fake_xunlei(monkeypatch, items, list_fails=True)

    assert source.XunleiSource().pool(1) == []
    assert shared == []


def test_empty_folder_is_skipped(monkeypatch) -> None:
    items = [{"name": "青蛇传", "kind": "drive#folder", "id": "D1"}]
    _fake_xunlei(monkeypatch, items, kids={"D1": []})

    assert source.XunleiSource().pool(1) == []


# --- quark-own：从我方盘里已有的资源开链（不转存）---

class _QuarkCfg:
    class quark:                      # noqa: N801
        enabled = True
        cookie = "fake-cookie"
        save_dir = "qqdrive"


def _fake_quark(monkeypatch, items: list[dict], *, dir_fid: str | None = "DIRFID"):
    """装一个假的 QuarkDrive，返回记录建链请求的列表。"""
    from qqdrive.services import quark as Q

    made: list[tuple[list[str], str]] = []

    class _Fake:
        def __init__(self, *a, **k) -> None:
            pass

        def find_existing(self, name: str) -> str:
            return dir_fid or ""

        def list_dir(self, fid: str = "0", *, size: int = 200) -> list[dict]:
            return list(items)

        def create_share(self, fids: list[str], title: str,
                         expire_days: int = 7) -> str:
            made.append((fids, title))
            return "sid-1"

        def share_password(self, sid: str) -> tuple[str, str]:
            return "https://pan.quark.cn/s/fake", "abcd"

        def close(self) -> None:
            pass

    monkeypatch.setattr(Q, "QuarkDrive", _Fake)
    return made


_OWN_ITEMS = [
    {"file_name": "沧元图", "fid": "F1", "dir": True, "size": 0},
    {"file_name": "2027版 一轮复习训练（高质量）", "fid": "F2", "dir": True, "size": 0},
    {"file_name": "A开头游戏", "fid": "J1", "dir": True, "size": 0},   # 脚手架
    {"file_name": "F-浮力汇总（🥩🚗）", "fid": "A1", "dir": True, "size": 0},  # 硬性成人
]


def test_quark_own_creates_links_without_transferring(monkeypatch) -> None:
    """核心价值：**建分享链不占空间**。

    实测（2026-10-13）夸克盘 86 TB 满、只剩 29 MB，`32003 capacity limit`
    让"转存→换链"整条路断掉 —— 但盘里已经躺着的东西开个链就能发。
    """
    made = _fake_quark(monkeypatch, _OWN_ITEMS)
    out = source.QuarkOwnSource(_QuarkCfg()).pool(5)

    # ⚠️ 期望的是**完整盘名**而不是槽位切出来的残段：
    #    `2027版 一轮复习训练（高质量）` 旧实现会切成 `一轮复习训练`（丢了版本与质量）。
    assert [r.name for r in out] == ["沧元图", "2027版 一轮复习训练（高质量）"]
    assert all(r.share_url == "https://pan.quark.cn/s/fake" for r in out)
    assert all(r.passcode == "abcd" for r in out)
    assert [m[0] for m in made] == [["F1"], ["F2"]], "只用盘里已有的 fid 建链"
    assert out[0].origin == "沧元图", "origin 留盘里的原始名"


def test_quark_own_filters_scaffolding_and_adult(monkeypatch) -> None:
    made = _fake_quark(monkeypatch, _OWN_ITEMS)
    source.QuarkOwnSource(_QuarkCfg()).pool(5)
    assert ["J1"] not in [m[0] for m in made], "索引壳不该建链"
    assert ["A1"] not in [m[0] for m in made], "硬性成人标记默认跳过"


def test_quark_own_adult_can_be_allowed(monkeypatch) -> None:
    made = _fake_quark(monkeypatch, _OWN_ITEMS)
    source.QuarkOwnSource(_QuarkCfg(), allow_adult=True).pool(5)
    assert ["A1"] in [m[0] for m in made]


def test_quark_own_stops_at_need(monkeypatch) -> None:
    made = _fake_quark(monkeypatch, _OWN_ITEMS)
    source.QuarkOwnSource(_QuarkCfg()).pool(1)
    assert len(made) == 1, "建链也是请求，不能顺手建一堆"


def test_quark_own_raises_when_dir_missing(monkeypatch) -> None:
    _fake_quark(monkeypatch, _OWN_ITEMS, dir_fid=None)
    with pytest.raises(source.SourceError, match="找不到目录"):
        source.QuarkOwnSource(_QuarkCfg(), dir_name="qqdrive").pool(1)


def test_quark_own_survives_share_failure(monkeypatch) -> None:
    from qqdrive.services import quark as Q

    _fake_quark(monkeypatch, _OWN_ITEMS)

    class _Boom:
        def __init__(self, *a, **k) -> None:
            pass

        def find_existing(self, name):
            return "DIRFID"

        def list_dir(self, fid="0", *, size=200):
            return list(_OWN_ITEMS)

        def create_share(self, fids, title, expire_days=7):
            if fids == ["F1"]:
                raise Q.QuarkError("建链失败")
            return "sid"

        def share_password(self, sid):
            return "https://x", ""

        def close(self):
            pass

    monkeypatch.setattr(Q, "QuarkDrive", _Boom)
    out = source.QuarkOwnSource(_QuarkCfg()).pool(5)
    assert [r.name for r in out] == ["2027版 一轮复习训练（高质量）"], "一个失败不该毁掉整批"


def test_make_source_quark_own() -> None:
    assert isinstance(source.make_source("quark-own", _QuarkCfg(), ""),
                      source.QuarkOwnSource)
    assert isinstance(source.make_source("QUARK-OWN", _QuarkCfg(), ""),
                      source.QuarkOwnSource)


def test_quark_own_skips_already_published_keys(monkeypatch) -> None:
    """选材必须跳过"这些目标已经发过的"。

    不跳的话 `pool()` 每轮从头顺序取，第二轮取到的还是同样那几条、全被判重复，
    走到池子尽头就没了 —— "扩大取材范围"根本不产生新材料（2026-10-13 实测）。
    """
    from qqdrive.services.composer import resource_key

    made = _fake_quark(monkeypatch, _OWN_ITEMS)
    out = source.QuarkOwnSource(_QuarkCfg()).pool(
        5, skip_keys={resource_key("沧元图")})

    assert [r.name for r in out] == ["2027版 一轮复习训练（高质量）"], "已发过的不该再进池子"
    assert [m[0] for m in made] == [["F2"]], "也不该为它再建一次链"


def test_quark_own_requires_cookie() -> None:
    class _NoCookie:
        class quark:                  # noqa: N801
            enabled = False
            cookie = ""
            save_dir = "qqdrive"

    with pytest.raises(source.SourceError, match="QUARK_COOKIE"):
        source.QuarkOwnSource(_NoCookie()).pool(1)


# --- 整个盘的模式（dir_name 留空）---

def _fake_tree(monkeypatch, tree: dict[str, list[dict]]):
    """按 fid 返回不同子项的假盘。"""
    from qqdrive.services import quark as Q

    made: list[tuple[list[str], str]] = []

    class _Fake:
        def __init__(self, *a, **k) -> None:
            pass

        def find_existing(self, name: str) -> str:
            return name

        def list_dir(self, fid: str = "0", *, size: int = 200) -> list[dict]:
            return list(tree.get(str(fid), []))

        def create_share(self, fids: list[str], title: str,
                         expire_days: int = 7) -> str:
            made.append((fids, title))
            return "sid"

        def share_password(self, sid: str) -> tuple[str, str]:
            return "https://pan.quark.cn/s/fake", ""

        def close(self) -> None:
            pass

    monkeypatch.setattr(Q, "QuarkDrive", _Fake)
    return made


def test_quark_own_whole_drive_descends_containers(monkeypatch) -> None:
    """根目录那层大多是**容器**（`qqdrive`、`redian监听_*`、`来自：分享`…）。

    把容器本身当资源发出去毫无意义（分享一个叫「qqdrive」的目录给读者？），
    所以容器要**下探一层**，自己不进候选。
    """
    tree = {
        "0": [
            {"file_name": "qqdrive", "fid": "C1", "dir": True},
            {"file_name": "漫威蜘蛛侠系列三部合集 4K REMUX原盘 杜比视界", "fid": "R1",
             "dir": True},
        ],
        "C1": [
            {"file_name": "沧元图", "fid": "F1", "dir": True},
            {"file_name": "A开头游戏", "fid": "J1", "dir": True},     # 脚手架
        ],
    }
    made = _fake_tree(monkeypatch, tree)
    out = source.QuarkOwnSource(_QuarkCfg()).pool(5)
    names = [r.name for r in out]

    assert "沧元图" in names, "容器里的子项要能取到"
    assert "qqdrive" not in names, "容器本身不能当资源发出去"
    fids = [m[0] for m in made]
    assert ["C1"] not in fids, "不该给容器建链"
    assert ["J1"] not in fids, "容器里的脚手架同样要挡"


def test_quark_own_excludes_personal_and_ad_dirs(monkeypatch) -> None:
    """实测根目录里有私人文件（`泰罗六期班录像`）和**把微信号写进目录名**的广告目录
    （`平台有限制 …地球号 hey_kiddo25…`）—— 发出去就是散播别人的联系方式，
    而且收不回来。
    """
    tree = {"0": [
        {"file_name": "泰罗六期班录像", "fid": "P1", "dir": True},
        {"file_name": "E2E验证", "fid": "P2", "dir": True},
        {"file_name": "新建文件夹", "fid": "P3", "dir": True},
        {"file_name": "平台有限制 有问题地球号 hey_kiddo25", "fid": "P4", "dir": True},
        {"file_name": "沧元图", "fid": "R1", "dir": True},
    ]}
    made = _fake_tree(monkeypatch, tree)

    source.QuarkOwnSource(_QuarkCfg()).pool(5)

    assert [m[0] for m in made] == [["R1"]], "私人/广告目录一个都不能发"


def test_quark_own_exclude_is_additive(monkeypatch) -> None:
    """传进来的排除项是**追加**，不该把默认那份保守名单顶掉。"""
    tree = {"0": [
        {"file_name": "泰罗六期班录像", "fid": "P1", "dir": True},
        {"file_name": "沧元图", "fid": "R1", "dir": True},
    ]}
    made = _fake_tree(monkeypatch, tree)

    source.QuarkOwnSource(_QuarkCfg(), exclude=("沧元图",)).pool(5)

    assert made == [], "默认名单 + 自定义项，两个都该被挡"


# --- 盘名清洗 ---

@pytest.mark.parametrize("raw,want", [
    # 实测夸克根目录那批：下划线既当题材前缀，又插在片名中间规避过滤
    ("爱情_剧情_阿_甘正_传", "阿甘正传"),
    ("奇幻_冒险_加勒_比海_盗", "加勒比海盗"),
    ("科幻_动作_星_际_穿_越", "星际穿越"),
    # 没有下划线的不动 —— 这条规则的依据是"下划线是分隔符"
    ("沧元图", "沧元图"),
    ("My Dearest", "My Dearest"),
    ("漫威蜘蛛侠系列三部合集 4K REMUX原盘", "漫威蜘蛛侠系列三部合集 4K REMUX原盘"),
    # 全是题材词 → 原样返回（别返回空）
    ("剧情_悬疑", "剧情_悬疑"),
    ("", ""),
])
def test_clean_drive_name(raw: str, want: str) -> None:
    assert source.clean_drive_name(raw) == want


def test_quark_own_parses_the_cleaned_name(monkeypatch) -> None:
    """不洗的话发出去的标题会是「爱情」—— 读者完全不知道是什么。"""
    from qqdrive.services.format_analysis import parse_title_slots

    assert parse_title_slots(source.clean_drive_name("爱情_剧情_阿_甘正_传")).name == "阿甘正传"

    _fake_quark(monkeypatch, [
        {"file_name": "爱情_剧情_阿_甘正_传", "fid": "F1", "dir": True},
    ])
    out = source.QuarkOwnSource(_QuarkCfg()).pool(1)

    assert out[0].name == "阿甘正传", "标题要用洗过的名字"
    assert out[0].origin == "爱情_剧情_阿_甘正_传", "origin 留盘上原名，好回溯"


# --- 工厂 ---

def test_make_source_picks_by_pan() -> None:
    assert isinstance(source.make_source("xunlei", None, ""), source.XunleiSource)
    assert isinstance(source.make_source("XUNLEI", None, ""), source.XunleiSource)
    assert isinstance(source.make_source("quark", None, "db.sqlite"), source.QuarkSource)


def test_make_source_rejects_unknown() -> None:
    with pytest.raises(source.SourceError, match="未知素材源"):
        source.make_source("baidu", None, "")


def test_quark_source_requires_cookie() -> None:
    class _Cfg:
        class quark:  # noqa: N801
            enabled = False

    with pytest.raises(source.SourceError, match="QUARK_COOKIE"):
        source.QuarkSource(_Cfg(), "x.sqlite").pool(1)


# --- 盘名 → 发帖标题（2026-10-13 实测：槽位解析器会把盘名切成残段）---

def test_drive_display_name_keeps_full_name() -> None:
    """盘名只**清洗**不**切分** —— 槽位解析器会把它们全切残。"""
    assert source.drive_display_name("中秋、国庆手抄报合集") == "中秋、国庆手抄报合集"
    assert source.drive_display_name("1-6年级上册语文生字组词课课贴") == \
        "1-6年级上册语文生字组词课课贴"
    assert source.drive_display_name("2026年浙江省考岗位表（附历年进面分数）") == \
        "2026年浙江省考岗位表（附历年进面分数）"


def test_drive_display_name_strips_operational_suffix() -> None:
    """「（保存后使用）」这类是对读者说的操作，不是资源名。"""
    assert source.drive_display_name("花少2七人格测试（保存后使用）") == "花少2七人格测试"
    assert source.drive_display_name("夸克1T空间领取（先转存再查看）") == "夸克1T空间领取"


def test_drive_display_name_strips_copy_marks_and_ext() -> None:
    """盘里一堆重名副本（`xxx(1)`），留着会让人以为是第 2 季。"""
    assert source.drive_display_name("pushclock闹钟(1)") == "pushclock闹钟"
    assert source.drive_display_name("字体.rar") == "字体"


def test_drive_display_name_unwraps_genre_prefix() -> None:
    """下划线既是题材前缀、也是插在片名中间规避过滤的记号。"""
    assert source.drive_display_name("爱情_剧情_阿_甘正_传") == "阿甘正传"


def test_is_noise_name_blocks_nav_and_bare_genre() -> None:
    for bad in ("点这里", "一下这里", "点击一下这里，自取", "目录", "手机版",
                "视频", "英剧", "国剧", "那****", "获取链接"):
        assert source.is_noise_name(bad), bad


def test_is_noise_name_keeps_real_names() -> None:
    for good in ("阿甘正传", "中秋、国庆手抄报合集", "2027版 一轮复习训练（高质量）",
                 "1-6年级上册语文生字组词课课贴"):
        assert not source.is_noise_name(good), good


def test_specs_of_picks_quality_marks() -> None:
    assert source._specs_of("XXX 4K REMUX原盘 杜比视界") == ("4K", "REMUX", "原盘", "杜比视界")


# --- 多账号：每个号必须是各自的客户端 ---

def test_quark_own_uses_given_cookie_over_cfg(monkeypatch) -> None:
    """传入的 cookie 优先 —— 否则"多账号"只是同一个号跑 N 遍。"""
    seen: list[str] = []

    class _FakeQuark:
        def __init__(self, cookie: str, **_kw) -> None:
            seen.append(cookie)

        def list_dir(self, fid="0", *, size=200):
            return [] if fid != "0" else _OWN_ITEMS[:1]

        def create_share(self, fids, title, **_kw):
            return "S1"

        def share_password(self, sid):
            return ("https://pan.quark.cn/s/fake", "abcd")

        def close(self):
            pass

    monkeypatch.setattr("qqdrive.services.quark.QuarkDrive", _FakeQuark)
    source.QuarkOwnSource(_QuarkCfg(), cookie="ck-account-2").pool(1)
    assert seen == ["ck-account-2"], "应当用传入账号的 cookie，不是 cfg 里那一个"


def test_quark_own_requires_cookie() -> None:
    class _Empty:
        class quark:  # noqa: N801
            cookie = ""
            enabled = False

    with pytest.raises(source.SourceError, match="夸克 cookie"):
        source.QuarkOwnSource(_Empty()).pool(1)
