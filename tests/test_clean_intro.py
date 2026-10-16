# -*- coding: utf-8 -*-
"""clean_intro 通用「去引流 + 加简介」逻辑测试（不发网络请求）。

守护两条关键不变量：
    * dry-run（默认）只记录、绝不执行删除/复制；
    * 强模式引流删除、弱模式只报告；我们的简介受保护、且已存在则免拷。
"""

from __future__ import annotations

from qqdrive.services.clean_intro import CleanIntroReport, clean_and_intro


class _FakeClient:
    """满足 PanCleanClient 协议的假适配器：记录所有动作。"""

    def __init__(self, items: list[dict], intro_items: list[dict], *,
                 intro_present: bool = False) -> None:
        self._items = items
        self._intro_items = intro_items
        self._intro_present = intro_present
        self.deleted: list[list[str]] = []
        self.copied: list[list[dict]] = []

    @property
    def intro_items(self) -> list[dict]:
        return self._intro_items

    def list_dir(self, fid: str) -> list[dict]:
        if self._intro_present:
            # 简介已在目录里 ⇒ clean_and_intro 应判定免拷
            return self._items + [dict(i) for i in self._intro_items]
        return list(self._items)

    def delete_files(self, ids: list[str], *, dry_run: bool) -> int:
        if dry_run:
            return 0
        self.deleted.append(list(ids))
        return len(ids)

    def copy_into(self, src_items: list[dict], dest: str, *, dry_run: bool) -> list[str]:
        if dry_run:
            return [str(i.get("fid")) for i in src_items]
        self.copied.append(list(src_items))
        return [str(i.get("fid")) for i in src_items]


def _item(name: str, fid: str = "", is_dir: bool = False) -> dict:
    return {"fid": fid or name, "file_name": name, "size": 1024, "dir": is_dir}


def test_dry_run_only_logs_no_side_effects():
    items = [_item("资源第1集.mp4", "F1"), _item("加群领后续资源.txt", "P1")]
    intro = [_item("简介.doc", "I1")]
    c = _FakeClient(items, intro)
    rep = clean_and_intro("DIR", client=c, dry_run=True)
    # 没真删、没真拷
    assert c.deleted == [] and c.copied == []
    # 但记录里标了将删/将拷
    assert rep.deleted == ["P1"]
    assert rep.copied == ["I1"]
    assert any("[dry-run]" in a for a in rep.actions)


def test_live_run_deletes_strong_and_copies_intro():
    items = [_item("资源第1集.mp4", "F1"), _item("加群领后续资源.txt", "P1")]
    intro = [_item("简介.doc", "I1")]
    c = _FakeClient(items, intro)
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.deleted == [["P1"]]
    assert c.copied == [[intro[0]]]
    assert "简介.doc" in rep.copied_names


def test_weak_promo_not_deleted():
    # 「使用帮助.txt」命中弱模式，只报告、不删
    items = [_item("资源第1集.mp4", "F1"), _item("使用帮助.txt", "W1")]
    c = _FakeClient(items, [])
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.deleted == []
    assert rep.deleted == []


def test_our_intro_is_protected_from_deletion():
    # 即便简介名字里撞了某个词，也不该进删除名单
    intro = [_item("简介.doc", "I1")]
    c = _FakeClient(intro, intro)
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.deleted == []
    assert rep.deleted == []


def test_intro_already_present_skips_copy():
    items = [_item("资源第1集.mp4", "F1")]
    intro = [_item("简介.doc", "I1")]
    c = _FakeClient(items, intro, intro_present=True)
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.copied == []
    assert any("免复制" in a for a in rep.actions)


def test_real_resource_with_ad_suffix_not_deleted():
    # 「资源【先保存才能看】.rar」是真伪标的广告后缀，剥括号后不含强模式
    items = [_item("资源【先保存才能看】.rar", "R1")]
    c = _FakeClient(items, [])
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.deleted == []
    assert rep.deleted == []


def test_dirs_never_deleted():
    items = [_item("加群领资源的目录", "D1", is_dir=True)]
    c = _FakeClient(items, [])
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.deleted == []


