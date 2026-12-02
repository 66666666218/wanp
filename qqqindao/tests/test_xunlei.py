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

    def _with_captcha_retry(self, fn, cred=None):
        # ⚠️ `cred` 是真实签名的一部分（续签要续**同一个号**的 captcha），
        #    fake 必须跟上，否则测的是错的形状。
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
    """_intro_ids 必须读环境变量决定简介目录（不再依赖 config.settings）。

    ⚠️ 探针从 `xt._intro_file_ids` 换成了本模块的 `_paged_intro_ids`
    （2026-10-20）：redian 那个只列**第一页**，简介目录一旦被新资源挤出前 200 条
    就永远找不到 —— 那天迅雷整圈素材 100% 建链失败，一轮少 5 条素材。
    这里要钉的语义没变：**目录名来自环境变量，且真的传给了下游**。
    """
    monkeypatch.setenv("PAN_INTRO_XUNLEI_DIR", "我的简介目录")

    captured: dict = {}

    def _fake_paged(xt, h, intro_dir):
        captured["dir"] = intro_dir
        return ["INTRO1", "INTRO2"]

    monkeypatch.setattr(xl, "_paged_intro_ids", _fake_paged)
    monkeypatch.setattr(xl, "_load", lambda: _FakeXT())

    ids = xl._intro_ids()
    assert ids == ["INTRO1", "INTRO2"]
    assert captured["dir"] == "我的简介目录"


# ---------------------------------------------------------------------------
# 删除原语（2026-10-16 新增：从 redian `trash_files` 移植）
#
# 这组测试钉住三件事：① 走的是**路径带 id** 的 DELETE，不是 `/files/trash`；
# ② 包了 captcha 自愈；③ 重试语义下"已删掉的 id"不能把整次重试卡死。
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status: int, body=None) -> None:
        self.status_code = status
        if isinstance(body, dict):
            self._payload = body
            self.text = str(body)
        else:
            self._payload = None
            self.text = body or ""

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _DeleteXT:
    """只记录删除调用的假 redian 模块。"""

    def __init__(self) -> None:
        self._API = "https://api.xunlei.test"
        self.deleted_urls: list[str] = []
        self.captcha_retries = 0
        self.renews = 0

    def _credentials(self) -> dict:
        return {"access_token": "x"}

    def _drive_headers(self, cred: dict) -> dict:
        return {"h": "1"}

    def _fresh_cred(self, cred: dict) -> dict:
        return cred

    def _json(self, resp) -> dict:
        """复刻 redian 语义：captcha_invalid → 抛 `_CaptchaExpiredStub`。"""
        try:
            d = resp.json()
        except ValueError:
            return {}
        if isinstance(d, dict) and d.get("error") == "captcha_invalid":
            raise _CaptchaExpiredStub("验证码无效")
        return d

    def _with_captcha_retry(self, fn, cred=None):
        # 复刻 redian 的真实语义：只重试一次，重试前续签（续签计数放 `renews`）。
        self.captcha_retries += 1
        for attempt in (0, 1):
            try:
                return fn()
            except _CaptchaExpiredStub:
                if attempt:
                    raise
                self.renews += 1
        raise AssertionError("unreachable")


def _fake_delete(xt: _DeleteXT, plan: dict[str, _Resp]):
    """造一个假 requests.delete：按 url 最后一段查 plan，未命中回 200。"""

    def _delete(url: str, headers=None, timeout=None):  # noqa: ANN001
        xt.deleted_urls.append(url)
        fid = url.rstrip("/").rsplit("/", 1)[-1]
        return plan.get(fid, _Resp(200, "{}"))

    return _delete


