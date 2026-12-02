# -*- coding: utf-8 -*-
"""出口 × 目标站 探针（2026-11-23）。

真实事故：三条天星出口**全都**拿得到自己的 IP（`probe_proxy` 全绿、
面板 `healthy=1`），却在知乎 v4 接口上统一回 `40353 need_login /
type=U4E3Z1`。导出症状是"知乎号被封了"，实际号好好的（`/me` 200），
只是那条 IP 进了知乎的反爬名单。

所以代理健康的判据必须有两问：
    ① 通路   —— 拿得到 IP 吗（`probe_proxy`）
    ② 平台接受 —— 这个 IP 平台收吗（本文件测的）

钉住四件事：
1. 平台应答 200 → 可用；
2. 确定性反爬拒绝（403 / 40352 / 40353 / unhuman）→ 不可用；
3. **探针自身失败（超时/异常）→ 可用**（未知不许当坏，同 `guest_ok`）；
4. 没绑号 / 不认识的平台 → 不打请求，直接可用。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.infra import egress  # noqa: E402


class _FakeResp:
    def __init__(self, status: int, text: str = "") -> None:
        self.status_code = status
        self.text = text


def _patch_get(monkeypatch, resp=None, exc=None):
    """替掉 curl_cffi 会话里的 get，返回 (记录调用参数)。"""
    calls: list[dict] = []

    def fake_get(url, **kw):
        calls.append({"url": url, **kw})
        if exc is not None:
            raise exc
        return resp

    import curl_cffi.requests as creq

    monkeypatch.setattr(creq, "get", fake_get)
    return calls


def test_ok_when_target_answers_200(monkeypatch) -> None:
    _patch_get(monkeypatch, _FakeResp(200, '{"id":"x"}'))
    ok, why = egress.probe_target_block("http://u:p@h:1", ["zhihu"])
    assert ok is True and why == ""


def test_blocked_on_40353(monkeypatch) -> None:
    body = ('{"error":{"need_login":true,"code":40353,'
            '"redirect":"https://www.zhihu.com/account/unhuman?type=U4E3Z1"}}')
    _patch_get(monkeypatch, _FakeResp(403, body))
    ok, why = egress.probe_target_block("http://u:p@h:1", ["zhihu"])
    assert ok is False
    assert "zhihu" in why


def test_blocked_on_unhuman_marker_even_with_200(monkeypatch) -> None:
    """200 但 body 是挑战页 —— 也算拒绝（真实形态：302 跟随后拿到 HTML）。"""
    _patch_get(monkeypatch, _FakeResp(200, "<html>请完成验证 unhuman</html>"))
    ok, _why = egress.probe_target_block("http://u:p@h:1", ["zhihu"])
    assert ok is False


def test_unknown_on_network_error(monkeypatch) -> None:
    """探针自身挂了 ≠ 出口有病。一次抖动不该把好出口摘掉。"""
    _patch_get(monkeypatch, exc=TimeoutError("boom"))
    ok, _why = egress.probe_target_block("http://u:p@h:1", ["zhihu"])
    assert ok is True


def test_unknown_on_5xx(monkeypatch) -> None:
    _patch_get(monkeypatch, _FakeResp(502, "bad gateway"))
    ok, _why = egress.probe_target_block("http://u:p@h:1", ["zhihu"])
    assert ok is True


def test_no_request_without_platform_or_proxy(monkeypatch) -> None:
    calls = _patch_get(monkeypatch, _FakeResp(200, "{}"))
    assert egress.probe_target_block("http://u:p@h:1", [])[0] is True
    assert egress.probe_target_block("", ["zhihu"])[0] is True
    # 不认识的平台（盘/无关）不该凭空打目标站
    assert egress.probe_target_block("http://u:p@h:1", ["quark"])[0] is True
    assert calls == []


def test_tieba_probe_uses_mo_root_not_search() -> None:
    """★ 踩过的坑：`/mo/q/m?kw=...` 对直连和代理**一样** 403（百度错误页），
    拿它当基线会把干净出口判成脏。基线必须是 `/mo/`。"""
    url, _ref = egress.TARGET_PROBE["tieba"]
    assert url.rstrip("/").endswith("/mo")
    assert "kw=" not in url
