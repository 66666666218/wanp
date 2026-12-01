"""全局配置

优先级: 环境变量 > .env > 代码默认值。
红点(redian)项目的 .env 会被自动探测, 用于复用其 DEEPSEEK_API_KEY / 网盘凭证。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> dict[str, str]:
    """极简 .env 解析(不依赖第三方解析器的转义差异)。"""
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


ROOT = Path(__file__).resolve().parent.parent
#: 数据/配置根目录。桌面版由 Electron 设为用户目录；CLI 默认就是项目根。
HOME = Path(os.getenv("GZH_HOME", str(ROOT)))


def is_installed_home(home: Path) -> bool:
    """当前是否跑在桌面安装版的数据目录上。

    安装版把 HOME 设成 `%APPDATA%/gzhzdfw-desktop`，仓库开发目录则等于 ROOT。
    """
    try:
        return Path(home).resolve() != ROOT.resolve()
    except OSError:
        return True

# redian 项目(数据源, 只读)
REDIAN_ROOT = Path(os.getenv("REDIAN_ROOT", r"D:\code\redian"))
REDIAN_DB = Path(os.getenv("REDIAN_DB", str(REDIAN_ROOT / "data" / "platform.db")))

_local_env = _load_dotenv(HOME / ".env")
_redian_env = _load_dotenv(REDIAN_ROOT / ".env")


def _get(key: str, default: str = "") -> str:
    """环境变量 > 本项目 .env > redian .env > 默认值"""
    return os.getenv(key) or _local_env.get(key) or _redian_env.get(key) or default


def _parse_quota_overrides(raw: str) -> dict[int, int]:
    """解析按号配额: `5:3,6:3`(也接受 `5=3` / 中文逗号)。

    为什么需要: 全局 DAILY_QUOTA 只能定一个值, 但实测强号(号5/6)篇均阅读
    128/156, 弱号(号1/2/4)只有 29-44。给弱号降量、强号保量, 才能在不增加
    总量的前提下把配额放到有效账号上。
    """
    out: dict[int, int] = {}
    for part in (raw or "").replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        sep = ":" if ":" in part else ("=" if "=" in part else "")
        if not sep:
            continue
        key, val = part.split(sep, 1)
        try:
            account_id, quota = int(key.strip()), int(val.strip())
        except ValueError:
            continue
        if account_id > 0 and quota >= 0:
            out[account_id] = quota
    return out


def _parse_int_list(raw: str) -> list[int]:
    """解析 `6,5,1` 这类 id 列表（也接受中文逗号/空格分隔）。"""
    out: list[int] = []
    for part in (raw or "").replace("，", ",").replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            n = int(part)
        except ValueError:
            continue
        if n > 0 and n not in out:
            out.append(n)
    return out


@dataclass
class Settings:
    # ---- 数据源 ----
    redian_db: str = field(default_factory=lambda: str(REDIAN_DB))
    redian_user_id: int = field(default_factory=lambda: int(_get("REDIAN_USER_ID", "1")))

    # ---- 云端卡密（复用已部署的 license_server） ----
    license_server_url: str = field(
        default_factory=lambda: _get("LICENSE_SERVER_URL", "https://wanp.tian1she.xyz"))
    license_product: str = field(
        default_factory=lambda: _get("LICENSE_PRODUCT", "gzhzdfw"))
    #: 心跳间隔（分钟）；必须联网模式下失联超过宽限就锁
    license_heartbeat_min: int = field(
        default_factory=lambda: max(1, int(_get("LICENSE_HEARTBEAT_MIN", "10"))))
    license_offline_grace_hours: float = field(
        default_factory=lambda: max(0.0, float(_get("LICENSE_OFFLINE_GRACE_HOURS", "0"))))
    #: 是否强制卡密（发行版开 1；开发默认 0，避免本机自用被卡）
    license_enforce: bool = field(
        default_factory=lambda: _get("LICENSE_ENFORCE", "0") == "1")
    #: 洗稿是否走 license_server 的 LLM 代理（发行版开 1，客户端不落上游 Key）
    llm_via_license_server: bool = field(
        default_factory=lambda: _get("LLM_VIA_LICENSE_SERVER", "0") == "1")
    #: 选题打分是否走 license_server（客户端只发因子分数，服务端定权重/阈值）
    decide_via_license_server: bool = field(
        default_factory=lambda: _get("DECIDE_VIA_LICENSE_SERVER", "0") == "1")
    #: 候选池是否走云端（发行版开 1，客户端不再需要本地 redian 库）
    cloud_candidates: bool = field(
        default_factory=lambda: _get("CLOUD_CANDIDATES", "0") == "1")

    # ---- LLM(洗稿) ----
    llm_provider: str = field(default_factory=lambda: _get("LLM_PROVIDER", "deepseek"))
    llm_api_key: str = field(default_factory=lambda: _get("DEEPSEEK_API_KEY", ""))
    llm_base_url: str = field(default_factory=lambda: _get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"))
    llm_model: str = field(default_factory=lambda: _get("DEEPSEEK_MODEL", "deepseek-chat"))
    llm_temperature: float = field(default_factory=lambda: float(_get("LLM_TEMPERATURE", "0.8")))
    llm_timeout: int = field(default_factory=lambda: int(_get("LLM_TIMEOUT", "180")))

    # ---- 抓取 ----
    fetch_timeout: int = field(default_factory=lambda: int(_get("FETCH_TIMEOUT", "20")))
    fetch_proxy: str = field(default_factory=lambda: _get("FETCH_PROXY", ""))
    # 注: 早期规划过"微信读书兜底抓全文", 也留过一个 WEREAD_ENABLED 开关,
    #     但**从未实现** —— 项目里没有任何一处调用微信读书接口。
    #     为了避免 .env 里写着 WEREAD_ENABLED=1 让人误以为在消耗读书额度, 该开关已删除。
    #     当前真实降级路径: 直连失败 → 用 redian 已存的摘要(见 mp_fetcher / runner)。

    # ---- 网盘换链 ----
    # 已转存链接来源: redian 的 wechat_articles.my_pan_urls
    # 若为空且开启自动转存, 则调用对应网盘 provider 转存
    auto_transfer: bool = field(default_factory=lambda: _get("AUTO_TRANSFER", "0") == "1")
    quark_cookie: str = field(default_factory=lambda: _get("QUARK_COOKIE", ""))
    baidu_cookie: str = field(default_factory=lambda: _get("BAIDU_COOKIE", ""))
    xunlei_cookie: str = field(default_factory=lambda: _get("XUNLEI_COOKIE", ""))

    # ---- 公众号草稿箱(只投草稿, 绝不群发) ----
    wx_appid: str = field(default_factory=lambda: _get("WX_APPID", ""))
    wx_appsecret: str = field(default_factory=lambda: _get("WX_APPSECRET", ""))
    wx_author: str = field(default_factory=lambda: _get("WX_AUTHOR", ""))
    # 安全阀: 只有显式置 1 才允许自动发表(见 publishers/mp_publish.py), 默认永远为 0
    wx_allow_freepublish: bool = field(default_factory=lambda: _get("WX_ALLOW_FREEPUBLISH", "0") == "1")
    # 群发的第二把钥匙: 只有 wx_allow_freepublish 且本项都为 1, 群发才可能执行,
    # 且每条定时还要 confirm_mass=1(逐条显式确认)。默认 0。
    publish_allow_mass: bool = field(
        default_factory=lambda: _get("PUBLISH_ALLOW_MASS", "0") == "1")
    # 发表调度器扫描间隔(秒)与"未点击失败"的最大自动重试次数。
    publish_scan_sec: int = field(
        default_factory=lambda: int(_get("PUBLISH_SCAN_SEC", "60") or 60))
    publish_max_attempts: int = field(
        default_factory=lambda: int(_get("PUBLISH_MAX_ATTEMPTS", "3") or 3))
    # ---- 每日多图文合并（默认关）----
    # 每号每天把未合并的成稿合成一条多图文再发表。默认 0：升级后不会静默开始
    # 建草稿和删原稿 —— 删原稿不可逆，必须人工显式开启。
    publish_auto_merge: bool = field(
        default_factory=lambda: _get("PUBLISH_AUTO_MERGE", "0") == "1")
    # 自动合并出来的多图文怎么发：publish=发表（默认，不推粉丝），
    # mass=群发（推全部粉丝，每号每天一次；以账号实际权限为准）。
    publish_merge_mode: str = field(
        default_factory=lambda: (_get("PUBLISH_MERGE_MODE", "publish") or "publish").strip().lower())
    # 每天几点开始合并（本地时间 HH:MM）。到点后调度器扫一轮，每号各合一条。
    publish_merge_at: str = field(
        default_factory=lambda: _get("PUBLISH_MERGE_AT", "07:30") or "07:30")
    # 合并出来的多图文排在几点发表（HH:MM）。已过点则顺延 5 分钟。
    publish_send_at: str = field(
        default_factory=lambda: _get("PUBLISH_SEND_AT", "08:00") or "08:00")
    # 每号每天最多合几篇，多出的留到次日（不做丢弃、不改动原稿）。
    publish_merge_max: int = field(
        default_factory=lambda: int(_get("PUBLISH_MERGE_MAX", "8") or 8))
    # 只捞最近几天的稿件，更老的陈稿不再自动发（可在页面上手工补）。
    # ★ 2026-11-30 用户口径 3 → 14 天：出稿量长期大于每日合并上限，
    #   3 天窗口下大批已投草稿没轮到合并就成了僵尸草稿（11-23 一天 198 篇）。
    #   14 天把积压拉回窗口，逐篇快照校验仍会拦下失效/来源不符的旧稿。
    publish_merge_window_days: int = field(
        default_factory=lambda: max(1, int(_get("PUBLISH_MERGE_WINDOW_DAYS", "14") or 14)))
    # 合并出的那条发表时是否勾「群发通知」（仅每号当天这一条）。
    publish_notify_first: bool = field(
        default_factory=lambda: _get("PUBLISH_NOTIFY_FIRST", "1") == "1")
    # 合并调度器扫描间隔（秒）。只需每天命中一次，不必太密。
    publish_merge_scan_sec: int = field(
        default_factory=lambda: int(_get("PUBLISH_MERGE_SCAN_SEC", "300") or 300))
    # 每号每周有几天给合并稿声明原创（用户指令 2026-11-27：每周随机两天发原创）。
    # 哪两天用「号+年+周」做种子随机 —— 同一周内稳定，不同号/周互不相同。
    publish_ori_per_week: int = field(
        default_factory=lambda: int(_get("PUBLISH_ORI_PER_WEEK", "2") or 2))
    # 自动合并只碰带这个标签的号（2026-11-27 逐号真发表实测圈出的「全自动组」，
    # 现为 6/7/9/10/11/12/13/15/16）。置空 = 不过滤（全部启用号都自动合并）。
    publish_auto_tag: str = field(
        default_factory=lambda: _get("PUBLISH_AUTO_TAG", "全自动发表"))
    wx_source_url: str = field(default_factory=lambda: _get("WX_SOURCE_URL", ""))
    # 微信 API 的出口方式 —— 用来根治家宽动态 IP 导致的 40164。
    # ★ 首选 WX_PROXY(正向代理): HTTPS 走 CONNECT 隧道, 中转机只看到你连了
    #   api.weixin.qq.com, **看不到 AppSecret / access_token 明文**。
    #   形如 socks5://user:pass@1.2.3.4:1080 或 http://1.2.3.4:8080。留空=本机直连。
    wx_proxy: str = field(default_factory=lambda: _get("WX_PROXY", ""))
    # mp.weixin.qq.com 后台请求的出口。留空则复用 WX_PROXY；再空=本机直连。
    # ★ 号续的每个号都走固定 SOCKS5（如广州电信），cookie+指纹+代理三者一致才像
    #   同一台设备；只换 cookie 不改出口，服务端可能把 switch 当成异常登录。
    mp_proxy: str = field(default_factory=lambda: _get("MP_PROXY", "") or _get("WX_PROXY", ""))
    # 每号独立代理池（逗号分隔），按 bizuin/账号名稳定分配，避免多号同 IP。
    # 留空则用 MP_PROXY（全局）/本机直连；显式 --proxy 优先于池。
    mp_proxy_pool: str = field(default_factory=lambda: _get("MP_PROXY_POOL", ""))
    # mp 后台请求的 User-Agent。默认对齐号续内置浏览器的 Chrome 140；
    # 改这里会同时改 sec-ch-ua 头，避免 UA 与客户端提示头不一致。
    mp_ua: str = field(default_factory=lambda: _get(
        "MP_UA",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"))
    # 仅在确实要"反代"时才改这里(如 https://wx-proxy.yourdomain.com)。
    # ⚠️ 反代会解密再转发, 中转机能看到全部请求内容 —— 只有你自己完全掌控
    #    那台机器时才用, 第三方中转一律不要填。
    wx_api_base: str = field(
        default_factory=lambda: _get("WX_API_BASE", "https://api.weixin.qq.com"))
    # 自研 mp 后台投放层: 加密登录态用的密钥(首次自动生成并追加到 .env, 勿提交 git)
    mp_enc_key: str = field(default_factory=lambda: _get("MP_ENC_KEY", ""))
    # mp 会话续期(见 publishers/mp_renew.py)。
    # ★ 2026-10-27 实盘修正：访问后台只会把**客户端 cookie 的 Expires** 续到
    #   now+4d，服务端会话并不会因此延长（号 4/5 在第 4 天仍失效）。
    #   真正能续期的只有两条路：
    #     ① switchacct（要求登录时勾选“免扫码切换”，permit=1）；
    #     ② 重新扫码（permit=0 时的唯一办法，主流程会自动弹二维码）。
    # 下面两项只影响 switch 节奏与提示：
    #   - check_hours: 有 switch 权限(permit=1)时，距上次登录多久才 switch 一次
    #   - warn_hours:  CLI 里“已较久未重登”的提示阈值（只提示，不告警）
    mp_renew_check_hours: float = field(
        default_factory=lambda: float(_get("MP_RENEW_CHECK_HOURS", "20")))
    mp_renew_warn_hours: float = field(
        default_factory=lambda: float(_get("MP_RENEW_WARN_HOURS", "72")))
    # 看门狗: 距上次“续期成功”超过这个小时数就飞书告警（4h 一跑，30h = 连续漏 7 次）。
    # 这是“保证自动续期”的兜底 —— 即使某次计划任务静默失败，也会在 4 天窗口耗尽前暴露。
    mp_renew_stale_hours: float = field(
        default_factory=lambda: float(_get("MP_RENEW_STALE_HOURS", "30")))
    # ---- 真实会话寿命 / 主动扫码续期（2026-10-27 实盘修正）----
    # ★ 实测：号 4/5 在 `last_login_time + 4 天` 失效，期间 keepalive 每 4h 都成功；
    #   服务端 Set-Cookie 的 Expires 虽然被重签到 now+4d，但**服务端会话并没有
    #   跟着延长**。所以不能只看“Expires/上次续期成功”，要按登录时间算真实到期。
    mp_session_days: float = field(
        default_factory=lambda: float(_get("MP_SESSION_DAYS", "4")))
    # 观测到的**最短**会话寿命。号 6 实测约 54h（2.25 天）就失效，
    # 说明"登录后 4 天"只是上限。样本不足时按这个下限提前弹码，
    # 否则按 4 天算会在号已经死了之后才提醒（差 18 小时）。
    mp_session_floor_days: float = field(
        default_factory=lambda: float(_get("MP_SESSION_FLOOR_DAYS", "2.25")))
    # permit=0 的号没有任何服务端续期接口，只能重新扫码。剩余这么多小时就主动弹码。
    mp_renew_qr_before_hours: float = field(
        default_factory=lambda: float(_get("MP_RENEW_QR_BEFORE_HOURS", "24")))
    # 两次弹码提醒的冷却：每个号 4h 一轮检查，不设冷却会每轮都弹。
    mp_renew_qr_cooldown_hours: float = field(
        default_factory=lambda: float(_get("MP_RENEW_QR_COOLDOWN_HOURS", "6")))
    # 弹码后等待扫码的秒数（计划任务执行上限 20 分钟，留足余量）。
    mp_renew_qr_timeout: int = field(
        default_factory=lambda: int(_get("MP_RENEW_QR_TIMEOUT", "180")))
    # 每轮最多弹几个码：多个号同时到期时逐个弹，太多会超过计划任务 20 分钟上限，
    # 也会让用户不知道该扫哪张。超出的号下一轮（4h 后）继续。
    mp_renew_qr_max_per_run: int = field(
        default_factory=lambda: max(1, int(_get("MP_RENEW_QR_MAX_PER_RUN", "2"))))
    mp_renew_qr_enabled: bool = field(
        default_factory=lambda: _get("MP_RENEW_QR_ENABLED", "1") == "1")
    # 计划任务跑在用户的桌面会话里，直接把二维码图片弹出来最省事。
    mp_renew_qr_popup: bool = field(
        default_factory=lambda: _get("MP_RENEW_QR_POPUP", "1") == "1")
    # 已发表文章阅读数据：cron 每天从 mp 内容分析导入一次，喂给记忆系统。
    mp_stats_import: bool = field(
        default_factory=lambda: _get("MP_STATS_IMPORT", "1") == "1")
    mp_stats_days: int = field(
        default_factory=lambda: int(_get("MP_STATS_DAYS", "30")))
    # 互动数据（点赞/在看/分享/留言）只有单篇详情页 SSR 才有，逐篇请求且受频控，
    # 所以默认只跟最近 3 天新发布的篇目（覆盖峰值出现在发布后第 2 天）。
    mp_stats_interactions: bool = field(
        default_factory=lambda: _get("MP_STATS_INTERACTIONS", "1") == "1")
    mp_interactions_days: int = field(
        default_factory=lambda: max(1, min(30, int(_get("MP_INTERACTIONS_DAYS", "3")))))
    # 每号每天最多补几篇，0=不限（只受 days 窗口约束）
    mp_interactions_limit: int = field(
        default_factory=lambda: max(0, min(50, int(_get("MP_INTERACTIONS_LIMIT", "0")))))
    # 进程内自动续期（桌面安装版由 Electron 设环境变量=1；.env 也可开）
    auto_renew: bool = field(
        default_factory=lambda: _get("GZH_AUTO_RENEW", "0").strip().lower()
        in ("1", "true", "yes", "on"))
    renew_interval_min: int = field(
        default_factory=lambda: max(5, min(1440, int(_get("GZH_RENEW_INTERVAL_MIN", "60")))))
    renew_start_delay: int = field(
        default_factory=lambda: max(0, min(3600, int(_get("GZH_RENEW_START_DELAY", "60")))))

    # ---- 洗稿 ----
    # 成稿最少配图数(公众号图文没图体验极差; 原文无图时按实际可用数走)
    min_images: int = field(default_factory=lambda: int(_get("MIN_IMAGES", "2")))
    # 同一篇默认出几版供挑选
    default_variants: int = field(default_factory=lambda: int(_get("DEFAULT_VARIANTS", "3")))
    # 多版出稿的并发数(1 = 串行, 老行为)。洗稿耗时主要在等 LLM, 3 版并发
    # 能把单篇 wall clock 从 ~3T 压到 ~T; 模型限流时会由 call_llm 自动退避重试。
    variant_concurrency: int = field(
        default_factory=lambda: max(1, min(5, int(_get("VARIANT_CONCURRENCY", "3")))))
    # 抓取降级后正文少于这个字数 → 视为"没有原文"(提示词禁止编造具体细节)。
    # ★ 实测坑: mp 抓取失败会降级到 redian 摘要, 摘要也可能为空; 此时仍然走
    #   expand 提示词, 模型只凭标题就能编出画面/参数/剧情。必须有一个入口下限。
    min_source_chars: int = field(
        default_factory=lambda: int(_get("MIN_SOURCE_CHARS", "80")))
    # 原创度基准(原文)少于这个字数 → 不足以判 safe, 出稿时降级为 review。
    # ★ 基准是 redian 摘要(常见 100-300 字)时, 12-gram 照搬率天然偏低,
    #   判 safe 只是"比得少", 不是"抄得少"。自动投放必须卡这一道。
    orig_basis_min_chars: int = field(
        default_factory=lambda: int(_get("ORIG_BASIS_MIN_CHARS", "600")))

    # ---- 借封面（cookie 路线传不了本地图，只能借现成的微信 CDN 封面） ----
    # 顺序: 原文封面 → 正文首图/同资源 → 同类高阅读文章封面 → 本地生成(仅官方 API)
    cover_borrow: bool = field(
        default_factory=lambda: _get("COVER_BORROW", "1") == "1")
    cover_borrow_days: int = field(
        default_factory=lambda: int(_get("COVER_BORROW_DAYS", "60")))
    cover_borrow_limit: int = field(
        default_factory=lambda: int(_get("COVER_BORROW_LIMIT", "4")))
    # 正文配图：原文 0 图时，从同资源/同类高阅读文章借图（下载→去水印裁边→上传 CDN）。
    # 关掉就退回"只生成本地速览卡"。
    body_image_borrow: bool = field(
        default_factory=lambda: _get("BODY_IMAGE_BORROW", "1") == "1")
    body_image_borrow_limit: int = field(
        default_factory=lambda: max(0, int(_get("BODY_IMAGE_BORROW_LIMIT", "2"))))
    cover_borrow_min_read: int = field(
        default_factory=lambda: int(_get("COVER_BORROW_MIN_READ", "100")))
    # 同类/同资源都借不到时，是否退到"同**类目**高阅读文章"的封面。
    # ★★ 默认关闭：这是**跨题材**借用，实测会把「考研大纲」配上「大学教材里
    #    性骚扰案例」的截图，和文章完全对不上。需要时再显式打开，并人工复核。
    cover_borrow_category: bool = field(
        default_factory=lambda: _get("COVER_BORROW_CATEGORY", "0") == "1")
    cover_borrow_category_days: int = field(
        default_factory=lambda: int(_get("COVER_BORROW_CATEGORY_DAYS", "90")))

    # ---- 定时调度 ----
    auto_interval_min: int = field(default_factory=lambda: int(_get("AUTO_INTERVAL_MIN", "60")))
    auto_limit: int = field(default_factory=lambda: int(_get("AUTO_LIMIT", "3")))
    auto_variants: int = field(default_factory=lambda: int(_get("AUTO_VARIANTS", "3")))
    # 安全阀: 自动投放默认关。设为 1 才会自动投草稿, 且只投原创度 safe 的版本
    auto_push: bool = field(default_factory=lambda: _get("AUTO_PUSH", "0") == "1")
    # 自动投放时是否也允许 **review** 版本进草稿箱。
    # ★ 仍然只建草稿、不群发; review 只是"原创度基准不足/需人工确认",
    #   不是"不能建草稿"。默认 0 = 只投 safe; 设 1 后 review 也会建草稿,
    #   提醒/日志里会标注 review, 发布前仍需人工确认。
    auto_push_review: bool = field(
        default_factory=lambda: _get("AUTO_PUSH_REVIEW", "0") == "1")
    # 自动投放的文风下限(AI 味检测分, 100=自然)。
    # ★ 默认 60 = 只投 clean/mild, **heavy 档(一眼 AI)不自动投**, 留给人工润色。
    #   依据: aiflavor 把 <60 判 heavy(硬伤词多/句长过于齐整), 这类稿子投出去
    #   读者和平台都会当营销稿。设 0 可关闭该闸。
    auto_push_min_flavor: int = field(
        default_factory=lambda: max(0, int(_get("AUTO_PUSH_MIN_FLAVOR", "60"))))

    # ---- 进程内每日出稿(server/generation_scheduler.py) ----
    # ★ 默认开: 安装版没有 CLI / 计划任务, 客户端必须自己到点出稿, 否则
    #   「出稿 → 投草稿 → 合并 → 发表」在客户端内不闭环。仓库开发库由
    #   desktop/main.js 显式设 GENERATION_AUTO=0, 避免动仓库数据。
    generation_auto: bool = field(
        default_factory=lambda: _get("GENERATION_AUTO", "1") == "1")
    # 每天几点开始出稿(本地时间)。与合并 07:30 / 群发 08:00 / 养号 09:00 错开。
    generation_at: str = field(default_factory=lambda: _get("GENERATION_AT", "06:00"))
    # 调度线程轮询间隔(秒); 到点判定按 generation_at, 这里只决定多快发现到点。
    generation_scan_sec: int = field(
        default_factory=lambda: max(60, int(_get("GENERATION_SCAN_SEC", "300"))))

    # ---- 智能决策(agent) ----
    # 每天最多自动推进几篇(防刷屏)
    daily_quota: int = field(default_factory=lambda: int(_get("DAILY_QUOTA", "3")))
    # 按号覆盖每日配额, 如 `5:3,6:3`; 未列出的号用 daily_quota。
    daily_quota_overrides: dict[int, int] = field(
        default_factory=lambda: _parse_quota_overrides(_get("DAILY_QUOTA_OVERRIDES", "")))

    def quota_for(self, account_id: int | None) -> int:
        """按号取每日配额。

        account_id=None 表示全局口径(per_account_progress=0 时), 直接用全局值;
        指定账号时优先 DAILY_QUOTA_OVERRIDES, 没配则回落到 DAILY_QUOTA。
        """
        if account_id is None:
            return self.daily_quota
        try:
            return self.daily_quota_overrides.get(int(account_id), self.daily_quota)
        except (TypeError, ValueError):
            return self.daily_quota

    # 推荐池大小: 每次评估多少个候选
    decide_pool: int = field(default_factory=lambda: int(_get("DECIDE_POOL", "60")))
    # 同一资源(标题归一后)多少天内不再重复发
    cooldown_days: int = field(default_factory=lambda: int(_get("COOLDOWN_DAYS", "14")))
    # 需求信号回看窗口(天)
    demand_days: int = field(default_factory=lambda: int(_get("DEMAND_DAYS", "14")))
    # 时效硬上限: 原文发布超过 N 天直接拦截, 不参与发布。
    # ★ 为什么需要: cron 的 days 窗口按 created_at(入库时间)过滤, 补采会把
    #   半年前的旧文刷进"近 2 天"; fresh 因子只降分, 高分旧文仍可能过线。
    #   实测 2026-10-25 #2854 发布 6.2 天仍被生成。
    # ★ 默认 5 天: 生命周期第 4-5 天约走完 50%, 再往后就是吃尾巴;
    #   实测 7 天窗口里 5 天上限会拦 39 条 4-6 天旧文, 仍留 125 条干净候选。
    #   0 = 关闭硬上限。
    max_age_days: int = field(
        default_factory=lambda: int(_get("MAX_AGE_DAYS", "5")))
    # 是否使用闲鱼在售数据作为需求信号。
    # ★ 本项目产出的是**公众号草稿**, 闲鱼"有人在卖/标价多少"属于变现侧信号。
    #   设 0 后需求分只用迅雷群 + B站网盘榜; 变现因子里的"闲鱼有人付费"加分
    #   也会自然消失(没有价格证据)。默认 1 = 保持老行为。
    demand_xianyu: bool = field(
        default_factory=lambda: _get("DEMAND_XIANYU", "1").strip().lower()
        not in ("0", "false", "no", "off"))

    # ---- 跨平台同行参考（抖音/B站/微博/小红书） ----
    # 只进洗稿 prompt 和标题撞车检查，不直接当可发候选（它们大多没有我方盘链）。
    # 数据来源与新鲜度见 sources/reference.py 顶部；小红书走
    # config/reference_sources.py 外部只读源。
    reference_enabled: bool = field(
        default_factory=lambda: _get("REFERENCE_ENABLED", "1") == "1")
    reference_days: int = field(
        default_factory=lambda: int(_get("REFERENCE_DAYS", "14")))
    reference_limit: int = field(
        default_factory=lambda: int(_get("REFERENCE_LIMIT", "12")))
    reference_platforms: str = field(
        default_factory=lambda: _get("REFERENCE_PLATFORMS",
                                     "douyin,bilibili,weibo,xiaohongshu"))
    # 活跃源没数据时，最多回看多少天的旧数据（会明确标注"数据较旧"）
    reference_stale_days: int = field(
        default_factory=lambda: int(_get("REFERENCE_STALE_DAYS", "60")))
    # 决策阈值: 总分 >= 该值才自动推进, 低于 hold_line 直接丢弃。
    # ★ 62 → 55 (2026-11-17): 需求因子以前在"没命中"时按 conf=1 的 0 分参与加权,
    #   把整池最高分压到 51.8, 62 线一条都过不了(当天 15 篇 publish 全部是
    #   第三遍爆款例外破例放出来的)。_f_demand 改成没信号就降 conf 后, 分数尺度
    #   整体上移; 阈值必须跟着重标定, 否则等于没改。实测 55 线正好落在
    #   "13 个号 × 2 篇 = 26 篇/天"的实际需求上。
    decide_pass: float = field(default_factory=lambda: float(_get("DECIDE_PASS", "55")))
    decide_hold: float = field(default_factory=lambda: float(_get("DECIDE_HOLD", "45")))
    # 爆款例外: 候选自己没阅读数, 但同标题/同资源最高阅读 >= 该值 → 允许在
    # **配额还有剩余**时最多放 proven_max 条, 不降低全局阈值。
    # 实测「刺绣打字机 1863 / 梦女模拟器 1197 / 恋爱年龄差 956」都被 62 分挡住。
    decide_proven_read: int = field(
        default_factory=lambda: int(_get("DECIDE_PROVEN_READ", "500")))
    decide_proven_max: int = field(
        default_factory=lambda: int(_get("DECIDE_PROVEN_MAX", "2")))

    # ---- 爆款加急（发现 → 立即出稿 → 提醒；仍然只建草稿） ----
    # 判定: 本文阅读或同题/同资源最高阅读 >= BURST_READ。
    # 频率: 调度器在每小时轮询之间，每 BURST_CHECK_MIN 分钟做一次只读扫描。
    burst_enabled: bool = field(
        default_factory=lambda: _get("BURST_ENABLED", "1") == "1")
    burst_read: int = field(
        default_factory=lambda: int(_get("BURST_READ", "1000")))
    # 爆款只看"发布多久内"的资源。网盘资源第 4 天已完成约 50% 传播，
    # 7 天后 60%、14 天 100% —— 太老的"高阅读"是历史数据，不是当下机会。
    burst_max_age_days: int = field(
        default_factory=lambda: max(1, int(_get("BURST_MAX_AGE_DAYS", "3"))))
    burst_check_min: int = field(
        default_factory=lambda: max(1, int(_get("BURST_CHECK_MIN", "10"))))
    # 每个号每天最多加急出稿几篇（**按号计**，不占用正常配额）。
    # 想严格控制账号节奏就设 0（只提醒不出稿）。
    burst_daily_cap: int = field(
        default_factory=lambda: max(0, int(_get("BURST_DAILY_CAP", "1"))))
    # 全局每天最多加急几篇（跨号总闸，防止每个号都放量）。
    burst_global_cap: int = field(
        default_factory=lambda: max(0, int(_get("BURST_GLOBAL_CAP", "6"))))
    # 加急优先处理的账号顺序（强号优先，如 6,5,1,2,4）；未列出的排后面。
    burst_priority_accounts: list[int] = field(
        default_factory=lambda: _parse_int_list(_get("BURST_PRIORITY_ACCOUNTS", "")))
    # 强爆款（≥2× BURST_READ）在普通爆款名额之外额外允许几篇/天（按号）。
    # 实测 2026-10-24 两条 2427 阅读的强爆款被 cap=2 挡掉。
    burst_strong_extra: int = field(
        default_factory=lambda: max(0, int(_get("BURST_STRONG_EXTRA", "2"))))
    # 正常配额已满时，是否仍允许爆款加急（默认允许，上限仍是 BURST_DAILY_CAP）
    burst_over_quota: bool = field(
        default_factory=lambda: _get("BURST_OVER_QUOTA", "1") == "1")
    # 发现后是否立即出稿（False = 只提醒，等人工触发）
    burst_auto_gen: bool = field(
        default_factory=lambda: _get("BURST_AUTO_GEN", "1") == "1")
    # 加急出稿后是否直接投草稿箱（只建草稿，不群发）。
    # ★ 以前 generate 用 push=False, 爆款稿只留在本地, 提醒说"草稿已出"但后台没有。
    burst_auto_push: bool = field(
        default_factory=lambda: _get("BURST_AUTO_PUSH", "1") == "1")
    # 提醒渠道: 空 = 只写 data/burst_alerts.jsonl + 日志；填 URL 则同时 POST
    burst_alert_webhook: str = field(
        default_factory=lambda: _get("BURST_ALERT_WEBHOOK", ""))
    burst_alert_kind: str = field(
        default_factory=lambda: _get("BURST_ALERT_KIND", "generic"))

    # ---- 热点桥（热榜爆发 → 同题材带盘链文章 → 加急/待转存） ----
    # 热榜数据来自 redian 的 hotspot_events / hot_source_items(只读)。
    # 开 = 调度器每轮顺带跑一次热点扫描, 把"热点命中 + 已带我方链"的文章
    # 送进爆款加急通道; "别人发了带盘链、但我方还没转存"的进待转存清单提醒。
    hotspot_bridge: bool = field(
        default_factory=lambda: _get("HOTSPOT_BRIDGE", "1") == "1")
    # 只看最近 N 小时内的热点(热榜变化快, 半天前的已经不算"大瓜")。
    hotspot_window_hours: int = field(
        default_factory=lambda: max(1, int(_get("HOTSPOT_WINDOW_HOURS", "24"))))
    # 热点要同时出现在几个平台才算"真的火"(单平台头条多是编辑置顶, 噪声大)。
    hotspot_min_platforms: int = field(
        default_factory=lambda: max(1, int(_get("HOTSPOT_MIN_PLATFORMS", "2"))))
    # 与已带我方链文章的匹配门槛(0-1)。4-gram 命中比例, 越高越严。
    hotspot_match_ratio: float = field(
        default_factory=lambda: min(1.0, max(0.2, float(_get("HOTSPOT_MATCH_RATIO", "0.34")))))
    # 同一轮最多把几条热点送进加急/待转存提醒(防一次刷屏)。
    hotspot_max_events: int = field(
        default_factory=lambda: max(1, int(_get("HOTSPOT_MAX_EVENTS", "5"))))

    # 同一轮出稿里同一类目最多几篇。
    # ★ 踩到的现实: 某天新增候选前 5 条全是「XX省事业单位招聘公告」,
    #   一天 3 篇全发这类, 账号画像会立刻变成"招聘公告搬运号"。
    #   设为 1 = 严格不重复; 设为 0 = 不限制(退回旧行为)。
    decide_max_per_cat: int = field(
        default_factory=lambda: int(_get("DECIDE_MAX_PER_CAT", "2")))
    # 同一 4-gram 题材簇每天最多几篇（跨号软上限）。0 = 关闭。
    # ★ 实测 2026-10-25 一天 14/19 篇都是「演唱会座位模拟器」，类目都归到"其它"，
    #   类目多样性抓不到这种"同一题材换皮"。
    decide_max_per_topic: int = field(
        default_factory=lambda: int(_get("DECIDE_MAX_PER_TOPIC", "6")))
    # 爆款资源是否豁免题材上限。1(默认)=爆款资源允许每个号都发;
    # 普通同题材换皮仍受 DECIDE_MAX_PER_TOPIC 限制。
    decide_topic_burst_exempt: bool = field(
        default_factory=lambda: _get("DECIDE_TOPIC_BURST_EXEMPT", "1") == "1")
    # 爆款文章是否豁免「同资源/同标题 N 天内发过」冷却。
    # 1(默认)=爆款(同标题/同资源最高阅读 >= BURST_READ 且在时效内)允许重复发;
    # 非爆款仍受 COOLDOWN_DAYS 限制。生命周期走完/本批去重照旧拦截。
    decide_cooldown_burst_exempt: bool = field(
        default_factory=lambda: _get("DECIDE_COOLDOWN_BURST_EXEMPT", "1") == "1")
    # 同一资源**每天最多铺到几个号**。0 = 不限制(退回旧行为)。
    # ★ 实测(2026-11-15/16): 13 个号每天只发 f365 + 47e6 两个资源,
    #   11-16 的 26 篇成稿里这两个占 25 篇 —— 一个资源被投诉或限流,
    #   13 个号会一起完蛋。爆款豁免冷却让"多铺"变成默认行为, 所以必须
    #   单独卡一层"铺到几个号为止", 剩下的号宁可当天少一篇。
    # ★ 只限制"还没铺过的新号": 今天已经铺过的号不受影响, 否则每小时一轮的
    #   调度会把当天已经发出去的号重新判一遍, 结果全被顺延。
    decide_max_accounts_per_res: int = field(
        default_factory=lambda: max(0, int(_get("DECIDE_MAX_ACCOUNTS_PER_RES", "8"))))

    # ---- 实体台账（见 pipeline/entity.py，2026-11-20 阅读归因落地）----
    # 1(默认)=按"标题里那个词有没有人搜"做拦截，并把已经跑出过量的词锁给赢家号。
    # 0 = 关闭（退回只按分数 + 资源/类目配额的老行为）。
    decide_entity_guard: bool = field(
        default_factory=lambda: _get("DECIDE_ENTITY_GUARD", "1") == "1")
    # 判定"没人搜"前至少要发过几篇。样本不足一律按 unknown 处理，不惩罚。
    # ★ 定 3: 实测 n>=3 时死词 13 个（拼豆速拼图纸 9 篇 s7 最高 15、出生那天的月亮
    #   7 篇最高 14、奶蛙快跑 5 篇恒 0），这些词继续铺 100% 是 0 流量；
    #   n>=2 会把只发过两次的样本也算死，误伤偏大。
    decide_entity_min_posts: int = field(
        default_factory=lambda: max(1, int(_get("DECIDE_ENTITY_MIN_POSTS", "3"))))
    # 这个词历史上单篇搜一搜阅读最高到多少才算"有人搜"。低于它且发够篇数 = dead。
    # ★ 定 20: 搜一搜分布的中位是 6-20 档，20 以下是"第 10 屏开外"的量级；
    #   实测 set 20 时死词 62 篇（占 451 篇的 13.7%），收益 <20 的占位稿明确是浪费。
    #   0 = 关闭 dead 判定（仍然做词锁给赢家号）。
    decide_entity_dead_src7: int = field(
        default_factory=lambda: max(0, int(_get("DECIDE_ENTITY_DEAD_SRC7", "20"))))
    # 同一个（已跑出过量的）词每天最多交给几个号。
    # ★ 定 1: 同实体同日多号 73 组里赢家占该组搜一搜中位 72.7%，全周期最大号
    #   占比中位 100%（85/102 个 ≥80%）。换号摊量几乎不增加总量，只是把同一个
    #   词的排名机会拆散。0 = 不限制（退回"一个爆款铺 8 个号"）。
    decide_entity_max_accounts: int = field(
        default_factory=lambda: max(0, int(_get("DECIDE_ENTITY_MAX_ACCOUNTS", "1"))))

    # 同一资源铺到多个号时, 跨号成稿标题的近似度上限(bigram Jaccard)。
    # 归一后完全相同的标题一定拦(那是硬撞车)。近似则看这个阈值:
    # ★ 实测 2026-11-17: 13 个号铺同一个 lovei 资源, 27 对成稿标题归一后完全一致,
    #   早上的批次里出现「lovei测试链接入口直达，手机打开就能测（附链接）」被
    #   4 个号一模一样用掉。原来 dedup 按 article_id 排除, 同一篇在别的号互相看不见。
    # 比较的是归一后整句的 bigram Jaccard(不剥资源名前缀, 理由见 dedup._title_sim)。
    # 0 = 关闭近似检查(仍然拦完全相同)。
    # ★ 定 0.70(2026-11-17 用 920 篇真实成稿逐条模拟 dedup.find 标定):
    #   按 resource_name 分同/异资源, 逐条比较"新稿 vs 历史最高相似度":
    #     阈值  拦同资源  召回    误伤异源  误伤率  精确率
    #     0.55    588   64.0%     34    3.70%   94.5%
    #     0.60    514   55.9%     17    1.85%   96.8%
    #     0.65    437   47.6%     11    1.20%   97.5%
    #     0.68    400   43.5%      7    0.76%   98.3%
    #     0.70    363   39.5%      3    0.33%   99.2%  ← 拐点
    #     0.75    296   32.2%      3    0.33%   99.0%
    #   0.70 与 0.75 的误伤完全相同(都是 3 对, 且那 3 对核实后仍是同资源换皮),
    #   但 0.70 多拦 66 条 —— 逐条看过, 全是"同一资源换标点/换尾巴"
    #   (「…入口直达，选座前先看实拍视角」vs「…入口直达选座前先看实拍视角」)。
    #   每天实际多判重的量: 11-04~11-17 两周 0.75 拦 215 条 / 0.70 拦 258 条(+20%)。
    #   0.65 以下误伤率开始翻倍(1.2%→1.85%→3.7%), 且会拦掉真不同题材的稿, 不再下调。
    decide_title_dup_sim: float = field(
        default_factory=lambda: max(0.0, float(_get("DECIDE_TITLE_DUP_SIM", "0.70"))))

    # ---- 尾声拦截(别吃尾巴) ----
    # 剩余窗口 = 1 - 生命周期累计比例(见 pipeline/heat.py), ≤5% 就是彻底走完了。
    # ★ 实测(2026-10-21, 60 条候选): 17 条剩余 ≤5%, 首发 12.8~38.5 天前、已发 2~15 篇,
    #   它们占了总分前八里的五个位子 —— 系统当时正在**优先吃尾巴**。
    #   砍掉后还剩 43 条, 配额 6 篇/天完全够, 所以这是纯收益。
    # ★ 关掉它(=0)会退回"只按分数排"的旧行为, 想复现老结果时用。
    tail_guard: bool = field(
        default_factory=lambda: _get("TAIL_GUARD", "1").strip().lower()
        not in ("0", "false", "no", "off"))
    tail_remaining: float = field(
        default_factory=lambda: float(_get("TAIL_REMAINING", "0.05")))

    # ---- 题材级热度(跨盘链聚合) ----
    # ★ 为什么单靠上面那条不够(2026-11-24 归因):
    #   一个热点被 15 个号追发时, **每个号都用自己的盘链**。heat.measure() 按 res_key
    #   统计, 于是每个盘链各自 authors=1 → 拥挤度惩罚 crowd=1/(1+0.30*max(0,1-2)) 恒为满值
    #   → 全库都在追的过气题材在盘链层被判成"加速期", 系统继续出稿。
    #   实测麦穗与羊: 15 个号共 101 篇, 盘链层 12 篇/authors=1/加速期;
    #   题材层 15 号/101 篇/加速比 0.59/剩余窗口 23% → 衰退期, 热度 1.1。
    #   全库 authors>=8 且 posts>=20 的题材 38 个, 其中 26 个命中"拥挤+减速"。
    # ★ topic_guard 管硬拦截(直接不让进候选), topic_heat_factor 管打分(换掉 heat 因子)。
    #   两个独立开关: 想只降权不拦死就关前一个。
    topic_guard: bool = field(
        default_factory=lambda: _get("TOPIC_GUARD", "1").strip().lower()
        not in ("0", "false", "no", "off"))
    topic_heat_factor: bool = field(
        default_factory=lambda: _get("TOPIC_HEAT_FACTOR", "1").strip().lower()
        not in ("0", "false", "no", "off"))

    # ---- 成稿长度目标(扩写模式) ----
    # 网盘资源号原文普遍只有 100-500 字, 走 expand 创作。
    # 原先提示词写死"300-600 字", 实测 40 篇成稿真实正文中位仅 **768 字**
    # (库里的 word_count 是 Markdown 源码长度, 虚高近 2 倍, 别拿它判断长短)。
    # 这个长度做资源帖偏薄: 完读率和广告曝光都吃亏。
    # 调到 900-1200 后正文约 1100 字上下。
    # ★ 别贪长: 实测同一篇扩到 1374 字时原创度从 97 掉到 89(最长连续 34 字, 超 30 就降级),
    #   因为原文只有一两百字, 写越长越容易沿用它的句子。嫌薄就往上加, 但要看原创度。
    expand_min_chars: int = field(
        default_factory=lambda: int(_get("EXPAND_MIN_CHARS", "900")))
    expand_max_chars: int = field(
        default_factory=lambda: int(_get("EXPAND_MAX_CHARS", "1200")))

    # ---- 事实骨架法(降照搬) ----
    # 根因: 原文全文在 prompt 里, 原文越长模型越贴着原句写。
    # 实测 #2577(原文 644 字) 三版原创度 87/85/83、最长连续 60 字;
    #      #2534(原文 213 字) 三版全 99。⇒ 对"够长"的原文先抽骨架(数字/日期/文件名/
    # 提取码) + LLM 压要点, 再把【骨架+要点】给写稿模型, 原句根本不进 prompt。
    # 设 0 关闭, 退回"原文全文"老路。
    skeleton_enabled: bool = field(
        default_factory=lambda: _get("SKELETON_ENABLED", "1") == "1")
    # 原文达到多少字才启用。太短(百来字)本来就不会照搬, 多一次压缩纯浪费。
    skeleton_min_chars: int = field(
        default_factory=lambda: int(_get("SKELETON_MIN_CHARS", "400")))

    # ---- 直接复用 redian 已采集的正文(省掉一次 mp 抓取) ----
    # 默认关闭: redian 的 content 是摘要 —— 实测 2472 篇里 66% 不足 200 字,
    # 拿它洗稿信息量不够。但如果你只是想省抓取、或者 mp 抓取被风控, 可以打开:
    # content 长度达到阈值就直接用, 不再访问 mp.weixin.qq.com。
    reuse_redian_content: bool = field(
        default_factory=lambda: _get("REUSE_REDIAN_CONTENT", "0") == "1")
    reuse_min_chars: int = field(
        default_factory=lambda: int(_get("REUSE_MIN_CHARS", "600")))

    # ---- 养号稿(纯原创正能量, 不带任何网盘链接) ----
    # 作用: 一个号只发资源帖, 平台侧画像就是纯营销号。养号稿补"正常创作者"的内容底色。
    nurture_enabled: bool = field(default_factory=lambda: _get("NURTURE_ENABLED", "1") == "1")
    nurture_interval_days: int = field(
        default_factory=lambda: int(_get("NURTURE_INTERVAL_DAYS", "3")))
    nurture_words: int = field(default_factory=lambda: int(_get("NURTURE_WORDS", "1100")))
    # 养号稿每天最多投几篇进草稿箱（每号每天独立计数）。0 = 不自动投，只出稿。
    # ★ 用户 2026-11-30 口径：养号稿慢慢投，一次投太多会被风控。
    #   积压的养号稿由定时任务按这个额度从最早的一篇开始逐日推进，
    #   而不是一次性把十几篇全塞进草稿箱。
    nurture_push_per_day: int = field(
        default_factory=lambda: max(0, int(_get("NURTURE_PUSH_PER_DAY", "1") or 1)))
    # 同一养号立意跨账号冷却天数。实测 2026-10-24 号2~号6 五篇养号稿
    # 全用同一个方向（"把一件很小的事坚持做下去"），标题都是擦灶台/擦桌子。
    nurture_cross_cooldown_days: int = field(
        default_factory=lambda: max(0, int(_get("NURTURE_CROSS_COOLDOWN_DAYS", "7"))))
    # 养号稿独立定时**发表**：每天到点把各号草稿箱里的一篇养号稿单发出去。
    # ★ 用户 2026-11-30 口径："发完带链接的，然后再发一篇我们的养号稿"。
    #   养号稿原先只投草稿箱、没有发表路径（114 篇积压），补这条独立定时。
    #   每天每号最多一篇（`NURTURE_PUBLISH_AT` 之后才动手）；仍受
    #   `WX_ALLOW_FREEPUBLISH` 总开关约束；只碰「全自动发表」标签的号。
    nurture_publish_enabled: bool = field(
        default_factory=lambda: _get("NURTURE_PUBLISH_ENABLED", "1") == "1")
    nurture_publish_at: str = field(
        default_factory=lambda: _get("NURTURE_PUBLISH_AT", "09:00"))

    # ---- 多账号 ----
    # 默认目标账号 id (0 = 上面的 .env 账号; 1 起是网站/CLI 添加的账号)
    default_account_id: int = field(default_factory=lambda: int(_get("DEFAULT_ACCOUNT_ID", "0")))
    # 进度与配额按账号各算:
    #   1(默认) = 每个号独立 —— A 号发过的资源 B 号还能发, 每日配额也各自 3 篇
    #   0       = 全局唯一进度 —— 适合"一篇只发一次、多号只是分流出口"的用法
    per_account_progress: bool = field(
        default_factory=lambda: _get("PER_ACCOUNT_PROGRESS", "1") == "1")
    # 同资源冷却是否跨账号: 1(默认)=同一个网盘资源 14 天内只发一次(换号发也是自己抢自己流量)
    cross_account_cooldown: bool = field(
        default_factory=lambda: _get("CROSS_ACCOUNT_COOLDOWN", "1") == "1")
    # 出稿去重是否跨账号: 1(默认)=自己抄自己也算撞车, 哪怕发在不同号
    cross_account_dedup: bool = field(
        default_factory=lambda: _get("CROSS_ACCOUNT_DEDUP", "1") == "1")

    # ---- 输出 ----
    output_dir: str = field(default_factory=lambda: _get(
        "GZH_OUTPUT_DIR", str(HOME / "outputs")))
    db_path: str = field(default_factory=lambda: _get(
        "GZH_DB", str(HOME / "data" / "gzhzdfw.db")))
    #: 日志保留天数。0 = 不清理。实测一天最多 616KB，30 天约 18MB，够排查用。
    log_keep_days: int = field(default_factory=lambda: int(_get("LOG_KEEP_DAYS", "30")))

    # ---- 内容红线(影视/短剧/文档搬运一律不发, 见 pipeline/filters.py) ----
    block_content: bool = field(
        default_factory=lambda: _get("BLOCK_CONTENT", "1") == "1")
    #: 额外要拦的词, 逗号分隔(子串匹配)。改这个不用动代码。
    block_extra: str = field(default_factory=lambda: _get("BLOCK_EXTRA", ""))
    #: 额外放行的词, 优先级最高(命中即放)。词表误伤时用这个救单条。
    block_allow: str = field(default_factory=lambda: _get("BLOCK_ALLOW", ""))

    # ---- 出口隔离(多号共用本机 IP, 见 pipeline/egress.py) ----
    # off = 不检查; warn = 只提示(默认, 保持历史行为); block = 拒绝出稿/投放。
    # ★ 默认 warn 而不是 block: 上线当时有 5 个在用号(1/2/4/6/8)全走本机 IP,
    #   直接 block 会一次性停掉它们, 需要人工确认后显式改成 block(或先配代理)。
    egress_guard: str = field(
        default_factory=lambda: _get("EGRESS_GUARD", "warn").strip().lower())
    #: 显式放行的号(逗号分隔)。还没配代理但必须先发的号写在这里。
    egress_allow_accounts: list[int] = field(
        default_factory=lambda: _parse_int_list(_get("EGRESS_ALLOW_ACCOUNTS", "")))

    # ---- Web 服务 ----
    api_host: str = field(default_factory=lambda: _get("API_HOST", "127.0.0.1"))
    api_port: int = field(default_factory=lambda: int(_get("API_PORT", "8787")))
    # 上线开关: 为空 = 本机免登录; 设了值则所有 /api 请求都要带
    # `Authorization: Bearer <token>`。本机自用留空即可, 部署到公网**必须**设置。
    api_token: str = field(default_factory=lambda: _get("API_TOKEN", ""))
    # 公网部署时的安全开关：
    # - API_DOCS_ENABLED=0 关闭 /api/docs、/api/openapi.json（默认开，方便本机调试）
    # - BOOTSTRAP_TOKEN 首个管理员创建令牌（公网/反代后面必须设置）
    # - ALLOW_INSECURE_PUBLIC=1 明确允许"对外监听但无任何鉴权"（仅调试）
    # - ALLOW_PRIVATE_NETWORK=1 允许抓取内网/回环图片（仅测试）
    api_docs_enabled: bool = field(
        default_factory=lambda: _get(
            "API_DOCS_ENABLED",
            # 本机默认开（调试方便）；对外监听默认关（不泄露接口结构）
            "1" if _get("API_HOST", "127.0.0.1").strip().lower()
            in ("127.0.0.1", "localhost", "::1") else "0",
        ) == "1")
    bootstrap_token: str = field(default_factory=lambda: _get("BOOTSTRAP_TOKEN", ""))
    allow_insecure_public: bool = field(
        default_factory=lambda: _get("ALLOW_INSECURE_PUBLIC", "0") == "1")
    allow_private_network: bool = field(
        default_factory=lambda: _get("ALLOW_PRIVATE_NETWORK", "0") == "1")
    # 允许跨域的来源(逗号分隔)。只在用 Vite dev server 热更新时需要, 生产同源可为空。
    cors_origins: str = field(default_factory=lambda: _get(
        "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"))


settings = Settings()

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI "
    "MiniProgramEnv/Windows WindowsWechat"
)