def test_delete_file_uses_path_id_and_captcha_retry(monkeypatch) -> None:
    """删除必须走 `DELETE /drive/v1/files/{id}`（不是 `/files/trash`）且包 captcha 自愈。"""
    xt = _DeleteXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {"access_token": "x"})
    monkeypatch.setattr("requests.delete", _fake_delete(xt, {}))

    out = xl.delete_file("FILE123")

    assert out == {"id": "FILE123", "deleted": True}
    assert xt.deleted_urls == ["https://api.xunlei.test/drive/v1/files/FILE123"]
    assert "/trash" not in xt.deleted_urls[0], "/files/trash 不是删除接口"
    assert xt.captcha_retries == 1, "裸调会撞 captcha_invalid，必须走自愈"


def test_delete_file_raises_on_server_error(monkeypatch) -> None:
    """真错误要抛出来，不能假装删成功了。"""
    xt = _DeleteXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {})
    monkeypatch.setattr("requests.delete",
                        _fake_delete(xt, {"F1": _Resp(500, "boom")}))

    with pytest.raises(xl.XunleiError):
        xl.delete_file("F1")


def test_delete_with_tolerates_already_gone(monkeypatch) -> None:
    """404 / `file_not_found` 视作成功 —— 否则 captcha 重试会卡在已删掉的 id 上。"""
    xt = _DeleteXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {})
    monkeypatch.setattr("requests.delete",
                        _fake_delete(xt, {"F1": _Resp(404, "file_not_found")}))

    assert xl.delete_file("F1")["deleted"] is True


def test_delete_file_self_heals_on_captcha_invalid(monkeypatch) -> None:
    """删除撞 `captcha_invalid` 也要能自愈。

    ★ 回归点：`_delete_with` 若直接抛 `XunleiError`，`_with_captcha_retry`
      **接不住**（它只认 `_CaptchaExpired`）⇒ captcha 一过期删除就永久失败。
      正确做法是先过 `xt._json(r)`。这正是 2026-10-16 实测"迅雷换图换不了"的根因。
    """
    xt = _DeleteXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {})

    n = {"i": 0}

    def _delete(url, headers=None, timeout=None):  # noqa: ANN001
        xt.deleted_urls.append(url)
        n["i"] += 1
        if n["i"] == 1:                              # 第一次：captcha 过期
            return _Resp(400, {"error": "captcha_invalid", "error_code": 9})
        return _Resp(200, {})

    monkeypatch.setattr("requests.delete", _delete)

    out = xl.delete_file("F1")

    assert out == {"id": "F1", "deleted": True}
    assert xt.renews == 1, "必须续签过一次"
    assert len(xt.deleted_urls) == 2, "过期 → 续签 → 重试一次"


def test_delete_by_name_removes_all_matches(monkeypatch) -> None:
    """同名的多个文件要**全删**（百度那边有"同名被自动改名"的先例）。"""
    xt = _DeleteXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {})
    monkeypatch.setattr("requests.delete", _fake_delete(xt, {}))
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [
        {"id": "A", "name": "旧图.jpg"},
        {"id": "B", "name": "别的.zip"},
        {"id": "C", "name": "旧图.jpg"},
    ])

    out = xl.delete_by_name("旧图.jpg", parent_id="DIR1")

    assert sorted(out["deleted"]) == ["A", "C"]
    assert len(xt.deleted_urls) == 2
    assert all("别的" not in u for u in xt.deleted_urls), "不该误删其它文件"


def test_delete_many_reports_failures_without_raising(monkeypatch) -> None:
    """批量删除不抛异常：一个失败不影响另一个，失败项如实列出。"""
    xt = _DeleteXT()
    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {})
    monkeypatch.setattr("requests.delete",
                        _fake_delete(xt, {"BAD": _Resp(403, "denied")}))

    out = xl.delete_many(["OK1", "BAD", "OK2"])

    assert out["deleted"] == ["OK1", "OK2"]
    assert [f["id"] for f in out["failed"]] == ["BAD"]
    assert "XunleiError" in out["failed"][0]["error"]


# ---------------------------------------------------------------------------
# captcha 自愈：`upload_file` 必须走 `xt._json`（2026-10-16 实测修）
# ---------------------------------------------------------------------------

