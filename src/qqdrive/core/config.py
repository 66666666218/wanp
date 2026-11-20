"""配置。

所有可调项集中在此，禁止在业务代码里散落魔法数字。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

# MCP 网关端点（腾讯频道官方 CLI 底层使用的接口）
DEFAULT_MCP_ENDPOINT = "https://graph.qq.com/mcp_gateway/open_platform_agent_mcp/mcp"

# npm 全局安装后的相对路径（实测结构，npm 前缀之下）
_NPM_CLI_REL = Path(
    "node_modules/tencent-channel-cli/node_modules/"
    "tencent-channel-cli-win32-x64/bin/tencent-channel-cli.exe"
)


def _npm_prefixes() -> tuple[Path, ...]:
    """常见的 npm 全局前缀。

    ⚠️ 换机器时**不要改代码**：优先设环境变量 `CLI_BIN`（见 `ChannelConfig.cli_bin`），
    其次这里自动探测；探测不到再退回 PATH（`shutil.which`）。
    旧实现只写死 `D:/nodejs/node_global` ⇒ 新电脑上必然找不到。
    """
    out: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        out.append(Path(appdata) / "npm")
    node = shutil.which("node")
    if node:
        # <node>/node.exe 的兄弟目录里常见 node_global（nvm/便携版布局）
        base = Path(node).parent
        out.extend((base / "node_global", base / "node_modules"))
    pf = os.environ.get("ProgramFiles", "C:/Program Files")
    out.append(Path(pf) / "nodejs" / "node_global")
    # 开发机遗留布局放最后，只当兜底
    out.append(Path("D:/nodejs/node_global"))
    return tuple(out)


def _win_bin_candidates() -> tuple[Path, ...]:
    """Windows 上 `tencent-channel-cli` 平台二进制的候选路径。"""
    return tuple(p / _NPM_CLI_REL for p in _npm_prefixes())


# 兼容旧引用（值为默认开发机布局；解析请走 `_win_bin_candidates()`）
_WIN_BIN_CANDIDATES = (Path("D:/nodejs/node_global") / _NPM_CLI_REL,)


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


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """逗号分隔的列表。**留空 = 用默认值**（不是"空列表"）——
    配置里写了 `DAILY_KEYWORDS=` 时，想要的是"没改"，不是"什么都不搜"。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return tuple(x.strip() for x in raw.split(",") if x.strip())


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

    #: **多个发帖 QQ 号**（可选）。留空 = 单号模式，行为与以前完全一致。
    #:
    #: 2026-10-14 实测：写限流是**账号维度**（换今天没发过的频道照样被限），
    #: 所以多号能把配额直接叠加。文件不存在时**不启用**轮换逻辑。
    qq_accounts_file: Path = field(
        default_factory=lambda: Path(
            _env_str("QQ_ACCOUNTS_FILE", "config/qq_accounts.json")))
    qq_accounts_state: Path = field(
        default_factory=lambda: Path(
            _env_str("QQ_ACCOUNTS_STATE", "config/qq_accounts.state.json")))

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

        顺序：环境变量 `CLI_BIN` → npm 全局目录探测 → PATH 查找。
        Windows 上优先用平台 `.exe`，避免 `.cmd`/`.ps1` 在无交互环境下卡死。
        """
        if self.cli_bin:
            return self.cli_bin
        for cand in _win_bin_candidates():
            if cand.exists():
                return str(cand)
        # PATH 兜底：Windows 上只认 .exe（.cmd 在 subprocess 里可能等输入）
        for name in ("tencent-channel-cli.exe", "tencent-channel-cli"):
            found = shutil.which(name)
            if found:
                return found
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
    #: **加入即授权**：把我们当前已加入的频道也并入放行集合。
    #:
    #: 语义（需求方口径 2026-10-12）：我们主动加入过（每天限 `DAILY_JOIN_LIMIT` 个）
    #: 的频道，就是打算投放的频道。
    #:
    #: ⚠️ 关掉它的代价很直接：护栏只认 `.env` 白名单 ∪ 台账，于是
    #: **已加入但没发成功过的频道永远发不出去** —— "每天发新的频道"对真正的新频道失效
    #: （实测有 18 个频道 / 130 个版块卡在这个状态）。
    #:
    #: ⚠️ 它**不会**让护栏变成 fail-open：三个来源都空时仍然拒绝一切。
    trust_joined: bool = field(
        default_factory=lambda: _env_bool("PUBLISH_TRUST_JOINED", True))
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
    #: 本轮**连续**撞几次写限流就结束本轮（`PUBLISH_MAX_RATE_HITS`）。
    #:
    #: ⚠️ 这是"撞几次就认输"，不是"撞几次就成功"。实测（2026-10-14 白天三轮：
    #: 12/14/16 点）每一轮都是**从头撞到尾、一次没成**，说明白天这个时段整体
    #: 在风控窗口里 —— 那种情况下把这个数从 5 调到 6 只是**多等一轮退避**
    #: （退避是翻倍的，第 6 次要再等 `RATE_BACKOFF_MAX`=600s，本轮凭空多 10 分钟）
    #: 而成功率不变。它真正有用的场景是**偶发**限流（凌晨/夜间基本不限流，
    #: 偶尔撞一次），那时多给一次机会确实能多发几条。
    #:
    #: ⚠️ 注意与 `PUBLISH_MAX_ATTEMPTS_PER_TARGET` 的区别：那个是"某个目标
    #: 连续失败 3 次就换目标"，这个是"整轮连续撞 N 次就收工"。
    max_rate_hits: int = field(
        default_factory=lambda: _env_int("PUBLISH_MAX_RATE_HITS", 5))
    #: 撞限流后的**首次**退避秒数，之后翻倍，上限 `rate_backoff_max`。
    rate_backoff: float = field(
        default_factory=lambda: _env_float("PUBLISH_RATE_BACKOFF", 60.0))
    rate_backoff_max: float = field(
        default_factory=lambda: _env_float("PUBLISH_RATE_BACKOFF_MAX", 600.0))
    #: 发帖正文末尾追加的「我们的简介」推广块。
    #:
    #: 需求方口径（2026-10-14）：发出去的帖子要**去除别人引流、加上我们的简介**。
    #: 这一字段是 Layer 1（发帖正文层）：每条帖子正文尾部都带上这段，
    #: 与资源链接隔开、独立成段。空 = 不加（保持现状）。
    #:
    #: ⚠️ 这是**正文层**的简介；网盘资源**文件层**的「清别人引流 + 写我们简介」
    #: 由 `services/promo.py` + 各盘 `clean_and_intro` 在建链前处理（见差异分析文档）。
    intro: str = field(default_factory=lambda: _env_str("PUBLISH_INTRO", ""))
    #: 帖子正文里的「加群」引流行，**原样输出**（空 = 不加）。
    #:
    #: 需求（2026-10-17）：把频道流量导进 QQ 群，群公告/群文件里再放网盘链接。
    #: 值就直接写成给人看的那句话，例如：
    #:     PUBLISH_GROUP_INVITE=更多资源 + 失效补链，加群：123456789
    #:     PUBLISH_GROUP_INVITE=加群领全套 → https://qm.qq.com/q/xxxxxxxx
    #: 生成时会自动在前面加一个 👥 并**独立成段**，与分享链、简介都不会挤在一行。
    #:
    #: ⚠️ 口径提醒：**网盘链仍留在帖子里**（直接可转存转化最好，也避免"只给群
    #: 不给链"被当成纯广告）。想做成"必须先加群才给链"，得把帖子的分享链换成
    #: 群邀请链 —— 那是另一套玩法，见 `docs/` 说明，别只改这一项。
    group_invite: str = field(
        default_factory=lambda: _env_str("PUBLISH_GROUP_INVITE", ""))
    #: 「加群」的**群链接**（`https://qun.qq.com/...`）。
    #:
    #: 与 `group_invite` 分开：那个是**文案**（"想第一时间拿到新资源？"），
    #: 这个是**链接**。运营台里粘一条链接就自动拼成
    #: `文案 + 空格 + 链接`，不用自己去数空格和标点。
    #: 两者都空 = 帖子里不加引流行（与加这个功能之前逐字一致）。
    group_url: str = field(
        default_factory=lambda: _env_str("PUBLISH_GROUP_URL", ""))
    #: **群二维码图片**路径。给了它、且 `group_url` 为空时，发帖前会**当场解码**
    #: 出链接再用（见 `services/group_invite.py`）。
    #:
    #: ⚠️ 二维码不直接贴进帖子，是**解成链接**再发 —— 帖子里的码得让读者先存图
    #: 再去扫一扫里选相册，中间掉一半人；而且贴图要走 CLI 的分片上传协议，
    #: MCP 直连通道没有那个能力（多号轮换全建立在这条通道上）。
    group_qr: str = field(
        default_factory=lambda: _env_str("PUBLISH_GROUP_QR", ""))
    #: **推广尾巴**（简介 + 群引流行）每隔几条帖子带一次（1 = 每条都带，默认）。
    #:
    #: 为什么需要：我们每条帖子的可变部分只有资源名和链接，其余（开场句、简介、
    #: 群号）原本**逐字相同**。《QQ频道服务协议》8.2 里「导流到其他平台的联系
    #: 方式，如网址链接、二维码」「频繁发布相同、相似形式、内容的广告信息，推广
    #: 骚扰特征明显」两条同时命中 —— 机器不用读懂内容，数重复度就能判。
    #:
    #: 设成 3 ⇒ 三条里带一条尾巴、两条只有 `[资源名] + 链接`（这正是平台上最
    #: 主流的正常分享形态，118 个作者在用），违规密度直接降到 1/3。
    #: 代价：**引流转化同比例下降** —— 这是产品与风控之间的取舍，不是纯技术问题。
    promo_every: int = field(
        default_factory=lambda: _env_int("PUBLISH_PROMO_EVERY", 1))

    #: Layer 2（网盘文件层）清理守卫：True（默认）= **只记录、不执行**任何删除/复制。
    #:
    #: 需求方口径（2026-10-14）：发出去的资源要**清掉别人留在里面的引流文件**、
    #: **写进我们的简介**。这一步会动盘上文件，所以默认 dry-run：
    #: 先出清单、人工核对无误，再把 `PUBLISH_CLEAN_DRYRUN=false` 真正执行。
    clean_dry_run: bool = field(
        default_factory=lambda: _env_bool("PUBLISH_CLEAN_DRYRUN", True))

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


#: 默认搜索关键词 —— 找"像我们一样在发网盘资源"的频道。
#:
#: 实测口径：关键词要**贴着频道简介的写法**。搜索走的是 `search-guild-content`
#: 的 channel scope，命中靠名字/简介匹配，写"网盘资源分享"比写"资源"精准得多。
DEFAULT_DAILY_KEYWORDS = (
    "网盘资源分享",
    "夸克网盘",
    "资源分享",
    "影视资源",
    "短剧资源",
    "动漫资源",
    # 2026-10-18 加的：同一个关键词搜出来的**永远是同一批**（实测连着几天
    # 「9 个命中，其中 0 个是新的」），纳新等于停摆。换品牌词能翻出另一批人。
    "阿里云盘",
    "百度网盘",
    "迅雷网盘",
    # 2026-10-18 晚再探的四个（实测新增频道数：4K影视 7 / 资源群 3 /
    # 动漫资源分享 2 / 影视分享 1；而"网盘资源""网盘分享""夸克资源"
    # "云盘资源" 四个都是 0 新的 —— 就没往里加，别白花搜索调用）。
    "4K影视",
    "动漫资源分享",
    "资源群",
    "影视分享",
)


@dataclass(frozen=True, slots=True)
class LicenseConfig:
    """卡密授权（2026-11-02，复用 wanp.tian1she.xyz 的卡密服务）。

    ⚠️ `LICENSE_ENFORCE=0` 会**整体放行**（开发/自测用）；
    打包发布版务必保持默认的 1。
    """

    enabled: bool = field(default_factory=lambda: _env_bool("LICENSE_ENFORCE", True))
    server: str = field(default_factory=lambda: _env_str(
        "LICENSE_SERVER_URL", "https://wanp.tian1she.xyz"))
    product: str = field(default_factory=lambda: _env_str("LICENSE_PRODUCT", "wanp"))
    state_path: str = field(default_factory=lambda: _env_str(
        "LICENSE_STATE_PATH", "data/license.json"))
    grace_days: int = field(default_factory=lambda: _env_int("LICENSE_GRACE_DAYS", 7))
    timeout_s: float = field(default_factory=lambda: _env_float("LICENSE_TIMEOUT_S", 10.0))


@dataclass(frozen=True, slots=True)
class DailyConfig:
    """每日运营编排的配置。

    ⚠️ **每个阶段都有上限**，没有"跑完为止"的开关。理由是这些阶段大半是
    **写操作**（join / 发布）：一天涌进几十个频道、发几百条帖，
    比慢一点更容易被平台和频道主注意到。
    """

    keywords: tuple[str, ...] = field(
        default_factory=lambda: _env_list("DAILY_KEYWORDS", DEFAULT_DAILY_KEYWORDS))
    #: 一天最多加入几个新频道（写操作，必须有上限）
    join_limit: int = field(default_factory=lambda: _env_int("DAILY_JOIN_LIMIT", 10))
    #: 一天最多采集几个新频道
    collect_limit: int = field(default_factory=lambda: _env_int("DAILY_COLLECT_LIMIT", 8))
    collect_pages: int = field(default_factory=lambda: _env_int("DAILY_COLLECT_PAGES", 2))
    #: 一轮最多解析多少条口令（签名服务是本地进程，配额另算）
    resolve_limit: int = field(default_factory=lambda: _env_int("DAILY_RESOLVE_LIMIT", 300))
    #: 一轮最多投几个目标
    rollout_targets: int = field(default_factory=lambda: _env_int("DAILY_ROLLOUT_TARGETS", 15))
    #: 每个目标发几条
    rollout_per: int = field(default_factory=lambda: _env_int("DAILY_ROLLOUT_PER", 2))
    #: **足迹预算**：每个发帖号每天最多发几条，0 = 不限制（默认，行为与以前一致）。
    #:
    #: 为什么要它：我们自己的三个号是按"条数"废掉的，不是按天数 ——
    #:
    #:     主号 10-17/18/19 发 9/20/25 条（约 18 条/天）⇒ 10-20 起冻结
    #:     二号 10-17→10-20 发 18/21/39/27 条（约 26 条/天）⇒ 10-21 起冻结
    #:
    #: 而《QQ频道服务协议》8.2 把"**频繁发布相同、相似形式、内容的广告信息**"
    #: 和"操控多个账号批量发布内容"都写成明文禁止项，《腾讯频道创建规则》6.4 更
    #: 直接：「腾讯有权根据用户行为（如**高频异常发帖**等）调整账号使用权限」。
    #: 所以"每号每天发多少条"是这套系统唯一能自己控制的硬指标。
    #: 设成 10 且号池 3 个号 ⇒ 一天最多 30 条，发满就停（不会硬冲到 80 条）。
    footprint_per_account: int = field(
        default_factory=lambda: _env_int("DAILY_FOOTPRINT_PER_ACCOUNT", 0))
    #: 存活率归零但**样本不足**时不退役（防过拟合）
    retire_min_posts: int = field(default_factory=lambda: _env_int("DAILY_RETIRE_MIN_POSTS", 3))
    #: 存活率低于这个数就退役（**比率**，不是"存活数=0"）。
    #: 实测有目标从 2/2 掉到 1/6（17%）—— "存活数=0"抓不到它，它会一直被投。
    retire_max_rate: float = field(
        default_factory=lambda: _env_float("DAILY_RETIRE_MAX_RATE", 0.3))
    #: 巡检最多查多少条已发帖
    alive_limit: int = field(default_factory=lambda: _env_int("DAILY_ALIVE_LIMIT", 200))
    #: 素材源（quark-own / quark / xunlei）。
    #:
    #: ⚠️ 默认 `quark-own` = **从我方夸克盘里已有的资源直接开链**，不转存。
    #: 为什么默认它：转存要空间，而我们的夸克盘 86 TB 已满（2026-10-13 实测只剩 29 MB），
    #: `quark` 那条路每次都报 `32003 capacity limit`。
    #: 建分享链**不占空间** —— 盘里已有的东西开个链就能发。
    #: 素材源，**可以写多个**（逗号分隔）走多账号循环：
    #: `DAILY_PAN=quark-own,baidu-own,xunlei` —— 每个源再按 `config/accounts.json`
    #: 里该网盘的账号逐个轮转（网盘间轮转 × 网盘内账号轮转，两层都是轮转）。
    #: ⚠️ 单个值时行为与以前完全一致（不会突然变成多源）。
    pan: str = field(default_factory=lambda: _env_str("DAILY_PAN", "quark-own"))

    @property
    def pans(self) -> tuple[str, ...]:
        return tuple(p.strip() for p in (self.pan or "").split(",") if p.strip())
    #: `quark-own` 的取材目录。**留空 = 整个盘**（根目录非容器项 + 各容器下一层）。
    #: 指定目录名则只看那一个目录。
    own_dir: str = field(default_factory=lambda: _env_str("DAILY_OWN_DIR", ""))
    #: **追加**到默认保守名单上的排除项（逗号分隔的子串）。
    #: 默认名单见 `services/source.DEFAULT_OWN_EXCLUDE`，不会被替换掉。
    own_exclude: tuple[str, ...] = field(
        default_factory=lambda: _env_list("DAILY_OWN_EXCLUDE", ()))
    #: 拟稿形式
    style: str = field(default_factory=lambda: _env_str("DAILY_STYLE", "minimal"))
    #: 日报落盘目录
    report_dir: str = field(default_factory=lambda: _env_str("DAILY_REPORT_DIR", "data/daily"))


@dataclass(frozen=True, slots=True)
class AppConfig:
    channel: ChannelConfig = field(default_factory=ChannelConfig)
    collect: CollectConfig = field(default_factory=CollectConfig)
    store: StoreConfig = field(default_factory=StoreConfig)
    sign: SignConfig = field(default_factory=SignConfig)
    quark: QuarkConfig = field(default_factory=QuarkConfig)
    publish: PublishConfig = field(default_factory=PublishConfig)
    daily: DailyConfig = field(default_factory=DailyConfig)
    license: LicenseConfig = field(default_factory=LicenseConfig)


def load_config(*, dotenv_path: str | Path = ".env") -> AppConfig:
    """装载配置。

    先读 `.env`（已存在的环境变量优先），再从环境变量构造 ——
    这样 CLI 开箱即用，不需要手动 export。
    """
    load_dotenv(dotenv_path)
    return AppConfig()
