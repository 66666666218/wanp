# -*- coding: utf-8 -*-
"""迅雷渠道适配器的**纯逻辑**测试（不发网络请求）。

覆盖三类曾经真的踩过的坑：

    * **简介复制失败就静默降级** —— 复制失败必须回退成"并进分享清单"，
      而不是"这次不带简介"（后者是静默降级，本仓的母题）
    * **非目录素材无处可复制** —— 要并进清单，不能直接失败
    * **幂等** —— 多轮投放会反复分享同一目录，简介不能一轮堆一个副本
    * **只搜根目录** —— 真素材全在子目录里，只搜根等于什么都找不到
"""

from __future__ import annotations


import pytest

from qqdrive.services import xunlei as xl


class _FakeXT:
    """假的 redian 模块：只记录被调用的形状。"""

    def __init__(self) -> None:
        self.shared: list[list[str]] = []
        self.copied: list[tuple[list[str], str]] = []
        self.fail_copy = False

    def _credentials(self) -> dict:
        return {"access_token": "x"}

    def _drive_headers(self, cred: dict) -> dict:
        return {}

    def _fresh_cred(self, cred: dict) -> dict:
        return cred

    def _with_captcha_retry(self, fn):
        return fn()

    def _batch_copy(self, h: dict, ids: list[str], to_parent: str) -> None:
        if self.fail_copy:
            raise RuntimeError("batchCopy 挂了")
        self.copied.append((ids, to_parent))

    def share_files(self, ids: list[str], expiration_days: str = "7",
                    cred: dict | None = None) -> dict:
        # ⚠️ `cred` 是多账号后加的：redian 的 share_files 本来就收这个参数，
        #    每个号用自己的凭据建链。fake 必须跟上真实签名，否则测的是错的形状。
        self.shared.append(list(ids))
        self.last_cred = cred
        return {"status": "ok", "share_url": "https://pan.xunlei.com/s/FAKE",
                "code": "abcd"}


@pytest.fixture()
def fake(monkeypatch) -> _FakeXT:
    xt = _FakeXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_intro_ids", lambda: ["INTRO1"])
    monkeypatch.setattr(xl, "_copy_into",
                        lambda ids, fid: (xt.copied.append((ids, fid)) or (True, ""))
                        if not xt.fail_copy else (False, "batchCopy 挂了"))
    return xt


def test_share_existing_copies_intro_into_folder(fake: _FakeXT, monkeypatch) -> None:
    """素材是单个目录 → 简介**复制进去**，分享清单里**只有那个目录**。"""
    monkeypatch.setattr(xl, "is_folder", lambda fid: True)
    out = xl.share_existing(["F1"])

    assert fake.shared == [["F1"]], "简介不该出现在分享清单里（它在目录里面）"
    assert fake.copied == [(["INTRO1"], "F1")]
    assert out["status"] == "ok"
    assert any("素材目录内" in s for s in out["steps"])


def test_share_existing_falls_back_when_copy_fails(fake: _FakeXT, monkeypatch) -> None:
    """复制失败 → **回退成并进清单**，而不是"不带简介"。"""
    fake.fail_copy = True
    monkeypatch.setattr(xl, "is_folder", lambda fid: True)
    out = xl.share_existing(["F1"])

    assert fake.shared == [["F1", "INTRO1"]]
    assert any("回退" in s for s in out["steps"])


def test_share_existing_appends_when_not_folder(fake: _FakeXT, monkeypatch) -> None:
    """素材不是目录 → 无处可复制，并进清单。"""
    monkeypatch.setattr(xl, "is_folder", lambda fid: False)
    xl.share_existing(["FILE1"])

    assert fake.shared == [["FILE1", "INTRO1"]]
    assert fake.copied == [], "不是目录就不该尝试往里复制"


def test_share_existing_without_intro(fake: _FakeXT, monkeypatch) -> None:
    monkeypatch.setattr(xl, "is_folder", lambda fid: True)
    xl.share_existing(["F1"], with_intro=False)

    assert fake.shared == [["F1"]]
    assert fake.copied == []