# --- 回归：我们自己的宣传图差点被当引流删掉（2026-10-15 00:00 轮 27 次）---
# 「招兼职代发日入200-500.jpg」命中过 promo.STRONG_PATTERNS 的 `代发日入`，
# 当时它已在简介目录里，靠"运行时从简介目录现取保护名单"才没真删成。
# 但那层保护**在凭据故障时会凭空消失**（intro_items 取不到 ⇒ 名单为空），
# 所以 PROTECT_NAMES 静态兜底必须独立成立 —— 下面两条各守一层。

_RECRUIT_IMG = "招兼职代发日入200-500.jpg"


def test_our_recruit_image_never_deleted_without_intro_dir():
    """简介目录取不到（intro_items 为空）时，静态 PROTECT_NAMES 必须兜住。"""
    items = [_item("资源第1集.mp4", "F1"), _item(_RECRUIT_IMG, "R1")]
    c = _FakeClient(items, [])                       # ← 简介目录凭据故障场景
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.deleted == []
    assert rep.deleted == []
    assert rep.deleted_names == []


def test_our_recruit_image_not_deleted_when_it_is_the_intro():
    """简介目录正常取到时，它作为简介入场，同样不进删除名单。"""
    intro = [_item(_RECRUIT_IMG, "R1")]
    items = [_item("资源第1集.mp4", "F1")]           # 资源目录里还没有这张图
    c = _FakeClient(items, intro)
    rep = clean_and_intro("DIR", client=c, dry_run=False)
    assert c.deleted == []
    assert _RECRUIT_IMG in rep.copied_names


# --- 百度适配器（live-account 路径，单独覆盖）---

class _FakeBaiduBase:
    def __init__(self, items: list[dict], intro_items: list[dict]) -> None:
        self._items = items
        self._intro = intro_items
        self.deleted: list[list[str]] = []
        self.copied: list[tuple[str, list[str]]] = []

    def list_dir(self, dir_path: str = "/"):
        # 路径相关：/intro 返回简介条目，其余返回资源条目
        if dir_path == "/intro":
            return [dict(i) for i in self._intro]
        return list(self._items)

    def delete_paths(self, paths: list[str], *, bdstoken: str = "") -> int:
        self.deleted.append(list(paths))
        return len(paths)

    def copy_into(self, dest_dir: str, src_paths: list[str], *, bdstoken: str = "") -> dict:
        self.copied.append((dest_dir, list(src_paths)))
        return {"errno": 0}


class _FakeBaidu:
    def __init__(self, base: _FakeBaiduBase) -> None:
        self._base = base

    def list_dir(self, dir_path: str = "/"):
        return self._base.list_dir(dir_path)


def test_baidu_adapter_normalizes_and_delegates():
    base = _FakeBaiduBase(
        items=[{"server_filename": "资源第1集.mp4", "path": "/r/1.mp4", "size": 1024,
                "isdir": False},
               {"server_filename": "加群领后续资源.txt", "path": "/r/p.txt", "size": 512,
                "isdir": False}],
        intro_items=[{"server_filename": "简介.doc", "path": "/intro/简介.doc", "size": 100,
                     "isdir": False}],
    )
    from qqdrive.services.clean_intro import BaiduCleanClient, clean_and_intro
    c = BaiduCleanClient(_FakeBaidu(base), intro_dir="/intro")
    # 归一化：fid 用 path，dir 来自 isdir
    lst = c.list_dir("/r")
    assert lst[0]["fid"] == "/r/1.mp4" and lst[0]["dir"] is False
    assert lst[1]["fid"] == "/r/p.txt"

    rep = clean_and_intro("/r", client=c, dry_run=False)
    # 删引流（按 path）照旧
    assert base.deleted == [["/r/p.txt"]]
    # ⚠️ 但简介**不再复制进目录**：百度 `opera=copy` 路由不可用（errno=2，
    # 2026-10-10 redian 实测 6 种参数形态全挂）。改由建链时并进分享 ——
    # 见 `BaiduOwnSource.pool` 与 `test_baidu_intro_goes_into_share_not_dir`。
    assert base.copied == [], "百度不该再尝试盘内复制（注定失败）"
    assert any("并进分享" in a for a in rep.actions), rep.actions