class _CaptchaExpiredStub(RuntimeError):
    """复刻 redian `_CaptchaExpired` 的语义占位。"""


def test_upload_file_self_heals_on_captcha_invalid(tmp_path, monkeypatch) -> None:
    """`captcha_invalid` 要能自动续签重试 —— 前提是走 `xt._json` 而非裸 `r.json()`。

    ★ 回归点：裸 `r.json()` 时，错误只是响应体里的一个 dict，外层只看到
      "建文件失败"，**根本不知道这是 captcha 过期** ⇒ 续签永远不触发 ⇒
      症状是"迅雷上传过一阵子就神秘失效"。这正是 2026-10-16 实测撞到的。
    """
    src = tmp_path / "图.jpg"
    src.write_bytes(b"x" * 32)

    created: list[int] = []

    class _R:
        def __init__(self, payload=None, status: int = 200) -> None:
            self._p = payload
            self.status_code = status
            self.text = ""

        def json(self):
            return self._p

    class _XT:
        _API = "https://api.xunlei.test"

        def __init__(self) -> None:
            self.renewed = 0

        def _credentials(self) -> dict:
            return {"access_token": "x"}

        def _drive_headers(self, cred: dict) -> dict:
            return {}

        def _fresh_cred(self, cred: dict) -> dict:
            return cred

        def _json(self, resp) -> dict:
            d = resp.json() or {}
            if isinstance(d, dict) and d.get("error") == "captcha_invalid":
                raise _CaptchaExpiredStub("验证码无效")
            return d

        def _with_captcha_retry(self, fn, cred=None):
            for attempt in (0, 1):
                try:
                    return fn()
                except _CaptchaExpiredStub:
                    if attempt:
                        raise
                    self.renewed += 1          # 续签
            raise AssertionError("unreachable")

    xt = _XT()

    def _post(url, **kw):
        if "json" in kw:                        # ① 建文件
            created.append(1)
            if len(created) == 1:               # 第一次：captcha 过期
                return _R({"error": "captcha_invalid", "error_code": 9})
            return _R({"form": {"url": "https://oss.test/up",
                                "multi_parts": {"Signature": "s"}},
                       "file": {"id": "NEW1"}})
        return _R(status=204)                   # ② OSS 表单上传

    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {"access_token": "x"})
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [])
    monkeypatch.setattr("requests.post", _post)

    out = xl.upload_file(str(src), parent_id="DIR1", file_name="图.jpg")

    assert xt.renewed == 1, "必须触发过一次续签"
    assert out["id"] == "NEW1" and out["skipped"] is False
    assert len(created) == 2, "第一次 captcha 过期 → 续签 → 重试一次"


def test_upload_file_still_reports_hard_failure(monkeypatch, tmp_path) -> None:
    """非 captcha 的失败仍要如实抛出（别把真错误吞成"重试中"）。"""
    src = tmp_path / "图.jpg"
    src.write_bytes(b"x" * 8)

    class _R:
        status_code = 200
        text = ""

        def json(self):
            return {"error": "some_other_error"}

    class _XT:
        _API = "https://api.xunlei.test"

        def _credentials(self): return {}
        def _drive_headers(self, cred): return {}
        def _fresh_cred(self, cred): return cred
        def _json(self, resp): return resp.json()
        def _with_captcha_retry(self, fn, cred=None): return fn()

    monkeypatch.setattr(xl, "_load", lambda: _XT())
    monkeypatch.setattr(xl, "_cred", lambda: {})
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [])
    monkeypatch.setattr("requests.post", lambda url, **kw: _R())

    with pytest.raises(xl.XunleiError, match="建文件失败"):
        xl.upload_file(str(src), parent_id="DIR1", file_name="图.jpg")


# ---------------------------------------------------------------------------
# captcha 自愈：`upload_file` 必须走 `xt._json`（2026-10-16 实测修）
# ---------------------------------------------------------------------------

