"""请求模型回归：边界值必须真的被挡住。

`server/schemas.py` 是本次体检发现的 5 个无测试模块之一。它存在的唯一理由
就是挡住脏输入（响应侧刻意用 dict，见模块 docstring），所以这里测的是
"什么输入会被拒"，而不是字段有没有默认值。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.schemas import (
    BackupRestoreIn,
    MpBulkIn,
    MpImportIn,
    MpProxyAssignIn,
    MpProxyIn,
    NurtureIn,
    PickIn,
    PushIn,
    RewriteIn,
    TeamBootstrapIn,
    TeamLoginIn,
    TeamUserIn,
    TeamUserPatchIn,
)


class TestRewriteIn:
    def test_defaults(self):
        m = RewriteIn()
        assert m.variants == 3
        assert m.push is False
        assert m.ids == []
        assert m.account_id == 0

    @pytest.mark.parametrize("variants", [0, 6, -1])
    def test_variants_out_of_range(self, variants):
        with pytest.raises(ValidationError):
            RewriteIn(variants=variants)

    @pytest.mark.parametrize("days", [0, 91, -5])
    def test_days_out_of_range(self, days):
        with pytest.raises(ValidationError):
            RewriteIn(days=days)

    @pytest.mark.parametrize("limit", [0, 21])
    def test_limit_out_of_range(self, limit):
        with pytest.raises(ValidationError):
            RewriteIn(limit=limit)

    def test_empty_ids_list_is_allowed(self):
        assert RewriteIn(ids=[]).ids == []


class TestPickAndPush:
    def test_pick_requires_variant(self):
        with pytest.raises(ValidationError):
            PickIn()

    @pytest.mark.parametrize("variant", [0, -1])
    def test_pick_variant_must_be_positive(self, variant):
        with pytest.raises(ValidationError):
            PickIn(variant=variant)

    def test_push_allows_null_account(self):
        assert PushIn(variant=1).account_id is None


class TestNurtureIn:
    @pytest.mark.parametrize("variants", [0, 4])
    def test_variants_capped_at_3(self, variants):
        with pytest.raises(ValidationError):
            NurtureIn(variants=variants)

    def test_defaults(self):
        m = NurtureIn()
        assert m.variants == 1
        assert m.force is False


class TestMpLoginMaterial:
    def test_cookie_too_short_rejected(self):
        """短 cookie 一定是粘错了，早点拒掉比跑一趟浏览器强。"""
        with pytest.raises(ValidationError):
            MpImportIn(cookie="abc")

    def test_min_length_boundary(self):
        assert len(MpImportIn(cookie="x" * 10).cookie) == 10
        with pytest.raises(ValidationError):
            MpImportIn(cookie="x" * 9)

    def test_proxy_requires_reasonable_url(self):
        with pytest.raises(ValidationError):
            MpProxyIn(url="short")

    def test_proxy_assign_zero_means_direct(self):
        """proxy_id=0 是「清空，走本机 IP」，是合法入参，不能被 ge=1 拦掉。"""
        assert MpProxyAssignIn(account_id=1, proxy_id=0).proxy_id == 0

    def test_proxy_assign_negative_rejected(self):
        with pytest.raises(ValidationError):
            MpProxyAssignIn(account_id=1, proxy_id=-1)


class TestMpBulkIn:
    def test_ids_cannot_be_empty(self):
        with pytest.raises(ValidationError):
            MpBulkIn(ids=[])

    def test_ids_capped_at_200(self):
        assert len(MpBulkIn(ids=list(range(200))).ids) == 200
        with pytest.raises(ValidationError):
            MpBulkIn(ids=list(range(201)))


class TestTeamSchemas:
    def test_password_min_length_8_on_create(self):
        with pytest.raises(ValidationError):
            TeamUserIn(username="abc", password="short")

    def test_username_bounds(self):
        with pytest.raises(ValidationError):
            TeamUserIn(username="a", password="12345678")
        with pytest.raises(ValidationError):
            TeamUserIn(username="a" * 33, password="12345678")

    def test_bootstrap_token_defaults_empty(self):
        """本机回环创建首个 admin 时不需要 token。"""
        assert TeamBootstrapIn(username="ab", password="12345678").token == ""

    def test_login_password_can_be_short(self):
        """登录不该做强度校验 —— 存量弱密码用户必须还能登进来。"""
        assert TeamLoginIn(username="ab", password="x").password == "x"

    def test_patch_all_optional(self):
        m = TeamUserPatchIn()
        assert m.role is None and m.password is None and m.enabled is None

    def test_patch_password_still_validated_when_given(self):
        with pytest.raises(ValidationError):
            TeamUserPatchIn(password="short")


class TestBackupRestoreIn:
    def test_defaults_false(self):
        """恢复备份必须显式 confirm=true，默认值绝不能是 True。"""
        assert BackupRestoreIn().confirm is False
