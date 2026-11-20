"""接口级权限回归：admin / operator / viewer 三档。

`server/authz.py` 是本次体检发现的 5 个无测试模块之一，而它是
backup / license / cloud_license / mp 等破坏性操作的唯一闸门 ——
写错一行就等于把删备份、换卡密这类操作交给 viewer。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.authz import current_user, is_admin, require_admin


def _req(user=None):
    """构造一个只带 request.state.user 的最小假 Request。"""
    return SimpleNamespace(state=SimpleNamespace(user=user))


class TestIsAdmin:
    def test_no_session_is_admin(self):
        """本机自用 / API_TOKEN 场景：request.state.user 为空即视为管理员。

        这是刻意的 —— 单机版没有团队账号时，不该被自己的权限系统拦住。
        """
        assert is_admin(_req()) is True

    @pytest.mark.parametrize("role", ["admin"])
    def test_admin_role(self, role):
        assert is_admin(_req(SimpleNamespace(role=role))) is True

    @pytest.mark.parametrize("role", ["operator", "viewer"])
    def test_non_admin_roles(self, role):
        assert is_admin(_req(SimpleNamespace(role=role))) is False


class TestRequireAdmin:
    def test_passes_for_admin(self):
        require_admin(_req(SimpleNamespace(role="admin")))  # 不抛异常即通过

    def test_passes_without_session(self):
        require_admin(_req())

    @pytest.mark.parametrize("role", ["operator", "viewer"])
    def test_raises_403(self, role):
        with pytest.raises(HTTPException) as ei:
            require_admin(_req(SimpleNamespace(role=role)))
        assert ei.value.status_code == 403
        assert "管理员" in ei.value.detail


def test_current_user_reads_request_state():
    user = SimpleNamespace(role="operator", username="u1")
    assert current_user(_req(user)) is user

    assert current_user(_req()) is None


def test_missing_state_user_attr_treated_as_no_session():
    """真实 Request 在未经过鉴权中间件时也没有 user 属性。"""
    req = SimpleNamespace(state=SimpleNamespace())
    assert current_user(req) is None
    assert is_admin(req) is True
