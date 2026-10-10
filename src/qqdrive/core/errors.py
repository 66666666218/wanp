"""领域异常。

所有通道层错误都归一化到这里，上层业务无需感知底层是 MCP 还是 CLI 子进程。
"""

from __future__ import annotations


class QQDriveError(Exception):
    """本项目所有异常的基类。"""


class AuthError(QQDriveError):
    """鉴权失败（retCode 8011 / 未登录）。

    处置：引导用户重新执行 `tencent-channel-cli login`。
    """


class RateLimitError(QQDriveError):
    """触发平台频率限制（retCode 153）。

    处置：sleep 建议时长后重试一次；仍失败则退避。
    """

    def __init__(self, message: str, *, retry_after_s: int = 70) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ChannelError(QQDriveError):
    """其他业务错误。"""

    def __init__(self, message: str, *, ret_code: str | int | None = None) -> None:
        super().__init__(message)
        self.ret_code = ret_code


class TransportError(QQDriveError):
    """传输层错误（网络、超时、JSON 解析失败等）。"""


# --- 腾讯频道 retCode 常量 ---
RET_AUTH_FAILED = "8011"          # 鉴权失败 / 未登录
RET_RATE_LIMITED = "153"          # 接口调用超过频率上限
RET_NEED_JOIN_TO_VIEW = "20047"   # 需先加入才能浏览
RET_NEED_JOIN_TO_INTERACT = "20006"  # 需先加入才能互动
RET_SEARCH_FAILED = "130000"      # 搜索失败（未加入该频道）


def classify_ret_code(ret_code: object, message: str = "") -> QQDriveError:
    """把 retCode 映射成领域异常。"""
    code = str(ret_code or "0")
    if code == RET_AUTH_FAILED:
        return AuthError(message or "鉴权失败，请重新登录（tencent-channel-cli login）")
    if code == RET_RATE_LIMITED:
        return RateLimitError(message or "触发平台频率限制（retCode 153）")
    return ChannelError(message or f"接口返回错误 retCode={code}", ret_code=code)