class _CaptchaExpiredStub(RuntimeError):
    """复刻 redian `_CaptchaExpired` 的语义占位。"""


def test_upload_file_self_heals_on_captcha_invalid(tmp_path, monkeypatch) -> None:
    """`captcha_invalid` 要能自动续签重试 —— 前提是走 `xt._json` 而非裸 `r.json()`。

    ★ 回归点：裸 `r.json()` 时，错误只是响应体里的一个 dict，外层只看到
      "建文件失败"，**根本不知道这是 captcha 过期** ⇒ 续签永远不触发 ⇒
      症状是"迅雷上传过一阵子就神秘失效"。这正是 2026-10-16 实测撞到的。
    """
    src = tmp_path / "图.jpg"
    src.write_bytes(b"x" * 32)

    created: list[int] = []

    class _R:
        def __init__(self, payload=None, status: int = 200) -> None:
            self._p = payload
            self.status_code = status
            self.text = ""

        def json(self):
            return self._p

    class _XT:
        _API = "https://api.xunlei.test"

        def __init__(self) -> None:
            self.renewed = 0

        def _credentials(self) -> dict:
            return {"access_token": "x"}

        def _drive_headers(self, cred: dict) -> dict:
            return {}

        def _fresh_cred(self, cred: dict) -> dict:
            return cred

        def _json(self, resp) -> dict:
            d = resp.json() or {}
            if isinstance(d, dict) and d.get("error") == "captcha_invalid":
                raise _CaptchaExpiredStub("验证码无效")
            return d

        def _with_captcha_retry(self, fn, cred=None):
            for attempt in (0, 1):
                try:
                    return fn()
                except _CaptchaExpiredStub:
                    if attempt:
                        raise
                    self.renewed += 1          # 续签
            raise AssertionError("unreachable")

    xt = _XT()

    def _post(url, **kw):
        if "json" in kw:                        # ① 建文件
            created.append(1)
            if len(created) == 1:               # 第一次：captcha 过期
                return _R({"error": "captcha_invalid", "error_code": 9})
            return _R({"form": {"url": "https://oss.test/up",
                                "multi_parts": {"Signature": "s"}},
                       "file": {"id": "NEW1"}})
        return _R(status=204)                   # ② OSS 表单上传

    monkeypatch.setattr(xl, "_load", lambda: xt)
    monkeypatch.setattr(xl, "_cred", lambda: {"access_token": "x"})
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [])
    monkeypatch.setattr("requests.post", _post)

    out = xl.upload_file(str(src), parent_id="DIR1", file_name="图.jpg")

    assert xt.renewed == 1, "必须触发过一次续签"
    assert out["id"] == "NEW1" and out["skipped"] is False
    assert len(created) == 2, "第一次 captcha 过期 → 续签 → 重试一次"


def test_upload_file_still_reports_hard_failure(monkeypatch, tmp_path) -> None:
    """非 captcha 的失败仍要如实抛出（别把真错误吞成"重试中"）。"""
    src = tmp_path / "图.jpg"
    src.write_bytes(b"x" * 8)

    class _R:
        status_code = 200
        text = ""

        def json(self):
            return {"error": "some_other_error"}

    class _XT:
        _API = "https://api.xunlei.test"

        def _credentials(self): return {}
        def _drive_headers(self, cred): return {}
        def _fresh_cred(self, cred): return cred
        def _json(self, resp): return resp.json()
        def _with_captcha_retry(self, fn, cred=None): return fn()

    monkeypatch.setattr(xl, "_load", lambda: _XT())
    monkeypatch.setattr(xl, "_cred", lambda: {})
    monkeypatch.setattr(xl, "_list_with", lambda h, fid: [])
    monkeypatch.setattr("requests.post", lambda url, **kw: _R())

    with pytest.raises(xl.XunleiError, match="建文件失败"):
        xl.upload_file(str(src), parent_id="DIR1", file_name="图.jpg")