def test_baidu_copy_supported_is_false():
    """百度适配器必须自报「不支持盘内复制」—— 这是 2026-10-16 的定案，
    防的是"看着配了简介、其实一条都没进去"的静默瘫痪。"""
    from qqdrive.services.clean_intro import BaiduCleanClient
    assert BaiduCleanClient.copy_supported is False
    assert BaiduCleanClient.copy_note


def test_baidu_delete_failure_is_loud():
    """删除失败必须抛（日志记 ⚠️），不能吞成 0 —— 静默的 0 分不清
    "没删成"和"本来就没有"（2026-10-16 血的教训）。"""
    from qqdrive.services.clean_intro import BaiduCleanClient

    class _Boom(_FakeBaiduBase):
        def __init__(self) -> None:
            super().__init__(
                items=[{"server_filename": "加群领后续资源.txt",
                        "path": "/r/p.txt", "size": 512, "isdir": False}],
                intro_items=[])

        def delete_paths(self, paths, *, bdstoken=""):
            raise RuntimeError("会话炸了")

    c = BaiduCleanClient(_FakeBaidu(_Boom()), intro_dir="/intro")
    rep = clean_and_intro("/r", client=c, dry_run=False)
    assert any("删除引流失败" in a for a in rep.actions), rep.actions
    assert rep.deleted == []


def test_baidu_intro_goes_into_share_not_dir(tmp_path, monkeypatch):
    """百度简介的归宿是**分享**不是目录（2026-10-16 定案，端到端钉住）。

    盘内复制路由是死的（`opera=copy` errno=2，redian 2026-10-10 实测
    6 种参数形态全挂、自转存也被百度挡），所以：
      · `clean_and_intro` 对百度**跳过复制**（copy_supported=False）；
      · 真正的落点是 `BaiduOwnSource.pool()` 建链时把简介路径并进
        `share_paths` 的 path_list（混合 path_list 已实测：资源目录 +
        4 个简介文件建链 errno=0，分享页元数据确认 5 项全在内）。
    ⚠️ 这条测试守护的是"配了简介就必须真能到读者手里" —— 之前的实现
    （复制进目录）在百度上是**静默不干活**的，dry-run 时代完全看不出来。
    """
    monkeypatch.setenv("PUBLISH_CLEAN_DRYRUN", "false")
    monkeypatch.setenv("PAN_INTRO_BAIDU_DIR", "监控简介")

    from qqdrive.services import baidu as bq
    from qqdrive.services.source import BaiduOwnSource

    shared: list[list[str]] = []

    class _FakeClient:
        """够用的假百度客户端：根目录 + 简介目录 + 一个资源目录。"""

        def list_dir(self, dir_path="/"):
            if dir_path == "/":
                return [
                    {"server_filename": "监控简介", "path": "/监控简介",
                     "isdir": True, "size": 0},
                    {"server_filename": "青蛇传", "path": "/来自AI/青蛇传",
                     "isdir": True, "size": 4096},
                ]
            if dir_path == "/监控简介":
                return [{"server_filename": "简介.doc",
                         "path": "/监控简介/简介.doc", "isdir": False, "size": 100}]
            return []

        def share_paths(self, paths, **kw):
            shared.append(list(paths))
            return "https://pan.baidu.com/s/1fake", "8888"

        def close(self):
            pass

    monkeypatch.setattr(bq, "BaiduOwnClient", lambda cookie, **kw: _FakeClient())
    src = BaiduOwnSource(cookie="BDUSS=fake")
    out = src.pool(3, log=lambda _m: None)
    assert [r.name for r in out] == ["青蛇传"], (
        f"只能选到真资源；实测抓到过 {r.name!r} 被当资源（简介目录及内容不是资源）")
    assert shared, "应当建了链"
    first = shared[0]
    assert "/来自AI/青蛇传" in first, "资源本身要分享"
    assert "/监控简介/简介.doc" in first, "简介必须并进分享的 path_list（百度唯一通路）"
    assert len(first) == 2, f"分享里只应有 资源+简介，实得 {first}"
