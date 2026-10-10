"""通道层单元测试。"""

from __future__ import annotations

import json

import pytest

from qqdrive.channels.cli_client import _unwrap_envelope
from qqdrive.channels.mcp_client import MCPClient, to_camel_keys
from qqdrive.channels.token import EnvTokenProvider, FileTokenProvider, NullTokenProvider
from qqdrive.core.errors import AuthError, ChannelError, RateLimitError, TransportError


# --- camelCase 转换（实测协议要求） ---

def test_to_camel_keys_flat():
    assert to_camel_keys({"guild_id": "1", "get_type": 2}) == {"guildId": "1", "getType": 2}


def test_to_camel_keys_nested_and_list():
    src = {"guild_ids": ["a"], "filter": {"user_filter": {"uint32_role": 1}}}
    assert to_camel_keys(src) == {
        "guildIds": ["a"],
        "filter": {"userFilter": {"uint32Role": 1}},
    }


def test_to_camel_keys_keeps_scalar_and_no_underscore():
    assert to_camel_keys("x") == "x"
    assert to_camel_keys({"count": 5}) == {"count": 5}


# --- MCP 响应解包与错误分类 ---

def _envelope(ret_code=0, err_msg="", structured=None):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "_meta": {"AdditionalFields": {"retCode": ret_code, "errMsg": err_msg}},
            "content": [{"type": "text", "text": "ok"}],
            "structuredContent": structured if structured is not None else {"url": "https://x"},
        },
    }


def test_unwrap_success():
    assert MCPClient._unwrap(_envelope()) == {"url": "https://x"}


def test_unwrap_rate_limited():
    with pytest.raises(RateLimitError) as ei:
        MCPClient._unwrap(_envelope(ret_code=153, err_msg="超过频率上限"))
    assert ei.value.retry_after_s == 70


def test_unwrap_auth_failed():
    with pytest.raises(AuthError):
        MCPClient._unwrap(_envelope(ret_code=8011))


def test_unwrap_other_business_error():
    with pytest.raises(ChannelError) as ei:
        MCPClient._unwrap(_envelope(ret_code=20047, err_msg="需先加入频道"))
    assert ei.value.ret_code == "20047"


def test_unwrap_jsonrpc_error():
    with pytest.raises(TransportError):
        MCPClient._unwrap({"jsonrpc": "2.0", "id": 1, "error": {"message": "boom"}})


def test_unwrap_falls_back_to_text():
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"_meta": {"AdditionalFields": {"retCode": 0}}, "content": [{"type": "text", "text": "hi"}]},
    }
    assert MCPClient._unwrap(body) == {"_text": "hi"}


# --- CLI 信封解包 ---

def test_cli_envelope_success():
    assert _unwrap_envelope({"success": True, "data": {"feeds": []}}, "get-guild-feeds") == {"feeds": []}


def test_cli_envelope_auth():
    with pytest.raises(AuthError):
        _unwrap_envelope({"success": False, "error": {"type": "auth", "message": "未登录"}}, "x")


def test_cli_envelope_rate_limit_in_message():
    with pytest.raises(RateLimitError):
        _unwrap_envelope(
            {"success": False, "error": {"type": "internal", "message": "接口调用超过上限 retCode=153"}},
            "x",
        )


# --- Token 提供者 ---

async def test_env_token_provider_missing(monkeypatch):
    monkeypatch.delenv("QQDRIVE_TOKEN", raising=False)
    with pytest.raises(AuthError):
        await EnvTokenProvider("QQDRIVE_TOKEN").get()


async def test_env_token_provider_ok(monkeypatch):
    monkeypatch.setenv("QQDRIVE_TOKEN", " abc ")
    assert await EnvTokenProvider("QQDRIVE_TOKEN").get() == "abc"


async def test_file_token_provider(tmp_path):
    f = tmp_path / ".env"
    f.write_text('# comment\nTOKEN="secret-value"\nOTHER=1\n', encoding="utf-8")
    assert await FileTokenProvider(str(f)).get() == "secret-value"


async def test_file_token_provider_missing_file():
    with pytest.raises(AuthError):
        await FileTokenProvider("C:/definitely/not/here.env").get()


async def test_null_token_provider():
    with pytest.raises(AuthError):
        await NullTokenProvider().get()


# --- 命令注册表 ---

def test_read_actions_are_read_only():
    from qqdrive.channels.actions import READ, read_actions

    assert all(a.risk == READ for a in read_actions().values())
    assert "get-guild-feeds" in read_actions()
    assert "publish-feed" not in read_actions()


def test_action_mcp_tool_naming():
    from qqdrive.channels.actions import get_action

    assert get_action("get-guild-feeds").mcp_tool == "get_guild_feeds"
    assert get_action("get-feed-detail").domain == "feed"
