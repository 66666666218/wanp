# -*- coding: utf-8 -*-
"""夸克客户端测试（不发网络请求）。

覆盖 Layer 2 新增的服务端复制原语 copy_into：
    * 目标目录已存在同名同大小 → 免复制（幂等，不制造 简介(1).doc）
    * 不存在 → 调 /1/clouddrive/file/copy，按 (名字,大小) 轮询落地
    * 复制任务未在超时内落地 → 抛错（杜绝"看起来成功"的假落地）
"""

from __future__ import annotations

from qqdrive.services.quark import QuarkDrive, QuarkError


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.status_code = 200

    def json(self) -> dict:
        return self._payload


class _FakeHttp:
    """按 URL 子串分发的假 httpx 客户端；每个 key 对应一串按顺序弹出的响应。"""

    def __init__(self, scenarios: dict[str, list[dict]]) -> None:
        self._scenarios = scenarios
        self.calls: list[tuple] = []

    def _pick(self, url: str) -> dict:
        for key, lst in self._scenarios.items():
            if key in url and lst:
                return lst.pop(0)
        return {"code": 0, "data": {}}

    def get(self, url: str, params=None):
        self.calls.append(("GET", url))
        return _FakeResp(self._pick(url))

    def post(self, url: str, params=None, json=None):
        self.calls.append(("POST", url, json))
        return _FakeResp(self._pick(url))


def _make_quark(scenarios: dict[str, list[dict]]) -> QuarkDrive:
    q = QuarkDrive("dummy-cookie")
    q._client = _FakeHttp(scenarios)         # noqa: SLF001 - 测试替换传输层
    return q


def test_copy_into_skips_when_already_present():
    """目标目录里已有同名同大小的简介 → 不复制，直接返回已存在的 fid。"""
    q = _make_quark({
        "/1/clouddrive/file/sort": [{"code": 0, "data": {
            "list": [{"fid": "L1", "file_name": "简介.doc", "size": 1024,
                      "file_type": 1}]}}],
        "/1/clouddrive/file/copy": [{"code": 0, "data": {}}],
    })
    out = q.copy_into([{"fid": "I1", "file_name": "简介.doc", "size": 1024}], "D1")
    assert out == ["L1"]
    # 没发起复制请求
    assert all(c[0] != "POST" for c in q._client.calls)   # noqa: SLF001


def test_copy_into_copies_when_absent():
    """目标目录没有简介 → 调复制接口，并轮询到落地。"""
    q = _make_quark({
        "/1/clouddrive/file/sort": [
            {"code": 0, "data": {"list": []}},                       # 复制前：空
            {"code": 0, "data": {"list": [                          # 轮询：已落地
                {"fid": "L1", "file_name": "简介.doc", "size": 1024, "file_type": 1}]}},
        ],
        "/1/clouddrive/file/copy": [{"code": 0, "data": {}}],
    })
    out = q.copy_into([{"fid": "I1", "file_name": "简介.doc", "size": 1024}], "D1")
    assert out == ["L1"]
    assert any(c[0] == "POST" and "file/copy" in c[1] for c in q._client.calls)  # noqa: SLF001


def test_copy_into_raises_when_not_landed():
    """复制任务发起了但始终没落地 → 抛错，绝不返回假成功。"""
    q = _make_quark({
        # 两次 list 都只有旧文件、没有刚复制的（大小不同 ⇒ 不算落地）
        "/1/clouddrive/file/sort": [
            {"code": 0, "data": {"list": []}},
            {"code": 0, "data": {"list": [{"fid": "OLD", "file_name": "简介.doc",
                                          "size": 999, "file_type": 1}]}},
        ],
        "/1/clouddrive/file/copy": [{"code": 0, "data": {}}],
    })
    import pytest
    with pytest.raises(QuarkError):
        q.copy_into([{"fid": "I1", "file_name": "简介.doc", "size": 1024}], "D1",
                    timeout=2.0)