def test_share_existing_refuses_when_intro_unavailable(fake: _FakeXT, monkeypatch) -> None:
    """取不到简介就**不建链** —— 需求方口径是"发布的资源必须带简介"。

    发出去就收不回来了，宁可少发一条，也不能静默地发一条不合规的。
    """
    monkeypatch.setattr(xl, "_intro_ids", lambda: [])
    monkeypatch.setattr(xl, "is_folder", lambda fid: True)
    out = xl.share_existing(["F1"])

    assert out["status"] == "failed"
    assert fake.shared == [], "不该建链"
    assert any("不带简介不发" in s for s in out["steps"])


# --- 幂等（多轮投放会反复分享同一目录）---

def test_copy_into_skips_when_intro_already_there(monkeypatch) -> None:
    xt = _FakeXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [{"name": "简介.doc"}])
    monkeypatch.setattr(xl, "_name_map", lambda h: {"INTRO1": "简介.doc"})

    ok, note = xl._copy_into(["INTRO1"], "F1")

    assert ok is True
    assert xt.copied == [], "已在目录里就不该再复制（否则会出现 简介(1).doc）"
    assert "已存在" in note


def test_copy_into_copies_when_absent(monkeypatch) -> None:
    xt = _FakeXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [{"name": "别的文件.zip"}])
    monkeypatch.setattr(xl, "_name_map", lambda h: {"INTRO1": "简介.doc"})

    ok, note = xl._copy_into(["INTRO1"], "F1")

    assert ok is True and note == ""
    assert xt.copied == [(["INTRO1"], "F1")]


def test_copy_into_treats_copy_error_as_not_ok(monkeypatch) -> None:
    xt = _FakeXT()
    xt.fail_copy = True
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [])
    monkeypatch.setattr(xl, "_name_map", lambda h: {"INTRO1": "简介.doc"})

    ok, note = xl._copy_into(["INTRO1"], "F1")

    assert ok is False and "batchCopy" in note


# --- 检索范围 ---

def test_find_existing_searches_deep_pool(monkeypatch) -> None:
    """真素材在子目录里 —— 只搜根目录会报"盘里没有"（实测踩过）。"""
    monkeypatch.setattr(xl, "search_pool", lambda force=False: [
        {"name": "根上的东西", "kind": "drive#folder", "id": "R1"},
        {"name": "高性价比人生指南pdf", "kind": "drive#folder", "id": "D1"},
    ])
    hit = xl.find_existing("高性价比人生指南pdf")

    assert hit is not None and hit["id"] == "D1"


def test_find_existing_prefers_folder(monkeypatch) -> None:
    monkeypatch.setattr(xl, "search_pool", lambda force=False: [
        {"name": "沧元图", "kind": "drive#file", "id": "F1"},
        {"name": "沧元图", "kind": "drive#folder", "id": "D1"},
    ])
    assert xl.find_existing("沧元图")["id"] == "D1"


def test_find_existing_rejects_too_short(monkeypatch) -> None:
    monkeypatch.setattr(xl, "search_pool",
                        lambda force=False: pytest.fail("不该去搜"))
    assert xl.find_existing("a") is None


def test_intro_dir_name_reads_env(monkeypatch) -> None:
    """简介目录名必须读环境变量（原实现读不存在的 config.settings，静默失效）。"""
    monkeypatch.setenv("PAN_INTRO_XUNLEI_DIR", "我的简介目录")
    assert xl._intro_dir_name() == "我的简介目录"


def test_intro_ids_reads_env(monkeypatch) -> None:
    """_intro_ids 必须读环境变量决定简介目录（不再依赖 config.settings）。"""
    monkeypatch.setenv("PAN_INTRO_XUNLEI_DIR", "我的简介目录")

    captured: dict = {}

    class _FakeXT2(_FakeXT):
        def _intro_file_ids(self, h, intro_dir, parent=""):
            captured["dir"] = intro_dir
            return ["INTRO1", "INTRO2"]

    monkeypatch.setattr(xl, "_load", lambda: _FakeXT2())

    ids = xl._intro_ids()
    assert ids == ["INTRO1", "INTRO2"]
    assert captured["dir"] == "我的简介目录"
