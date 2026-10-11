"""配置。

所有可调项集中在此，禁止在业务代码里散落魔法数字。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# MCP 网关端点（腾讯频道官方 CLI 底层使用的接口）
DEFAULT_MCP_ENDPOINT = "https://graph.qq.com/mcp_gateway/open_platform_agent_mcp/mcp"

# Windows 上 npm 全局安装的 CLI 二进制（实测路径结构）
_WIN_BIN_CANDIDATES = (
    Path("D:/nodejs/node_global/node_modules/tencent-channel-cli/node_modules/")
    / "tencent-channel-cli-win32-x64/bin/tencent-channel-cli.exe",
)


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def load_dotenv(path: str | Path = ".env") -> int:
    """把 `.env` 读进 `os.environ`（**已存在的环境变量不覆盖**）。

    自己实现而不引依赖：只需要支持 `KEY=VALUE` 与 `#` 注释这几条规则。
    返回载入的键数。
    """
    p = Path(path)
    if not p.exists():
        return 0
    loaded = 0
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or key in os.environ:      # 显式环境变量优先
            continue
        os.environ[key] = value.strip().strip('"').strip("'")
        loaded += 1
    return loaded


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class ChannelConfig:
    """通道层配置。"""

    #: 传输方式：mcp（纯协议，主）/ cli（子进程，降级）
    transport: str = field(default_factory=lambda: _env_str("CHANNEL_TRANSPORT", "mcp"))

    mcp_endpoint: str = field(
        default_factory=lambda: _env_str("MCP_ENDPOINT", DEFAULT_MCP_ENDPOINT)
    )

    #: CLI 可执行文件路径；为空时按平台自动探测
    cli_bin: str = field(default_factory=lambda: _env_str("CLI_BIN", ""))

    #: 全局 QPS 上限（令牌桶）。
    #: ⚠️ **实测校准值（2026-10-11）**：平台限的是**滚动窗口配额**（约 25-30 次/分钟），
    #: 不是纯 QPS。持续 2.0 QPS 在第 13 次即触发 `153`；0.5 QPS 在第 17 次触发；
    #: 而 ≈0.29 QPS（139 次批量采集）零限流。故可持续速率约 **0.4 QPS**。
    qps: float = field(default_factory=lambda: _env_float("RATE_LIMIT_QPS", 0.4))

    #: 命中 153 后是否退避重试
    retry_on_153: bool = field(
        default_factory=lambda: _env_str("RETRY_ON_153", "true").lower() == "true"
    )
    retry_153_sleep_s: int = field(
        default_factory=lambda: _env_int("RETRY_153_SLEEP_S", 70)
    )

    http_timeout_s: float = field(default_factory=lambda: _env_float("HTTP_TIMEOUT_S", 30.0))

    #: Token 来源：env | file | none（none 表示交给 CLI 自己管理鉴权）
    token_source: str = field(default_factory=lambda: _env_str("TOKEN_SOURCE", "file"))
    token_env_var: str = field(default_factory=lambda: _env_str("TOKEN_ENV_VAR", "QQDRIVE_TOKEN"))
    token_file: Path = field(
        default_factory=lambda: Path(
            os.path.expanduser(_env_str("TOKEN_FILE", "~/.qqcli/.env"))
        )
    )

    def resolve_cli_bin(self) -> str:
        """解析 CLI 可执行文件路径。

        Windows 上直接指向平台二进制，避免 .cmd/.ps1 在无交互环境下卡死。
        """
        if self.cli_bin:
            return self.cli_bin
        for cand in _WIN_BIN_CANDIDATES:
            if cand.exists():
                return str(cand)
        return "tencent-channel-cli"


@dataclass(frozen=True, slots=True)
class CollectConfig:
    """采集配置。"""

    page_size: int = field(default_factory=lambda: _env_int("COLLECT_PAGE_SIZE", 20))
    max_pages: int = field(default_factory=lambda: _env_int("COLLECT_MAX_PAGES", 50))
    #: 详情补全比例（0~1），控制配额消耗
    detail_sample_ratio: float = field(
        default_factory=lambda: _env_float("DETAIL_SAMPLE_RATIO", 0.3)
    )


@dataclass(frozen=True, slots=True)
class PublishConfig:
    """发布配置。

    ⚠️ `allowed_guilds` 是**防手滑**的硬护栏：白名单为空时拒绝一切发布。
    目的很直接 —— 别让"配置忘了改"变成"发到别人频道里去了"。
    """

    #: 允许发布的频道白名单（逗号分隔）。**空 = 拒绝一切发布**
    allowed_guilds: str = field(
        default_factory=lambda: _env_str("PUBLISH_ALLOWED_GUILDS", ""))
    #: 每个目标每日上限
    daily_limit: int = field(default_factory=lambda: _env_int("PUBLISH_DAILY_LIMIT", 5))
    #: 同一批发布之间的间隔（秒）。
    #:
    #: **实测校准（2026-10-11）**：
    #:   · 发到**自己的频道**（频道主身份）：10/30/60 秒间隔均未触发限流
    #:   · 发到**别人的频道**（普通成员身份）：3 秒间隔连发 2 条即「操作过于频繁」
    #: ⇒ 权限不同，频控可能不同。取 30 秒作为两种场景都安全的默认值。
    #: 注意这与**读接口**完全不同（读可持续 0.4 QPS / 139 次）。
    gap_seconds: float = field(
        default_factory=lambda: _env_float("PUBLISH_GAP_SECONDS", 30.0))
    #: 同一目标连续失败多少次就熔断（本轮不再试）。
    #: 修的是实测暴露的 bug：一次限流会把备选池全部耗尽。
    max_attempts_per_target: int = field(
        default_factory=lambda: _env_int("PUBLISH_MAX_ATTEMPTS_PER_TARGET", 3))

    @property
    def allowed_set(self) -> set[str]:
        return {g.strip() for g in self.allowed_guilds.split(",") if g.strip()}


@dataclass(frozen=True, slots=True)
class StoreConfig:
    """存储配置。"""

    db_path: str = field(
        default_factory=lambda: _env_str("DB_PATH", "data/qqdrive.db")
    )


@dataclass(frozen=True, slots=True)
class SignConfig:
    """本机夸克签名服务配置（用于口令解析）。

    服务实现不在本仓库（见 redian 的 unidbg 签名机）。
    未配置时口令解析会返回**环境故障**而不是"没有口令"。
    """

    host: str = field(default_factory=lambda: _env_str("QUARK_SIGN_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("QUARK_SIGN_PORT", 29341))
    token: str = field(default_factory=lambda: _env_str("QUARK_SIGN_TOKEN", ""))
    timeout_s: float = field(default_factory=lambda: _env_float("QUARK_SIGN_TIMEOUT", 30.0))

    @property
    def enabled(self) -> bool:
        return bool(self.token)


@dataclass(frozen=True, slots=True)
class QuarkConfig:
    """夸克网盘配置（Phase 2 转存用）。

    ⚠️ Cookie 等同账号权限：**绝不写进仓库、日志或前端**。
    """

    cookie: str = field(default_factory=lambda: _env_str("QUARK_COOKIE", ""))
    #: 转存落到我们盘的哪个目录（会自动创建）
    save_dir: str = field(default_factory=lambda: _env_str("QUARK_SAVE_DIR", "qqdrive"))
    #: 我方分享链有效期（天）
    share_expire_days: int = field(default_factory=lambda: _env_int("QUARK_SHARE_EXPIRE_DAYS", 7))
    timeout_s: float = field(default_factory=lambda: _env_float("QUARK_TIMEOUT_S", 30.0))
    #: 转存任务轮询：最多几次、每次间隔
    task_max_polls: int = field(default_factory=lambda: _env_int("QUARK_TASK_MAX_POLLS", 30))
    task_poll_interval_s: float = field(
        default_factory=lambda: _env_float("QUARK_TASK_POLL_INTERVAL_S", 1.5))

    @property
    def enabled(self) -> bool:
        return bool(self.cookie)


@dataclass(frozen=True, slots=True)
class AppConfig:
    channel: ChannelConfig = field(default_factory=ChannelConfig)
    collect: CollectConfig = field(default_factory=CollectConfig)
    store: StoreConfig = field(default_factory=StoreConfig)
    sign: SignConfig = field(default_factory=SignConfig)
    quark: QuarkConfig = field(default_factory=QuarkConfig)
    publish: PublishConfig = field(default_factory=PublishConfig)


def load_config(*, dotenv_path: str | Path = ".env") -> AppConfig:
    """装载配置。

    先读 `.env`（已存在的环境变量优先），再从环境变量构造 ——
    这样 CLI 开箱即用，不需要手动 export。
    """
    load_dotenv(dotenv_path)
    return AppConfig()
