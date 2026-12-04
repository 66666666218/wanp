# -*- coding: utf-8 -*-
"""卡密授权服务器(独立部署,与矩阵系统零耦合)。

    # 本机试跑
    LICENSE_ADMIN_KEY=test123 uvicorn license_server.app:app --port 9777
    # 正式部署:任意 VPS 上同命令 + Nginx 套 HTTPS;LICENSE_DB 换数据盘路径

    管理接口都要求 `X-Admin-Key` 请求头等于环境变量 LICENSE_ADMIN_KEY。

    ★ 设计取舍(2026-10-31):
    - SQLite 单文件(LICENSE_DB 环境变量可改路径),不引 ORM —— 授权服务
      要的是"扔到任何一台 VPS 上 python 一条命令就能跑",依赖越少越好。
    - 卡密首激活**绑机器码**,换机=不能用(换机走管理员重置)。
    - 心跳返回 `expires_at`,客户端本地宽限(license_offline_grace_hours)
      之内失联也能跑,超宽限必须再联上 —— 断网破解窗口被压到常数。
    - `revoked` 是远程禁用开关:心跳一返回,客户端当轮退出。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

DB_PATH = Path(os.environ.get("LICENSE_DB", "data/licenses.db"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


_DDL_CARDS = """CREATE TABLE IF NOT EXISTS cards(
        key         TEXT PRIMARY KEY,
        note        TEXT DEFAULT '',
        duration_days INTEGER NOT NULL,
        status      TEXT DEFAULT 'unused',   -- unused/active/revoked
        machine_code TEXT DEFAULT '',
        activated_at TEXT DEFAULT '',
        expires_at  TEXT DEFAULT '',
        last_heartbeat_at TEXT DEFAULT '',
        last_ip     TEXT DEFAULT '',
        reset_count INTEGER DEFAULT 0,
        flag        TEXT DEFAULT '',
        product     TEXT DEFAULT 'matrix',
        fixed_expires TEXT DEFAULT '',
        plan        TEXT DEFAULT 'custom',  -- 套餐名(monthly/quarterly/yearly)
        llm_quota   INTEGER DEFAULT 0,      -- 每月 token 上限(0=不含额度,
                                            --  2026-12-03 起;此前 0 曾当"不限额")
        llm_used    INTEGER DEFAULT 0,      -- 本月已用 token
        llm_period  TEXT DEFAULT '')"""

# 自助购买订单(2026-11-09): 易支付回调自动发卡, 客户端凭订单号取卡密
_DDL_ORDERS = """CREATE TABLE IF NOT EXISTS orders(
        order_no TEXT PRIMARY KEY,
        product TEXT DEFAULT 'gzhzdfw',
        plan TEXT NOT NULL,
        money TEXT NOT NULL,
        status TEXT DEFAULT 'pending',   -- pending/paid/expired
        card_key TEXT DEFAULT '',
        machine_code TEXT DEFAULT '',
        trade_no TEXT DEFAULT '',
        created_at TEXT DEFAULT '',
        paid_at TEXT DEFAULT '',
        client_ip TEXT DEFAULT '')"""

#: 审计表(2026-11-25 提到模块级):原来只在 _db() 里懒建,而 _migrate()
#: 在模块导入时就 `DELETE FROM events` —— 全新库(第一次部署/换机)导入即
#: `no such table: events` 崩掉,线上老库因为有表所以一直没暴露。
_DDL_EVENTS = """CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, card_key TEXT, kind TEXT, ip TEXT, detail TEXT)"""

# ★ 独立 AI key(2026-12-03):和 cards 彻底分开 —— 只想买 AI 额度的客户
#   不必先买软件卡,也不会因为软件卡过期/换机而被掐掉 AI。
#   quota 按自然月重置(period=YYYY-MM),0=不限额;expires_at 可空=长期有效。
_DDL_API_KEYS = """CREATE TABLE IF NOT EXISTS api_keys(
        key         TEXT PRIMARY KEY,
        note        TEXT DEFAULT '',
        status      TEXT DEFAULT 'active',   -- active/revoked
        quota       INTEGER DEFAULT 0,       -- 每月 token 上限(0=不限额)
        used        INTEGER DEFAULT 0,
        period      TEXT DEFAULT '',
        expires_at  TEXT DEFAULT '',
        created_at  TEXT DEFAULT '')"""


def _migrate() -> None:
    """存量库自动补列(2026-10-31 买卡后防线:IP/审计/限次;
    2026-10-31 晚 多产品:product 字段)。全新库先建表再补列。"""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute(_DDL_CARDS)
    conn.execute(_DDL_ORDERS)
    conn.execute(_DDL_EVENTS)
    conn.execute(_DDL_API_KEYS)
    have = {r[1] for r in conn.execute("PRAGMA table_info(cards)")}
    for col, ddl in (("last_ip", "TEXT DEFAULT ''"),
                     ("reset_count", "INTEGER DEFAULT 0"),
                     ("flag", "TEXT DEFAULT ''"),
                     ("product", "TEXT DEFAULT 'matrix'"),
                     ("fixed_expires", "TEXT DEFAULT ''"),
                     # 2026-11-19 AI 套餐:老卡 plan=custom、llm_quota=0(不限额)
                     # —— 不能让上线新套餐把已售卡的 AI 掐掉。
                     ("plan", "TEXT DEFAULT 'custom'"),
                     ("llm_quota", "INTEGER DEFAULT 0"),
                     ("llm_used", "INTEGER DEFAULT 0"),
                     ("llm_period", "TEXT DEFAULT ''")):
        if col not in have:
            conn.execute(f"ALTER TABLE cards ADD COLUMN {col} {ddl}")
    # events 审计保留期(2026-11-03):90 天前的审计行清掉,防表无限膨胀。
    #   用途全部在 90 天内(多 IP 检测看 24h、每日额度看当天),足够。
    cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
    conn.commit()
    conn.close()


# ---- 多产品注册表(2026-10-31 晚):以后新增软件,在这里加一行即可,
#      发卡时指定 product,网页控制台/门户自动带出,不用改任何逻辑。
#      2026-11-02 加详情:features(功能点)/long(详细介绍)/dl(下载文件名,
#      非空且 /opt/license_server/downloads/ 里存在该文件时,详情页亮下载按钮)。
_PRODUCT_FILE_DIR = Path(__file__).resolve().parent / "downloads"
_PRODUCTS: dict[str, dict] = {
    "aikey": {
        "name": "AI 写作额度",
        "desc": "独立 AI 额度卡(不绑软件、不绑机器码)",
        "long": "给已有软件的用户单独补充 AI 写作额度:付款后得到一个 wpk_ "
                "开头的 key,填进程序目录 .env 的 LLM_KEY= 即可。不绑机器码、"
                "不占软件授权,软件卡到期/换机都不影响它。",
        "features": [
            "独立额度:与软件卡分开购买、分开管理,禁用其中一个不影响另一个",
            "即买即用:付款后自动发 wpk_ key,填入 .env 的 LLM_KEY= 后重启服务",
            "按自然月重置:每月额度自动刷新,不用手动续期",
        ],
    },
    "matrix": {
        "name": "自动发帖矩阵系统",
        "desc": "多平台内容发布与账号养护工具",
        "long": "面向内容运营者的多平台发布与账号养护一体化工具:把「采集素材、养护账号、定时发布、资源分发」整条流水线搬到自己电脑上,多账号矩阵化运营,降低手工操作成本。",
        "features": [
            "多平台发布:支持贴吧、微博、知乎、QQ频道等平台的发帖与内容分发",
            "账号养护:拟人化浏览/点赞/签到等养护动作,维持账号活跃度与权重",
            "资源分发:网盘链接自动转存换链,自有盘直发,链接失效自动补链",
            "内容随机化:模板+同义改写,降低重复内容被平台识别的风险",
            "多账号管理:账号池统一管理凭据、代理出口、领域与目标池",
            "全自动调度:采集/养护/发布按计划任务定时执行,挂机即运营",
            "数据看板:采集量、发布成功率、账号存活、盘链状态一目了然",
        ],
        "dl": "matrix-full.zip",
        # 2026-11-25 三包并行:完整版(自带运行时+浏览器,双击 exe 即用)为主;
        # 一键版(9MB,首启自下依赖)给流量紧张的;精简版文件保留但不再露出按钮
        # (老客户手里有旧链接,撤文件会 404)。文案由 label 字段给,不写死在模板。
        "dl1_label": "下载完整版(zip,解压即用 · 约520MB)",
        "dl2": "matrix-auto.zip",
        "dl2_label": "下载一键版(10MB,首启自动装依赖)",
        # 2026-11-26 加 PC 安装包:双击安装、自动建桌面图标,不用解压找 exe。
        "dl3": "matrix-setup.exe",
        "dl3_label": "下载 PC 安装包(exe,推荐 · 约520MB)",
    },
    "gzhzdfw": {
        "name": "公众号二创工作台",
        "desc": "公众号选题、洗稿与草稿投放工具",
        "long": "面向公众号运营者的选题-创作-投放工作台:从热文榜单里挖选题,借助 AI 做二创改写,成品一键推进公众号草稿箱,多号运营不出一台电脑。",
        "features": [
            "选题挖掘:按领域跟踪热文榜单,快速筛出值得做的选题",
            "二创改写:AI 辅助改写,保留信息量、规避原文重复",
            "草稿投放:成品直接投进公众号后台草稿箱,登录后台手动发即可",
            "多号管理:多个公众号轮换操作,各自的领域与风格独立配置",
        ],
        "dl": "gzhzdfw-2.2.2.zip",
    },
    "wanp": {
        "name": "QQ频道运营台",
        "desc": "QQ 频道自动发帖与每日运营工具",
        "long": "面向 QQ 频道主理人的自动化运营工具:定时把内容发进频道,多频道多账号矩阵化覆盖,每日运营动作自动跑,频道活跃度稳步做起来。",
        "features": [
            "自动发帖:按计划把内容定时发进指定频道,无需人工值守",
            "每日运营:日常互动动作按频次自动执行,维持频道活跃",
            "多频道矩阵:多频道、多账号统一管理,内容差异化分发",
            "内容随机化:同源内容多形态改写,降低刷屏感与风控风险",
        ],
        "dl": "QQ频道运营台.zip",
    },
    # 2026-11-02 新增：百度知道答题助手 v2（zhidao-answer-studio）。
    # 产品键必须与客户端 config.js 的 licenseProduct 一致，否则发卡时选不到这个产品、
    # 后台列表里也认不出这批卡的归属。
    "zhidao": {
        "name": "百度知道答题助手 v2",
        "desc": "题目采集、AI 生成回答与自动提交工具",
        "long": "面向知道答主的半自动答题工具:按关键词采集待答题目,AI 生成口语化回答,人工过目后自动提交,多账号轮换,答题量稳定上量。",
        "features": [
            "题目采集:按关键词/领域抓取待答题目,自动去重过滤",
            "AI 生成回答:口语化、带细节的回答初稿,不是干巴巴的模板文",
            "人工把关 + 自动提交:答案过目确认后自动提交,质量自己可控",
            "多账号轮换:多账号分摊答题量,单号压力小、更安全",
        ],
        "dl": "zhidao.zip",
        # 2026-11-03 加装安装版 exe(/dl/zhidao?ver=2):完整包 zip 与安装包双入口。
        "dl2": "zhidao-2.0.62-setup.exe",
    }
}

# ---- 响应签名(2026-10-31 加固) ------------------------------------
# activate/heartbeat 返回的 (卡密|机器码|到期时间) 用 Ed25519 私钥签名,
# 客户端内嵌公钥验签 —— 客户把 LICENSE_SERVER_URL 指到假服务器、或手改
# 本地缓存,都伪造不出有效签名。私钥放 license_server/.sign_key(首次
# 启动自动生成),★ 换机器部署要连它一起带走。
SIGN_KEY_PATH = Path(__file__).resolve().parent / ".sign_key"
_sk: Ed25519PrivateKey | None = None


def _sign_key() -> Ed25519PrivateKey:
    global _sk
    if _sk is None:
        if SIGN_KEY_PATH.exists():
            _sk = serialization.load_pem_private_key(
                SIGN_KEY_PATH.read_bytes(), password=None)
        else:
            _sk = Ed25519PrivateKey.generate()
            SIGN_KEY_PATH.write_bytes(_sk.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
    return _sk


def _sig(card_key: str, machine_code: str, expires_at: str) -> str:
    msg = f"{card_key}|{machine_code}|{expires_at}".encode()
    return _sign_key().sign(msg).hex()


def _sig4(card_key: str, machine_code: str, expires_at: str, ts: str) -> str:
    """签名把服务器时间戳也盖进去(2026-10-31 攻击者视角自查加固):
    客户端的"断网宽限期"从此以服务器签过名的时间为准 —— 缓存里的
    last_check 是明文可改的,攻击者改一行就能让宽限期永远用不完。"""
    msg = f"{card_key}|{machine_code}|{expires_at}|{ts}".encode()
    return _sign_key().sign(msg).hex()

_lock = threading.Lock()   # SQLite 多线程写,进程内串行化足够
_migrate()


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(_DDL_CARDS)
    # 买卡后滥用审计(2026-10-31):每一次激活/心跳/令牌/LLM 都留痕,
    # 管理端可回查「这张卡都从哪些 IP、干了什么」。
    conn.execute(_DDL_EVENTS)
    return conn


def _audit(conn, card_key: str, kind: str, ip: str, detail: str = "") -> None:
    """审计留痕(买卡后防线,2026-10-31)。连接已在事务里由调用方管理。"""
    conn.execute(
        "INSERT INTO events(ts, card_key, kind, ip, detail) VALUES(?,?,?,?,?)",
        (_now(), card_key, kind, ip, detail[:200]))


def _client_ip(request) -> str:
    """真实客户端 IP(Nginx 反代场景信 X-Forwarded-First 一跳)。"""
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "?"


def _flag_multi_ip(conn, card_key: str, ip: str) -> None:
    """★ 一卡多机检测:同卡 24h 内来自 ≥3 个不同 IP(整机/VM 克隆的
    典型特征 —— 机器码相同所以绑机校验全过,只有 IP 能暴露)自动标记,
    管理端 list 一眼看到,人工决定是否禁卡。
    2026-11-02:统计范围从单一 heartbeat 扩到 heartbeat/token/report ——
    令牌与回执同样带 IP,覆盖后 24h 内哪怕只发一轮也能暴露多 IP。
    ⚠️ 只标记不自动拒:国内 CGNAT 宽带一天换三四个出口 IP 很常见,
    自动拒会误伤好人;处置权留给管理员(禁卡/重置)。"""
    day_ago = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    # 当前事件的审计行已先插入(同一事务),这里直接数到的就含本机
    n = conn.execute(
        "SELECT COUNT(DISTINCT ip) AS n FROM events"
        " WHERE card_key=? AND kind IN ('heartbeat','token','report')"
        " AND ts>?",
        (card_key, day_ago)).fetchone()["n"]
    if n >= 3:
        conn.execute("UPDATE cards SET flag=? WHERE key=?",
                     (f"24h内{n}个IP(疑似一卡多机)", card_key))


# ---- 每卡速率限制(2026-10-31,买卡后防线) --------------------------
# 进程内滑动窗口,单机部署够用;上 VPS 多进程部署时换 Redis 即可。
# llm 30/min:正常仿写一轮也就几次,刷接口的当场 429,保住上游 key。
# action_token 60/min:发帖节奏远低于此,只有脚本滥用才碰得到。
_RATE: dict[str, list[float]] = {}

# ---- 客户端完整性白名单(2026-11-03) --------------------------------
# integrity/<product>.txt:一行一个 sha256(支持 # 注释),随发版追加
# (旧版本行保留 = 老用户可继续用)。文件不存在/为空 = 该产品不启用校验。
_INTEGRITY_DIR = Path(__file__).resolve().parent / "integrity"


def _integrity_allow(product: str) -> set[str]:
    f = _INTEGRITY_DIR / f"{(product or '').strip()}.txt"
    if not f.is_file():
        return set()
    try:
        return {ln.strip().lower() for ln in f.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.strip().startswith("#")}
    except Exception:
        return set()

# ★ 云端判定额度(2026-11-02;11-03 上调):publisher 二道闸升级后每条帖也
#   要令牌（缓存 15 分钟内复用），正常用量约 16-24 枚/天 —— 60 已是 2.5 倍
#   余量；就算哪天冒出绕过绑机的新花样，单卡一天也刷不出规模。
TOKEN_DAILY_LIMIT = 60
# 当日发布回执量上限:正常 ≈ 足迹预算(15)×冗余,60 以下都算正常节奏。
REPORT_DAILY_LIMIT = 60


def _rate_ok(key: str, limit: int, window: int = 60) -> bool:
    now = time.time()
    lst = [t for t in _RATE.get(key, []) if now - t < window]
    if len(lst) >= limit:
        _RATE[key] = lst
        return False
    lst.append(now)
    _RATE[key] = lst
    return True



_CAND_DAILY: dict[tuple[str, str], int] = {}


def _cand_daily_left(card_key: str) -> int:
    """该卡今天还剩多少候选额度；返回 -1 表示不限量。

    2026-11-04 修正：旧实现按请求的 `limit` 预扣，决策页每次请求 50、
    日额度 200 —— 刷新 4 次就耗尽，而实际可能一条候选都没拿到。
    现在先查余额、真正取到候选后再按 `len(items)` 记账（`_cand_daily_add`）。
    """
    try:
        limit = int(os.environ.get("CANDIDATE_DAILY_LIMIT", "5000"))
    except ValueError:
        limit = 5000
    if limit <= 0:
        return -1
    day = _now()[:10]
    with _lock:
        used = _CAND_DAILY.get((card_key, day), 0)
    return max(0, limit - used)


def _cand_daily_add(card_key: str, n: int) -> None:
    """按实际返回条数记账。"""
    if n <= 0:
        return
    day = _now()[:10]
    key = (card_key, day)
    with _lock:
        _CAND_DAILY[key] = _CAND_DAILY.get(key, 0) + n
        if len(_CAND_DAILY) > 5000:
            for k in [k for k in _CAND_DAILY if k[1] != day][:1000]:
                _CAND_DAILY.pop(k, None)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _require_admin(x_admin_key: str, ip: str = "") -> None:
    want = os.environ.get("LICENSE_ADMIN_KEY", "")
    if ip and not _rate_ok(f"adm:{ip}", 30):
        raise HTTPException(429, "请求过于频繁")   # 管理接口防暴力试 key
    if not want or not secrets.compare_digest(x_admin_key or "", want):
        raise HTTPException(403, "管理密钥缺失或不匹配")


# openapi/docs 全关:不把接口结构泄露给探测者
app = FastAPI(title="License Server", docs_url=None, redoc_url=None,
              openapi_url=None)


@app.middleware("http")
async def _sec_headers(request: Request, call_next):
    """安全响应头(网页控制台上线的同场加固)。"""
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


class IssueIn(BaseModel):
    n: int = 1
    duration_days: int = 30
    note: str = ""
    product: str = "matrix"        # 多产品:发卡时指定所属软件
    #: 固定到期日(如 2027-12-31):填了它 duration_days 被忽略,
    #: 卡片到期时间 = 这个日期(从激活日起算的天数模式则不填)。
    fixed_expires: str = ""
    #: 套餐(monthly/quarterly/yearly):填了它,时长与该产品的 AI 额度都按
    #: 套餐走,duration_days 被忽略;留空 = 自定义时长、不限额。
    plan: str = ""


class CardIn(BaseModel):
    card_key: str


class ApiKeyIssueIn(BaseModel):
    n: int = 1
    quota: int = 0              # 每月 token 上限,0=不限额
    days: int = 0               # 有效天数,0=长期有效
    note: str = ""


class ApiKeyIn(BaseModel):
    key: str


class ActivateIn(BaseModel):
    card_key: str
    machine_code: str
    #: 客户端声明的产品。留空 = 老客户端，不校验（见 _product_ok）。
    product: str = ""


class ActionIn(BaseModel):
    card_key: str
    machine_code: str
    action: str = "publish"
    product: str = ""
    client_version: str = ""
    #: 客户端完整性指纹(frozen 版 exe 的 sha256;源码运行/旧客户端为空)。
    client_integrity: str = ""


class ReportIn(BaseModel):
    """发帖回执(2026-11-02):客户端每轮发布后上报实际发出条数,服务器
    记账 + 当日异常量自动打标。客户端 fire-and-forget,不依赖响应。"""
    card_key: str
    machine_code: str
    ok_count: int = 0
    product: str = ""


def _product_ok(row, want: str) -> bool:
    """这张卡是不是这个软件的产品。

    ⚠️ 别删（2026-11-02 攻防实测）：
      `cards` 表里一直有 `product` 列，`/issue` 也老老实实记了，
      但 `/activate`、`/heartbeat`、`/action_token` **一次都没查过它** ——
      实测拿一张 `product=matrix` 的卡去调 `/activate`（body 里故意带
      `product=zhidao`）能正常激活，还返回了合法签名。
      也就是说：买任何别的软件的卡，都能白用这个软件。
    只想"当卡和请求都声明了产品时才拦"：老客户端不发 product 就不受影响。
    """
    have = str((row["product"] if "product" in row.keys() else "") or "").strip()
    want = str(want or "").strip()
    if not have or not want:
        return True
    return have == want


def _issue_cards(product: str, n: int, days: int, note: str,
                 fixed_expires: str = "", plan: str = "",
                 llm_quota: int = 0) -> list[str]:
    """发卡核心(CLI /admin/issue 与自助购买共用)。
    fixed_expires 非空 = 固定到期日模式(到期时间写死,不随激活日变)。
    llm_quota > 0 = 这张卡每月送 N 个 LLM token(矩阵套餐用法)。"""
    n = max(1, min(int(n), 200))
    days = max(1, min(int(days), 3650))
    out = []
    with _lock, _db() as conn:
        for _ in range(n):
            key = secrets.token_hex(10)          # 20 位十六进制,足够长也好抄
            conn.execute(
                "INSERT INTO cards(key, note, duration_days, status, product,"
                " fixed_expires, plan, llm_quota)"
                " VALUES(?,?,?,'unused',?,?,?,?)",
                (key, (note or "")[:120], days, product, fixed_expires,
                 plan or "custom", max(0, int(llm_quota))))
            out.append(key)
    return out


def _issue_api_keys(n: int, quota: int, days: int, note: str) -> tuple[list[str], str]:
    """签发独立 AI key。days=0 表示不过期;quota=0 表示本月不限额。

    ★ 与 `_issue_cards` 不共用:key 不绑机器码、不占软件授权,只记 AI 额度。
    """
    n = max(1, min(int(n), 200))
    quota = max(0, int(quota))
    days = max(0, min(int(days), 3650))
    exp = ""
    if days:
        exp = (datetime.strptime(_now(), "%Y-%m-%d %H:%M:%S")
               + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    out: list[str] = []
    with _lock, _db() as conn:
        for _ in range(n):
            key = "wpk_" + secrets.token_urlsafe(18)
            conn.execute(
                "INSERT INTO api_keys(key,note,status,quota,used,period,"
                "expires_at,created_at) VALUES(?,?,'active',?,0,'',?,?)",
                (key, (note or "")[:120], quota, exp, _now()))
            out.append(key)
    return out, exp


def _norm_fixed(date_str: str) -> str | None:
    """把用户输入的到期日规范化为 '%Y-%m-%d 23:59:59';非法返回 None。"""
    date_str = (date_str or "").strip()
    if not date_str:
        return ""
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None
    return d.strftime("%Y-%m-%d") + " 23:59:59"


@app.post("/admin/issue")
def issue(payload: IssueIn, x_admin_key: str = Header(default="")):
    """批量发卡。返回生成的卡密明文(**只此一次**,库里有但别再展示)。"""
    _require_admin(x_admin_key)
    if payload.product not in _PRODUCTS:
        raise HTTPException(400, f"未知产品:可用 {sorted(_PRODUCTS)}")
    fixed = _norm_fixed(payload.fixed_expires)
    if fixed is None:
        raise HTTPException(400, "fixed_expires 格式应为 YYYY-MM-DD")
    plan = (payload.plan or "").strip().lower()
    days, quota = payload.duration_days, 0
    if plan and plan != "custom":
        p = _plans_for(payload.product).get(plan)
        if not p:
            raise HTTPException(
                400, f"未知套餐:{payload.product} 可用 "
                     f"{sorted(_plans_for(payload.product))}")
        days, quota = int(p["days"]), int(p.get("tokens", 0))
    keys = _issue_cards(payload.product, payload.n, days,
                        payload.note, fixed, plan, quota)
    return {"issued": len(keys), "product": payload.product,
            "plan": plan or "custom", "days": days,
            "llm_quota": quota, "keys": keys}


# ---- 独立 AI key 管理(2026-12-03) ------------------------------------
# 与软件卡完全分开:给"只买 AI 额度"的客户发 wpk_ 开头的 key。
# 管理接口沿用同一个 .admin_key,不引入第二套管理员凭据。
@app.post("/admin/key/issue")
def issue_api_key(payload: ApiKeyIssueIn,
                  x_admin_key: str = Header(default="")):
    _require_admin(x_admin_key)
    keys, exp = _issue_api_keys(payload.n, payload.quota,
                                payload.days, payload.note)
    return {"issued": len(keys), "keys": keys,
            "quota": max(0, int(payload.quota)),
            "expires_at": exp}


@app.get("/admin/key/list")
def list_api_keys(x_admin_key: str = Header(default="")):
    _require_admin(x_admin_key)
    with _db() as conn:
        rows = conn.execute(
            "SELECT key,note,status,quota,used,period,expires_at,created_at"
            " FROM api_keys ORDER BY created_at DESC, key").fetchall()
    return {"keys": [dict(r) for r in rows]}


@app.post("/admin/key/revoke")
def revoke_api_key(payload: ApiKeyIn,
                   x_admin_key: str = Header(default="")):
    _require_admin(x_admin_key)
    with _lock, _db() as conn:
        cur = conn.execute(
            "UPDATE api_keys SET status='revoked' WHERE key=?", (payload.key,))
    return {"revoked": cur.rowcount > 0}


@app.get("/admin/list")
def list_cards(request: Request, x_admin_key: str = Header(default="")):
    _require_admin(x_admin_key, _client_ip(request))
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT key, note, duration_days, status, machine_code,"
            " activated_at, expires_at, last_heartbeat_at,"
            " last_ip, reset_count, flag, product, plan, llm_quota,"
            " llm_used, llm_period FROM cards"
            " ORDER BY rowid DESC LIMIT 500")]
    return {"cards": rows}


@app.get("/admin/orders")
def list_orders(product: str = "", status: str = "", limit: int = 200,
                x_admin_key: str = Header(default="")):
    """订单对账(2026-11-20):一套商户号收了多个产品,必须能按产品拆开看。

    同 `list_cards` 一样只读,不触发任何结算动作 —— 结算只发生在
    `/pay/notify` 和 `/pay/order/{no}` 的主动查单里。
    """
    _require_admin(x_admin_key)
    limit = max(1, min(int(limit), 1000))
    where, args = [], []
    if product:
        where.append("product=?")
        args.append(product)
    if status:
        where.append("status=?")
        args.append(status)
    sql = ("SELECT order_no, product, plan, money, status, card_key,"
           " machine_code, trade_no, created_at, paid_at, client_ip"
           " FROM orders")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY rowid DESC LIMIT ?"
    args.append(limit)
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(sql, args)]
        #: 汇总必须**跟着筛选条件走**。第一版这里写成了全局汇总,结果
        #: `?product=matrix` 只回 1 行订单、旁边却挂着"gzhzdfw 收了 4 单" ——
        #: 对账时最怕这种"同一屏里两个口径"。
        w2 = (" WHERE " + " AND ".join(where)) if where else ""
        sg: dict[str, dict] = {}
        for r in conn.execute(
                "SELECT product, status, COUNT(*) n,"
                " COALESCE(SUM(CAST(money AS REAL)),0) amt"
                " FROM orders" + w2 + " GROUP BY product, status", args[:-1]):
            d = sg.setdefault(r["product"], {"product": r["product"],
                                             "paid": 0, "pending": 0,
                                             "expired": 0,
                                             "paid_amount": 0.0})
            d[r["status"]] = r["n"]
            if r["status"] == "paid":
                d["paid_amount"] = round(float(r["amt"]), 2)
        #: 全局按产品(不受筛选影响) —— 这一套商户号收了几个产品,得能一屏看全
        allp: dict[str, dict] = {}
        for r in conn.execute(
                "SELECT product, status, COUNT(*) n,"
                " COALESCE(SUM(CAST(money AS REAL)),0) amt"
                " FROM orders GROUP BY product, status"):
            d = allp.setdefault(r["product"], {"product": r["product"],
                                               "paid": 0, "pending": 0,
                                               "expired": 0,
                                               "paid_amount": 0.0})
            d[r["status"]] = r["n"]
            if r["status"] == "paid":
                d["paid_amount"] = round(float(r["amt"]), 2)
    return {"orders": rows, "summary": list(sg.values()),
            "filter": {"product": product or "全部",
                       "status": status or "全部"},
            "all_products": list(allp.values())}


@app.get("/pay/plans")
def pay_plans(product: str = "gzhzdfw"):
    """公开套餐表(2026-11-20):客户端购买页从这里渲染,价格只有一处定义。

    以前客户端要买卡只能跳网页,价格写死在两个地方(产品页 HTML + 发卡工具),
    改价必有一边漏。走这个接口后,前端不存价格,只存 plan 代码。
    不返回任何密钥字段,可以匿名访问。
    """
    conf = _pay_conf()
    plans = [{"plan": code, "name": p["name"], "money": p["money"],
              "days": int(p.get("days", 0)),
              "tokens": int(p.get("tokens", 0))}
             for code, p in _plans_for(product).items()]
    return {"product": product, "plans": plans,
            "pay_ready": bool(conf.get("ok")),
            "pay_type": ["alipay", "wxpay"]}


@app.get("/admin/events")
def list_events(card: str = "", limit: int = 200,
                x_admin_key: str = Header(default="")):
    """审计回查:某张卡(或全部)最近的激活/心跳/令牌/LLM 记录。"""
    _require_admin(x_admin_key)
    limit = max(1, min(limit, 1000))
    with _db() as conn:
        if card:
            rows = [dict(r) for r in conn.execute(
                "SELECT ts, card_key, kind, ip, detail FROM events"
                " WHERE card_key=? ORDER BY id DESC LIMIT ?",
                (card, limit))]
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT ts, card_key, kind, ip, detail FROM events"
                " ORDER BY id DESC LIMIT ?", (limit,))]
    return {"events": rows}


@app.post("/admin/revoke")
def revoke(payload: CardIn, request: Request,
           x_admin_key: str = Header(default="")):
    """远程禁用:客户端下一次心跳(≤1h)就会退出。"""
    _require_admin(x_admin_key, _client_ip(request))
    with _lock, _db() as conn:
        cur = conn.execute("UPDATE cards SET status='revoked' WHERE key=?",
                           (payload.card_key,))
        if cur.rowcount == 0:
            raise HTTPException(404, "卡密不存在")
    return {"revoked": payload.card_key}


class ResetIn(BaseModel):
    card_key: str
    #: 换机是买卡后最常见的滥用口("帮朋友激活一下"),限 5 次;
    #: 超过要显式 force,并在管理端看得见。
    force: bool = False


def _freeze_expiry(conn, card_key: str, row) -> None:
    """换绑/重置时把「当前到期时间」冻结成固定到期日。

    ⚠️ 别删（2026-11-02 攻防实测）：
      原来这两处只清 `expires_at`，而 /activate 在 unused 状态下按
      「现在 + duration_days」重算 —— 实测一张只剩 8 小时的卡，换绑后立刻
      变回满额 1 天；一张 30 天卡靠 5 次自助换绑可以白用成 180 天。
      换绑的业务含义是「换一台电脑」，不是「再送一个周期」。
    冻结后 /activate 的 fixed 分支优先用它，换机不换时间；
    已经过期的卡冻结成过去时间，换绑也复活不了。
    """
    if "fixed_expires" not in row.keys():
        return
    exp = str(row["expires_at"] or "").strip()
    if not exp:
        return
    old_fixed = str(row["fixed_expires"] or "").strip()
    final = min(old_fixed, exp) if old_fixed else exp
    conn.execute("UPDATE cards SET fixed_expires=? WHERE key=?", (final, card_key))


def _do_reset(card_key: str, force: bool, ip: str, kind: str):
    """解绑核心(CLI /admin/reset 与网页后台共用)。
    返回 (状态, 信息):True=成功(信息为新次数);False=被拒(信息为原因);None=卡不存在。"""
    with _lock, _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (card_key,)).fetchone()
        if row is None:
            return None, "卡密不存在"
        n = int(row["reset_count"] or 0)
        if n >= 5 and not force:
            return False, (f"该卡已重置 {n} 次,疑似一卡多人用;"
                           "确认无误请勾选「强制执行」再试")
        _freeze_expiry(conn, card_key, row)
        conn.execute(
            "UPDATE cards SET status='unused', machine_code='',"
            " activated_at='', expires_at='', reset_count=? WHERE key=?",
            (n + 1, card_key))
        _audit(conn, card_key, kind, ip, f"第{n + 1}次重置")
        return True, n + 1


@app.post("/admin/reset")
def reset(payload: ResetIn, request: Request,
          x_admin_key: str = Header(default="")):
    """解绑机器(客户换电脑时用):状态退回 unused,可重新激活。"""
    _require_admin(x_admin_key)
    ip = _client_ip(request)
    ok, info = _do_reset(payload.card_key, payload.force, ip, "admin_reset")
    if ok is None:
        raise HTTPException(404, info)
    if ok is False:
        raise HTTPException(403, info)
    return {"reset": payload.card_key, "reset_count": info}


# ---- 自助购买(2026-11-09): dulupay 嘟噜支付 OpenAPI(V2, RSA)自动发卡 ----
# 流程: 客户端选档 → /pay/order 调平台统一下单(method=jump)→ 用户付款 →
#       平台 GET /pay/notify 回调 → 验签/金额/幂等 → 自动发卡 →
#       客户端轮询 /pay/order/{no} 取卡密(回调丢失时主动查单兜底)→
#       走现有 /activate 激活(含顺延)。
# 协议(https://www.dulupay.com/doc.html): 表单提交/JSON 返回,
#   签名 SHA256WithRSA —— 商户私钥签请求, 平台公钥验响应与回调。
# 配置: /opt/license_server/.pay_config(600, KEY=VALUE)或环境变量:
#   EPAY_PID / EPAY_GATEWAY / EPAY_PRIVATE_KEY(单行base64 body) /
#   EPAY_PLATFORM_PUBLIC_KEY(单行base64 body) —— 实时读取, 改完即生效。
_PAY_FILE = Path(__file__).resolve().parent / ".pay_config"
#: ★ 套餐按**产品**分组(2026-11-19):公众号二创工作台维持 19.9/49.9/169;
#: 矩阵系统改成"卡密自带 AI 额度"定价 9.9/26.9/89 —— tokens = 每月上限,
#: 实测一篇稿 ≈930 tok,100 万 = 约 1000 篇/月(打满 330 篇的 3 倍余量)。
#: 没登记的产品回落 gzhzdfw 那套价,老客户端不改也能照常下单。
_PLANS: dict[str, dict] = {
    "gzhzdfw": {
        "monthly":   {"name": "月卡", "money": "19.90",  "days": 30},
        "quarterly": {"name": "季卡", "money": "49.90",  "days": 90},
        "yearly":    {"name": "年卡", "money": "169.00", "days": 365},
    },
    "matrix": {
        "monthly":   {"name": "月卡", "money": "9.90",  "days": 30,
                      "tokens": 1_000_000},
        "quarterly": {"name": "季卡", "money": "26.90", "days": 90,
                      "tokens": 1_000_000},
        "yearly":    {"name": "年卡", "money": "89.00", "days": 365,
                      "tokens": 1_000_000},
    },
    # ★ 独立 AI 额度(2026-12-03):同样三档价,但结算发 wpk_ key 不发软件卡。
    "aikey": {
        "monthly":   {"name": "AI 月卡", "money": "9.90",  "days": 30,
                      "tokens": 1_000_000},
        "quarterly": {"name": "AI 季卡", "money": "26.90", "days": 90,
                      "tokens": 1_000_000},
        "yearly":    {"name": "AI 年卡", "money": "89.00", "days": 365,
                      "tokens": 1_000_000},
    },
}
_DEFAULT_PLAN_PRODUCT = "gzhzdfw"


def _plans_for(product: str) -> dict[str, dict]:
    """某产品的套餐表;未登记的走默认(不因缺配置把下单打 400)。"""
    return _PLANS.get(product) or _PLANS[_DEFAULT_PLAN_PRODUCT]
_ORDER_TTL_MIN = 120            # pending 订单有效期(分钟), 超时惰性置 expired
_PUBLIC_BASE = os.environ.get("PAY_PUBLIC_BASE", "")   # 回调基址, 缺省用网关域名
_QUERY_THROTTLE: dict[str, float] = {}   # order_no → 上次主动查单时刻(防刷)

import textwrap as _textwrap
from cryptography.hazmat.primitives import hashes as _hashes
from cryptography.hazmat.primitives import serialization as _serial
from cryptography.hazmat.primitives.asymmetric import padding as _padding


class PayOrderIn(BaseModel):
    plan: str
    machine_code: str = ""
    product: str = "gzhzdfw"
    pay_type: str = "alipay"        # alipay / wxpay


def _pem(body: str, kind: str) -> bytes:
    """单行 base64 body → PEM 文本(私钥/公钥在 .pay_config 里不存换行)。"""
    tag = ("PRIVATE KEY" if kind == "priv" else "PUBLIC KEY")
    wrapped = "\n".join(_textwrap.wrap(body, 64))
    return (f"-----BEGIN {tag}-----\n{wrapped}\n-----END {tag}-----").encode()


_PAY_CONF_CACHE: dict = {}


def _pay_conf() -> dict:
    """OpenAPI 凭据: 环境变量优先, 其次 .pay_config。按文件 mtime 缓存密钥对象。

    conf 字段: pid(兼容接口用户ID, 保留)、user_no(OpenAPI 用户号)、
    key_id(商户密钥编号)、plat_kid(平台密钥编号)、plat_kid_derived(平台
    公钥 DER 摘要前32位hex)、plat_kid_match(配置值与推导值是否一致)、
    priv / pub(密钥对象)、gw(基础地址 https://api.dulupay.com)、ok。

    平台密钥编号以商户后台 OpenAPI 页面展示的「平台密钥编号」为准
    (EPAY_PLATFORM_KEY_ID); 未配置时才回退到公钥 DER 摘要推导。两者不一致
    只记日志不出错 —— 后台的编号规则可能调整, 以平台下发的值为准。
    """
    import hashlib as _sha
    try:
        mtime = _PAY_FILE.stat().st_mtime
    except OSError:
        mtime = 0.0
    if _PAY_CONF_CACHE.get("_mtime") == mtime and _PAY_CONF_CACHE.get("ok") is not None:
        return _PAY_CONF_CACHE
    raw: dict[str, str] = {}
    try:
        for line in _PAY_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            raw.setdefault(k.strip(), v.strip())
    except OSError:
        pass
    plat_kid_cfg = (os.getenv("EPAY_PLATFORM_KEY_ID")
                    or raw.get("EPAY_PLATFORM_KEY_ID", "")).strip().lower()
    conf: dict = {
        "pid": os.getenv("EPAY_PID") or raw.get("EPAY_PID", ""),
        "user_no": os.getenv("EPAY_USER_NO") or raw.get("EPAY_USER_NO", ""),
        "key_id": os.getenv("EPAY_KEY_ID") or raw.get("EPAY_KEY_ID", ""),
        "gw": (os.getenv("EPAY_GATEWAY")
               or raw.get("EPAY_GATEWAY", "https://api.dulupay.com")).rstrip("/"),
        "priv": None, "pub": None,
        "plat_kid": plat_kid_cfg,          # 后台下发值优先
        "plat_kid_src": "config" if plat_kid_cfg else "derived",
        "plat_kid_derived": "",            # 公钥推导值(校验/兜底)
        "plat_kid_match": None,
        "ok": False,
    }
    priv_b64 = os.getenv("EPAY_PRIVATE_KEY") or raw.get("EPAY_PRIVATE_KEY", "")
    pub_b64 = (os.getenv("EPAY_PLATFORM_PUBLIC_KEY")
               or raw.get("EPAY_PLATFORM_PUBLIC_KEY", ""))
    try:
        if priv_b64:
            conf["priv"] = _serial.load_pem_private_key(
                _pem(priv_b64, "priv"), password=None)
        if pub_b64:
            conf["pub"] = _serial.load_pem_public_key(_pem(pub_b64, "pub"))
            der = conf["pub"].public_bytes(
                _serial.Encoding.DER, _serial.PublicFormat.SubjectPublicKeyInfo)
            conf["plat_kid_derived"] = _sha.sha256(der).hexdigest()[:32]
            if not conf["plat_kid"]:
                conf["plat_kid"] = conf["plat_kid_derived"]
            conf["plat_kid_match"] = (conf["plat_kid"]
                                      == conf["plat_kid_derived"])
    except Exception as e:  # noqa: BLE001
        _log_pay("conf_key_error", str(e))
    if conf["plat_kid_match"] is False:
        _log_pay("plat_kid_mismatch",
                 f"config={conf['plat_kid']} derived={conf['plat_kid_derived']}")
    conf["ok"] = bool(conf["user_no"] and conf["key_id"] and conf["gw"]
                      and conf["priv"] and conf["pub"])
    conf["_mtime"] = mtime
    _PAY_CONF_CACHE.clear()
    _PAY_CONF_CACHE.update(conf)
    return conf


def _openapi_headers(conf: dict, method: str, path: str,
                     body_bytes: bytes) -> dict:
    """构造 OpenAPI 认证头: 身份/时间戳/随机串/签名全部在 HTTP 头。

    请求签名串(每行 LF, 末行之后也有 LF):
      DULUPAY-REQUEST-V1 / POST / 原始路径 / 用户号 / 商户密钥编号 /
      时间戳 / 随机串 / 原始正文 SHA256 摘要(小写 hex)
    """
    import base64
    import hashlib as _sha
    ts = str(int(time.time()))
    nonce = secrets.token_hex(16)
    digest = _sha.sha256(body_bytes).hexdigest()
    lines = ["DULUPAY-REQUEST-V1", method, path, conf["user_no"],
             conf["key_id"], ts, nonce, digest, ""]
    sign_str = "\n".join(lines)
    sig = base64.b64encode(conf["priv"].sign(
        sign_str.encode("utf-8"), _padding.PKCS1v15(), _hashes.SHA256())).decode()
    return {
        "Content-Type": "application/json; charset=UTF-8",
        "DuluPay-User-No": conf["user_no"],
        "DuluPay-Key-Id": conf["key_id"],
        "DuluPay-Timestamp": ts,
        "DuluPay-Nonce": nonce,
        "DuluPay-Signature": sig,
    }


def _openapi_verify_response(conf: dict, status_code: int, path: str,
                             req_nonce: str, resp_headers, body_bytes: bytes) -> bool:
    """响应验签(DULUPAY-RESPONSE-V1)。头缺失或验签失败返回 False。

    协议: 初始化/格式错误/签名服务故障时响应可能没有有效签名, 按协议失败
    处理, 不能据此认定支付失败 —— 调用方应让客户端重试或走查单兜底。
    """
    import base64
    import hashlib as _sha
    uh = {k.lower(): v for k, v in resp_headers.items()}
    try:
        ts = uh["dulupay-timestamp"]
        nonce = uh["dulupay-nonce"]
        sig = uh["dulupay-signature"]
        user_no = uh["dulupay-user-no"]
        kid = uh["dulupay-key-id"]
        req_nonce_echo = uh["dulupay-request-nonce"]
    except KeyError:
        return False
    digest = _sha.sha256(body_bytes).hexdigest()
    lines = ["DULUPAY-RESPONSE-V1", str(status_code), path, user_no,
             req_nonce_echo, kid, ts, nonce, digest, ""]
    sign_str = "\n".join(lines)
    try:
        conf["pub"].verify(base64.b64decode(sig), sign_str.encode("utf-8"),
                           _padding.PKCS1v15(), _hashes.SHA256())
        return True
    except Exception:  # noqa: BLE001
        return False


def _openapi_verify_notify(conf: dict, headers, body_bytes: bytes) -> tuple[bool, str]:
    """通知验签(DULUPAY-NOTIFY-V1)。返回 (是否通过, 平台订单号)。

    通知头以 DuluPay-Trade-No 绑定平台订单号, 其余头名与响应相同。
    """
    import base64
    import hashlib as _sha
    uh = {k.lower(): v for k, v in headers.items()}
    try:
        trade_no = uh["dulupay-trade-no"]
        ts = uh["dulupay-timestamp"]
        nonce = uh["dulupay-nonce"]
        sig = uh["dulupay-signature"]
        user_no = uh["dulupay-user-no"]
        kid = uh["dulupay-key-id"]
    except KeyError:
        return False, ""
    digest = _sha.sha256(body_bytes).hexdigest()
    lines = ["DULUPAY-NOTIFY-V1", user_no, trade_no, kid, ts, nonce, digest, ""]
    sign_str = "\n".join(lines)
    try:
        conf["pub"].verify(base64.b64decode(sig), sign_str.encode("utf-8"),
                           _padding.PKCS1v15(), _hashes.SHA256())
        return True, trade_no
    except Exception:  # noqa: BLE001
        return False, trade_no


def _openapi_post(path: str, body_obj: dict) -> dict:
    """OpenAPI 调用: JSON 正文 + 认证头 → 响应验签 → 返回解析后的 JSON。

    协议: HTTPS POST; 精确接口路径不含查询串或尾斜杠; 响应验签失败按协议
    失败处理(抛 502, 客户端重试或走查单兜底), 不据此认定支付失败。
    """
    import urllib.request
    body_bytes = json.dumps(body_obj, ensure_ascii=False,
                            separators=(",", ":")).encode("utf-8")
    conf = _pay_conf()
    headers = _openapi_headers(conf, "POST", path, body_bytes)
    req = urllib.request.Request(conf["gw"] + path, data=body_bytes,
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        status_code = r.status
        resp_headers = dict(r.headers)     # 固化头对象(关闭连接后仍可用)
    if status_code != 200:
        # 错误响应按协议可能无有效签名: 放行给调用方看 msg(业务错误),
        # 资金状态一律以通知/查单为准, 错误响应本身不携带支付结果。
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            raise HTTPException(502, f"支付平台异常响应 HTTP {status_code}")
    ok = _openapi_verify_response(conf, status_code, path,
                                  headers["DuluPay-Nonce"], resp_headers, raw)
    if not ok:
        _log_pay("api_bad_sign", path)
        raise HTTPException(502, "支付平台响应验签失败")
    return json.loads(raw.decode("utf-8"))


@app.get("/plans")
def plans() -> dict:
    """套餐列表(公开)。enabled=false 表示支付通道未配置, 前端显示联系作者。"""
    conf = _pay_conf()
    return {
        "enabled": bool(conf["ok"]),
        "product": "gzhzdfw",
        "contact": "QQ 2391957313",
        "plans": [{"plan": k, "name": v["name"], "money": v["money"],
                   "days": v["days"]} for k, v in _PLANS.items()],
    }


@app.get("/pay/health")
def pay_health(x_admin_key: str = Header(default="")):
    """支付配置自检(仅管理端): 与商户后台的 OpenAPI 凭据逐项比对。

    回显非敏感标识(用户号/商户密钥编号/平台密钥编号), 私钥与平台公钥不回显。
    `plat_kid_match=false` 表示 `.pay_config` 里的平台密钥编号与公钥 DER
    摘要推导值不一致 —— 实际出报以配置值为准, 这里只做提示。
    """
    _require_admin(x_admin_key)
    conf = _pay_conf()
    return {
        "ok": bool(conf["ok"]),
        "gateway": conf["gw"],
        "user_no": conf["user_no"],
        "key_id": conf["key_id"],
        "plat_kid": conf["plat_kid"],
        "plat_kid_src": conf["plat_kid_src"],
        "plat_kid_derived": conf["plat_kid_derived"],
        "plat_kid_match": conf["plat_kid_match"],
        "private_key_loaded": conf["priv"] is not None,
        "platform_key_loaded": conf["pub"] is not None,
    }


@app.post("/pay/order")
def pay_order(payload: PayOrderIn, request: Request):
    """创建订单: 调 OpenAPI 统一收银台, 返回收银台链接(浏览器打开)。"""
    plan = _plans_for(payload.product).get(payload.plan)
    if not plan:
        raise HTTPException(400, "未知套餐")
    conf = _pay_conf()
    if not conf["ok"]:
        raise HTTPException(503, "支付通道未配置, 请联系作者购买(QQ 2391957313)")
    ip = _client_ip(request)
    order_no = ("GZ" + datetime.now().strftime("%y%m%d%H%M%S")
                + secrets.token_hex(3).upper())
    base = _PUBLIC_BASE or "https://wanp.tian1she.xyz"   # 通知走主站域名(HTTPS 必须)
    prod_name = _PRODUCTS.get(payload.product, {}).get("name", "软件")
    body = {
        "out_trade_no": order_no,
        "amount": plan["money"],
        "subject": f"{prod_name} {plan['name']}",
        "notify_url": base + "/pay/notify",
        "client_ip": ip or "127.0.0.1",       # 付款人 IP(经本地后端透传即用户公网 IP)
        "attach": (payload.machine_code or "")[:80],
        "return_url": base + "/pay/return?order_no=" + order_no,
        "sitename": prod_name,
    }
    resp = _openapi_post("/openapi/v1/pay/cashier", body)
    if int(resp.get("code", -1)) != 0:
        _log_pay("create_fail", f"{order_no} {str(resp.get('msg', ''))[:120]}")
        raise HTTPException(502, f"支付平台下单失败: {resp.get('msg', '未知错误')}")
    data = resp.get("data") or {}
    pay_url = str(data.get("cashier_url", ""))
    if not pay_url.startswith("http"):
        _log_pay("create_bad_url", f"{order_no} {pay_url[:120]}")
        raise HTTPException(502, "支付平台未返回收银台地址")
    with _lock, _db() as conn:
        conn.execute(
            "INSERT INTO orders(order_no, product, plan, money, machine_code,"
            " created_at, client_ip) VALUES(?,?,?,?,?,?,?)",
            (order_no, payload.product, payload.plan, plan["money"],
             (payload.machine_code or "")[:80], _now(), ip))
        conn.commit()
    return {"order_no": order_no, "pay_url": pay_url,
            "money": plan["money"], "name": plan["name"]}


@app.post("/pay/notify")
async def pay_notify(request: Request):
    """OpenAPI 支付成功通知(JSON POST): 验签 → 核对 → 结算发卡。应答 success。

    验签串: DULUPAY-NOTIFY-V1 / 用户号 / 平台订单号 / 平台密钥编号 /
            通知时间戳 / 通知随机串 / 原始正文SHA256摘要 (每行 LF, 含末行 LF)。
    验签后核对: event=payment.success、user_no、out_trade_no 本地存在、
    amount 与本地订单一致; 结算幂等由 _settle_order 的原子占位保证。
    """
    raw = await request.body()
    conf = _pay_conf()
    if not conf["ok"]:
        return PlainTextResponse("pay not configured")
    ok, header_trade_no = _openapi_verify_notify(conf, request.headers, raw)
    if not ok:
        _log_pay("notify_bad_sign", header_trade_no or "?")
        return PlainTextResponse("sign error")
    try:
        event = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return PlainTextResponse("bad json")
    if str(event.get("event", "")) != "payment.success":
        return PlainTextResponse("ignore")
    if str(event.get("user_no", "")) != conf["user_no"]:
        _log_pay("notify_bad_user", str(event.get("out_trade_no", "")))
        return PlainTextResponse("user mismatch")
    trade_no = str(event.get("trade_no", ""))
    if trade_no and header_trade_no and trade_no != header_trade_no:
        return PlainTextResponse("trade mismatch")
    result = _settle_order(str(event.get("out_trade_no", "")),
                           trade_no, str(event.get("amount", "")))
    if result == "ok":
        return PlainTextResponse("success")
    if result == "retry":
        return PlainTextResponse("issue failed, retry")
    return PlainTextResponse(result)      # mismatch / expired / skip


def _settle_order(order_no: str, trade_no: str = "", money: str = "") -> str:
    """结算订单: 金额校验 → 幂等占位(pending→paid) → 锁外发卡 → 回填。

    返回 ok(已发货或早已发货) / skip(订单不存在) / mismatch(金额不符) /
    expired(超时不再发货) / retry(发卡失败已回退, 让调用方重试)。

    ★ 并发安全: 原子 UPDATE 抢占, 抢不到=已被处理(回调与查单兜底并发到达
      也只发一次卡)。发卡在锁外 —— _issue_cards 内部持 _lock, 外层再持会
      死锁; 发卡失败回退 pending 让平台重试或下一轮查单兜底。
    """
    with _lock, _db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_no=?",
                           (order_no,)).fetchone()
        if row is None:
            return "skip"
        if row["status"] == "paid":
            return "ok"                                   # 幂等: 已处理
        if money:
            try:
                if abs(float(money) - float(row["money"])) > 0.001:
                    _log_pay("bad_money", f"{order_no} {money}≠{row['money']}")
                    return "mismatch"
            except ValueError:
                return "mismatch"
        # 惰性过期: 超过 TTL 的 pending 订单不再自动发货(人工核实后手动发卡)
        if row["created_at"]:
            try:
                created = datetime.strptime(row["created_at"],
                                            "%Y-%m-%d %H:%M:%S")
                if datetime.now() - created > timedelta(minutes=_ORDER_TTL_MIN):
                    conn.execute("UPDATE orders SET status='expired'"
                                 " WHERE order_no=? AND status='pending'",
                                 (order_no,))
                    conn.commit()
                    return "expired"
            except ValueError:
                pass
        plan = _plans_for(str(row["product"])).get(row["plan"], {})
        days = int(plan.get("days", 0))
        if days <= 0:
            return "skip"
        tokens = int(plan.get("tokens", 0))          # 矩阵套餐:卡上带 AI 额度
        cur = conn.execute(
            "UPDATE orders SET status='paid', paid_at=?, trade_no=?"
            " WHERE order_no=? AND status='pending'",
            (_now(), trade_no, order_no))
        conn.commit()
        if cur.rowcount != 1:
            return "ok"                                   # 并发被抢先: 幂等
    try:
        if str(row["product"]) == "aikey":
            # 独立 AI 额度:发 wpk_ key,不建软件卡、不绑机器码
            card = _issue_api_keys(1, tokens, days,
                                   f"自动发key {row['plan']} {order_no}")[0][0]
        else:
            card = _issue_cards(str(row["product"]), 1, days,
                                f"自动发卡 {row['plan']} {order_no}",
                                "", str(row["plan"]), tokens)[0]
    except Exception as e:  # noqa: BLE001
        _log_pay("issue_error", f"{order_no} {e}")
        with _lock, _db() as conn:
            conn.execute("UPDATE orders SET status='pending', trade_no=''"
                         " WHERE order_no=? AND status='paid'", (order_no,))
            conn.commit()
        return "retry"
    with _lock, _db() as conn:
        conn.execute("UPDATE orders SET card_key=? WHERE order_no=?",
                     (card, order_no))
        _audit(conn, card, "pay_issue", "-",
               f"order={order_no} money={row['money']} trade={trade_no}")
        conn.commit()
    _log_pay("issued", f"{order_no} {row['plan']}")
    return "ok"


def _log_pay(kind: str, detail: str) -> None:
    """支付异常留痕(不进 events 表, 只打应用日志, 防刷库)。"""
    print(f"[pay] {kind} {detail}", flush=True)


@app.get("/pay/return")
def pay_return(request: Request, order_no: str = ""):
    tip = "软件卡请回到客户端查看激活结果。"
    if order_no:
        try:
            with _db() as conn:
                r = conn.execute(
                    "SELECT product,status,card_key FROM orders WHERE order_no=?",
                    (order_no,)).fetchone()
            if r and r["status"] == "paid" and r["product"] == "aikey":
                tip = ("<h3>你的 AI key(请立即复制保存)</h3>"
                       "<p style='font-family:monospace;font-size:18px;user-select:all'>"
                       + _html.escape(r["card_key"]) + "</p>"
                       "<p class=mut>填入程序目录 .env 的 LLM_KEY= 后重启服务即可。"
                       "忘了可到<a href=/buy/aikey?order_no=" + _html.escape(order_no)
                       + ">订单查询</a>再取。</p>")
            elif r and r["status"] == "paid":
                tip = "软件卡已生成,请回到客户端查看激活结果。"
        except Exception:
            pass
    return HTMLResponse(
        "<meta charset='utf-8'><body style='font-family:sans-serif;"
        "text-align:center;padding-top:80px'>"
        "<h2>支付已完成</h2>" + tip +
        "<p><a href=/>返回首页</a></p></body>")


@app.get("/pay/order/{order_no}")
def pay_status(order_no: str):
    """客户端轮询: pending/paid/expired; paid 才回卡密。订单号含随机不可遍历。

    兜底: 回调可能丢失/延迟 —— pending 订单创建超过 60s 后, 轮询会主动向
    平台查单(/api/pay/query), 已支付则走与回调相同的结算发卡。查单按订单
    10s 节流, 防止被拿订单号刷外部请求。
    """
    conf = _pay_conf()
    now_ts = time.time()
    queried = False
    with _lock, _db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_no=?",
                           (order_no,)).fetchone()
        if row is not None and row["status"] == "pending" and row["created_at"]:
            try:
                created = datetime.strptime(row["created_at"],
                                            "%Y-%m-%d %H:%M:%S")
                age = datetime.now() - created
                # 1) 超过 TTL: 置 expired, 不再查单
                if age > timedelta(minutes=_ORDER_TTL_MIN):
                    conn.execute("UPDATE orders SET status='expired'"
                                 " WHERE order_no=? AND status='pending'",
                                 (order_no,))
                    conn.commit()
                    row = conn.execute("SELECT * FROM orders WHERE order_no=?",
                                       (order_no,)).fetchone()
                # 2) 创建超 60s 且未在节流窗口内: 主动查单兜底
                elif (conf["ok"] and age.total_seconds() > 60
                      and _QUERY_THROTTLE.get(order_no, 0) < now_ts - 10):
                    _QUERY_THROTTLE[order_no] = now_ts
                    queried = True
            except ValueError:
                pass
    if row is None:
        raise HTTPException(404, "订单不存在")
    if queried and row["status"] == "pending":
        try:
            resp = _openapi_post("/openapi/v1/pay/query",
                                 {"out_trade_no": order_no})
            if int(resp.get("code", -1)) == 0:
                data = resp.get("data") or {}
                if int(data.get("status", 0)) == 1:      # 1 = 已支付
                    _settle_order(order_no, str(data.get("trade_no", "")),
                                  str(data.get("amount", "")))
        except Exception as e:  # noqa: BLE001
            _log_pay("query_error", f"{order_no} {e}")
        with _lock, _db() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_no=?",
                               (order_no,)).fetchone()
    out = {"order_no": order_no, "status": row["status"],
           "plan": row["plan"], "money": row["money"],
           "product": row["product"]}
    if row["status"] == "paid":
        out["card_key"] = row["card_key"]
        # ★ aikey 订单的 card_key 实为 wpk_ key,单给一字段避免客户端误当软件卡激活
        if str(row["product"]) == "aikey":
            out["api_key"] = row["card_key"]
            out["card_key"] = ""
    return out


@app.post("/activate")
def activate(payload: ActivateIn, request: Request):
    """激活:首绑机器码;重复激活同机=续期语义里最常见,直接放行。"""
    ip = _client_ip(request)
    if not _rate_ok(f"act:{ip}", 10):   # 防 拿字典枚举卡密
        raise HTTPException(429, "激活尝试过于频繁,请稍后再试")
    with _lock, _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (payload.card_key,)).fetchone()
        if row is None:
            raise HTTPException(404, "卡密不存在")
        if not _product_ok(row, payload.product):
            _audit(conn, payload.card_key, "activate_wrong_product", ip,
                   f"card={row['product']} want={payload.product}")
            conn.commit()
            raise HTTPException(403, "这张卡属于其他软件,不能在本程序使用")
        if row["status"] == "revoked":
            _audit(conn, payload.card_key, "activate_denied", ip, "已禁用")
            conn.commit()               # with 块内 raise 会回滚,先提交
            raise HTTPException(403, "卡密已被禁用")
        conn.execute("UPDATE cards SET last_ip=? WHERE key=?",
                     (ip, payload.card_key))
        _audit(conn, payload.card_key, "activate", ip, payload.machine_code)
        if row["status"] == "unused":
            # 固定到期日卡片:到期时间写死(不随激活日漂移);
            # 普通卡片:从激活时刻起算 N 天
            fixed = row["fixed_expires"] if "fixed_expires" in row.keys() else ""
            if fixed:
                exp_s = fixed
            else:
                # 续费顺延(2026-11-09): 同机器码已有同产品有效卡时,
                # 新卡到期 = max(旧卡最大到期, now) + 本卡天数 —— 剩余天数不浪费。
                # ★ 安全性(2026-11-02 攻防防线不破坏): admin/reset 回 unused
                #   的卡会被 _freeze_expiry 冻成 fixed_expires, 走上面 fixed 分支,
                #   无法借顺延刷周期; 顺延消耗的是真实购买的新卡, 无套利空间。
                base = datetime.now()
                try:
                    prev = conn.execute(
                        "SELECT expires_at FROM cards WHERE machine_code=?"
                        " AND product=? AND status='active' AND key<>?"
                        " AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                        (payload.machine_code, row["product"],
                         payload.card_key, _now())).fetchone()
                    if prev:
                        p_exp = datetime.strptime(
                            str(prev["expires_at"]), "%Y-%m-%d %H:%M:%S")
                        if p_exp > base:
                            base = p_exp
                except (ValueError, TypeError):
                    pass                    # 旧数据格式异常: 退回"从现在起算"
                expires = base + timedelta(days=int(row["duration_days"]))
                exp_s = expires.strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "UPDATE cards SET status='active', machine_code=?,"
                " activated_at=?, expires_at=? WHERE key=?",
                (payload.machine_code, _now(), exp_s, payload.card_key))
            ts = _now()
            return {"expires_at": exp_s, "ts": ts,
                    "sig": _sig4(payload.card_key, payload.machine_code,
                                 exp_s, ts)}
        # 已激活:机器码一致才认(换机找管理员 reset)
        if row["machine_code"] != payload.machine_code:
            raise HTTPException(403, "卡密已绑定其他机器")
        ts = _now()
        return {"expires_at": row["expires_at"], "ts": ts,
                "sig": _sig4(payload.card_key, row["machine_code"],
                             row["expires_at"], ts)}


@app.post("/heartbeat")
def heartbeat(payload: ActivateIn, request: Request):
    ip = _client_ip(request)
    # 限流(2026-11-03):心跳每次调用都写审计行,不限流会被刷爆 events 表。
    #   正常客户端 6h 一次,10/min 绰绰有余 —— 只有脚本滥用才碰得到。
    if not _rate_ok(f"hb:{payload.card_key}", 10):
        raise HTTPException(429, "请求过于频繁,请稍后再试")
    with _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (payload.card_key,)).fetchone()
        if row is None:
            raise HTTPException(404, "卡密不存在")
        if not _product_ok(row, payload.product):
            _audit(conn, payload.card_key, "heartbeat_wrong_product", ip,
                   f"card={row['product']} want={payload.product}")
            conn.commit()
            return {"ok": False, "reason": "这张卡属于其他软件,不能在本程序使用"}
        if row["status"] == "revoked":
            return {"ok": False, "reason": "卡密已被禁用"}
        if row["machine_code"] != payload.machine_code:
            _audit(conn, payload.card_key, "heartbeat_mismatch", ip,
                   payload.machine_code)
            conn.commit()
            return {"ok": False, "reason": "机器码不匹配"}
        exp = row["expires_at"]
        if exp and exp < _now():
            return {"ok": False, "reason": "卡密已过期"}
        with _lock, conn:
            conn.execute("UPDATE cards SET last_heartbeat_at=?, last_ip=?"
                         " WHERE key=?", (_now(), ip, payload.card_key))
            _audit(conn, payload.card_key, "heartbeat", ip)
            _flag_multi_ip(conn, payload.card_key, ip)
        ts = _now()
        return {"ok": True, "expires_at": exp, "ts": ts,
                "sig": _sig4(payload.card_key, payload.machine_code, exp, ts)}


@app.post("/action_token")
def action_token(payload: ActionIn, request: Request):
    """核心动作令牌(2026-10-31):发帖这类高价值动作执行前,客户端必须
    来拿一枚服务器私钥签发的短时效令牌。

    ★ 防破解关键设计:启动闸(guard)跑在客户端,理论上可以被 patch;
      但「发帖的执行许可」在服务器手里 —— 没有有效令牌就发不出帖,
      离线 patch 启动闸没用,卡被禁用/盗版客户端在这里现行。
    """
    _check_client_version(payload.client_version, payload.product)
    if not _rate_ok(f"tok:{payload.card_key}", 60):
        raise HTTPException(429, "请求过于频繁,请稍后再试")
    ip = _client_ip(request)
    with _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (payload.card_key,)).fetchone()
        if row is None:
            raise HTTPException(404, "卡密不存在")
        if not _product_ok(row, payload.product):
            with _lock, conn:
                _audit(conn, payload.card_key, "token_wrong_product", ip,
                       f"card={row['product']} want={payload.product}")
            raise HTTPException(403, "这张卡属于其他软件,不能在本程序使用")
        if row["status"] == "revoked":
            with _lock, conn:
                _audit(conn, payload.card_key, "token_denied", ip, "已禁用")
            raise HTTPException(403, "卡密已被禁用")
        if row["machine_code"] != payload.machine_code:
            with _lock, conn:
                _audit(conn, payload.card_key, "token_mismatch", ip)
            raise HTTPException(403, "机器码不匹配")
        if row["expires_at"] and row["expires_at"] < _now():
            raise HTTPException(403, "卡密已过期")
        # ★ 客户端完整性白名单(2026-11-03):frozen 客户端随令牌上报自身
        #   exe 的 sha256,只放行发布版哈希 —— 调用侧字节码被 patch、
        #   exe 被重打包都会改变哈希,在这里现行(打标 + 拒签)。
        #   指纹为空(源码运行/旧客户端)不拦 —— 闸在哈希比对本身,攻击者
        #   想伪造合法哈希必须重算整包并出现在白名单里。
        integ = (payload.client_integrity or "").strip().lower()
        allow = _integrity_allow(payload.product)
        if allow and integ and integ not in allow:
            with _lock, conn:
                _audit(conn, payload.card_key, "integrity_fail", ip, integ[:16])
                conn.execute("UPDATE cards SET flag=? WHERE key=?",
                             ("客户端文件校验失败(疑似篡改)", payload.card_key))
            raise HTTPException(403, "客户端文件校验失败，请更新到最新版本")
        # ★ 每卡每日签发额度(2026-11-02 云端判定):正常 8 轮/天,
        #   超限 = 脚本滥用/新型中继的特征,直接断供一天,审计留痕。
        day_start = _now()[:10] + " 00:00:00"
        n_today = conn.execute(
            "SELECT COUNT(*) AS n FROM events"
            " WHERE card_key=? AND kind='token' AND ts>=?",
            (payload.card_key, day_start)).fetchone()["n"]
        if n_today >= TOKEN_DAILY_LIMIT:
            with _lock, conn:
                _audit(conn, payload.card_key, "token_quota", ip,
                       f"{n_today}枚/日")
            raise HTTPException(429, "今日授权请求已达上限,请明天再试")
        with _lock, conn:
            _audit(conn, payload.card_key, "token", ip, payload.action)
    ts = _now()
    msg = f"action|{payload.action}|{payload.card_key}|{payload.machine_code}|{ts}"
    # ★ 轻量化(2026-11-04):令牌响应附带心跳四元组签名 —— 客户端刷新
    #   last_ok 的效果与心跳完全一样（同样的验签路径），每日任务就不再
    #   需要单独的心跳请求，每客户端每天 24 → 16 次请求、写库行数同减。
    #   附带 heartbeat 审计（与 /heartbeat 相同口径，供多 IP 检测统计）。
    with _lock, conn:
        conn.execute("UPDATE cards SET last_heartbeat_at=?, last_ip=?"
                     " WHERE key=?", (ts, ip, payload.card_key))
        _audit(conn, payload.card_key, "heartbeat", ip)
        _flag_multi_ip(conn, payload.card_key, ip)
    return {"ok": True, "ts": ts, "sig": _sign_key().sign(msg.encode()).hex(),
            "expires_at": row["expires_at"],
            "hb_sig": _sig4(payload.card_key, payload.machine_code,
                            row["expires_at"], ts)}


# ═══════ brain 云端判定反代(2026-11-02):提示词/网盘文案住在本机 Node 服务 ═══════
# 判定规则(javascript)跑在 127.0.0.1:9778 的 zhidao-brain systemd 服务里,
# 这里只做「授权闸 + 限流 + 审计 + 反代」——公网永远摸不到 9778,
# 提示词与规则源码不进客户端安装包(破解版没卡密 = 调不到判定)。
# 客户端三个入口(electron/src/brain/client.js)全走 POST,所以这里也全收 POST。


class BrainIn(BaseModel):
    card_key: str
    machine_code: str
    product: str = ""
    items: list = Field(default_factory=list)


def _brain_forward(path: str, body: dict | None = None) -> dict:
    """转发到本机 brain(Node,只绑回环)。线程池里跑,不堵事件循环。"""
    import json as _json
    import urllib.request as _ur
    import urllib.error as _ue
    kwargs: dict = {"method": "POST" if body is not None else "GET",
                    "headers": {"Content-Type": "application/json"}}
    if body is not None:
        kwargs["data"] = _json.dumps(body).encode()
    req = _ur.Request("http://127.0.0.1:9778" + path, **kwargs)
    try:
        with _ur.urlopen(req, timeout=60) as resp:
            return _json.loads(resp.read().decode("utf-8"))
    except _ue.HTTPError as exc:
        raise HTTPException(exc.code,
                            exc.read().decode("utf-8", "replace")[:200])
    except Exception:
        raise HTTPException(502, "判定服务暂不可用,请稍后再试")


def _brain_guard(payload: BrainIn, ip: str, action: str) -> None:
    """brain 三端点共用的授权闸(与 /action_token 同一套五道闸)。"""
    with _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (payload.card_key,)).fetchone()
        if row is None:
            raise HTTPException(404, "卡密不存在")
        if not _product_ok(row, payload.product):
            with _lock, conn:
                _audit(conn, payload.card_key, action + "_wrong_product", ip,
                       f"card={row['product']} want={payload.product}")
            raise HTTPException(403, "这张卡属于其他软件,不能在本程序使用")
        if row["status"] == "revoked":
            with _lock, conn:
                _audit(conn, payload.card_key, action + "_denied", ip, "已禁用")
            raise HTTPException(403, "卡密已被禁用")
        if row["machine_code"] != payload.machine_code:
            with _lock, conn:
                _audit(conn, payload.card_key, action + "_mismatch", ip)
            raise HTTPException(403, "机器码不匹配")
        if row["expires_at"] and row["expires_at"] < _now():
            with _lock, conn:
                _audit(conn, payload.card_key, action + "_expired", ip)
            raise HTTPException(403, "卡密已过期")
        with _lock, conn:
            _audit(conn, payload.card_key, action, ip)


@app.post("/brain/answer-prompt")
async def brain_answer_prompt(payload: BrainIn, request: Request):
    """答题提示词下发(云端判定①):提示词正文只存在服务器,不在安装包。"""
    from starlette.concurrency import run_in_threadpool
    ip = _client_ip(request)
    if not _rate_ok(f"brain:{payload.card_key}", 60):
        raise HTTPException(429, "请求过于频繁,请稍后再试")
    _brain_guard(payload, ip, "brain_prompt")
    return await run_in_threadpool(_brain_forward, "/answer-prompt")


@app.post("/brain/netdisk-copy")
async def brain_netdisk_copy(payload: BrainIn, request: Request):
    """网盘问答文案批量生成(云端判定②):规则源码不进安装包。"""
    from starlette.concurrency import run_in_threadpool
    ip = _client_ip(request)
    if not _rate_ok(f"brain:{payload.card_key}", 60):
        raise HTTPException(429, "请求过于频繁,请稍后再试")
    if not payload.items or len(payload.items) > 100:
        raise HTTPException(400, "items 数量必须在 1~100")
    _brain_guard(payload, ip, "brain_copy")
    return await run_in_threadpool(_brain_forward, "/netdisk-copy",
                                   {"items": payload.items})


@app.post("/brain/netdisk-bundle")
async def brain_netdisk_bundle(payload: BrainIn, request: Request):
    """规则包下发(客户端 24h 离线缓存用):只在授权有效时才拿得到。"""
    from starlette.concurrency import run_in_threadpool
    ip = _client_ip(request)
    if not _rate_ok(f"brain:{payload.card_key}", 60):
        raise HTTPException(429, "请求过于频繁,请稍后再试")
    _brain_guard(payload, ip, "brain_bundle")
    return await run_in_threadpool(_brain_forward, "/netdisk-bundle")


@app.post("/publish/report")
def publish_report(payload: ReportIn, request: Request):
    """发帖回执(2026-11-02 云端判定):客户端每轮投放结束上报实际发布数。
    作用:① 用量审计 —— 管理端 events 能看到每张卡每天真实发了多少;
    ② 异常检测 —— 当日累计远超正常节奏(足迹预算 15/天)自动打标,
    与"发了帖却不回执"一样都是滥用特征。
    校验与 token 同级(卡存在/产品/绑机),但**静默拒**:
    返回 ok=False 而不抛 4xx,不给探测者任何可枚举的信号。"""
    if not _rate_ok(f"rep:{payload.card_key}", 10):
        raise HTTPException(429, "请求过于频繁,请稍后再试")
    ip = _client_ip(request)
    with _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (payload.card_key,)).fetchone()
        if (row is None or not _product_ok(row, payload.product)
                or row["machine_code"] != payload.machine_code):
            return {"ok": False}
        ok_n = max(0, min(int(payload.ok_count), 100))
        day_start = _now()[:10] + " 00:00:00"
        tot = conn.execute(
            "SELECT COALESCE(SUM(CAST(substr(detail, 4) AS INTEGER)), 0) AS n"
            " FROM events WHERE card_key=? AND kind='report'"
            " AND ts>=? AND detail LIKE 'ok=%'",
            (payload.card_key, day_start)).fetchone()["n"] + ok_n
        with _lock, conn:
            _audit(conn, payload.card_key, "report", ip, f"ok={ok_n}")
            if tot > REPORT_DAILY_LIMIT:
                conn.execute("UPDATE cards SET flag=? WHERE key=?",
                             (f"当日发布回执{tot}条(超限)", payload.card_key))
    return {"ok": True}


# ---------------- LLM 云代理(2026-10-31,第二档防破解) ----------------
# 真实 LLM key 只存在本服务器(env LICENSE_LLM_URL/KEY/MODEL 优先,
# 否则同目录 .llm_key 文件 json:{url,key,model}),客户端拿"卡密|机器码"
# 当 Bearer 凭据来转发 —— 软件被破解也调不了 AI,禁卡即停 AI。

def _llm_upstream() -> dict:
    import json as _json
    if os.environ.get("LICENSE_LLM_URL") and os.environ.get("LICENSE_LLM_KEY"):
        return {"url": os.environ["LICENSE_LLM_URL"].rstrip("/"),
                "key": os.environ["LICENSE_LLM_KEY"],
                "model": os.environ.get("LICENSE_LLM_MODEL", "")}
    p = Path(__file__).resolve().parent / ".llm_key"
    if p.exists():
        try:
            d = _json.loads(p.read_text(encoding="utf-8"))
            d["url"] = d.get("url", "").rstrip("/")
            return d
        except Exception:
            pass
    return {}


def _llm_forward(up: dict, body: bytes) -> tuple[int, bytes]:
    """转发到上游(线程池里跑,不堵事件循环)。返回 (状态码, 响应体)。"""
    import json as _json
    import urllib.error as _ue
    import urllib.request as _ur
    try:
        payload = _json.loads(body) if body else {}
    except Exception:
        raise HTTPException(400, "请求体不是合法 JSON")
    if up.get("model"):
        payload["model"] = up["model"]      # 上游指定了模型就覆盖
    req = _ur.Request(
        up["url"] + "/chat/completions",
        data=_json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {up['key']}",
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with _ur.urlopen(req, timeout=180) as resp:
            return resp.status, resp.read()
    except _ue.HTTPError as exc:
        return exc.code, exc.read()


async def _llm_proxy_by_api_key(request: Request, key: str) -> Response:
    """独立 AI key 路径(2026-12-03)。

    ★ 只查 api_keys,不查 cards、不校验机器码 —— 给"只买 AI 额度"的客户用。
      老客户仍走下面 `卡密|机器码` 那条路,行为完全不变。
    """
    from starlette.concurrency import run_in_threadpool

    if not _rate_ok(f"llmk:{key}", 60):
        raise HTTPException(429, "AI 调用过于频繁(每分钟 30 次),请稍后再试")
    ip = _client_ip(request)
    period = _now()[:7]
    with _db() as conn:
        row = conn.execute(
            "SELECT status,quota,used,period,expires_at FROM api_keys WHERE key=?",
            (key,)).fetchone()
    if row is None:
        raise HTTPException(403, "AI key 不存在")
    if row["status"] == "revoked":
        with _lock, _db() as c2:
            _audit(c2, key, "llm_key_denied", ip, "已禁用")
        raise HTTPException(403, "AI key 已被禁用")
    if row["expires_at"] and row["expires_at"] < _now():
        raise HTTPException(403, "AI key 已过期")

    quota = int(row["quota"] or 0)
    used = int(row["used"] or 0) if row["period"] == period else 0
    if quota > 0 and used >= quota:
        with _lock, _db() as c2:
            _audit(c2, key, "llm_key_quota", ip, f"{used}/{quota} tok")
        raise HTTPException(
            429, f"本月 AI 额度已用完({used}/{quota} tokens),"
                 "下月 1 日自动恢复;需要更多可联系服务商",
            headers={"X-LLM-Quota": str(quota), "X-LLM-Used": str(used)})

    up = _llm_upstream()
    if not up.get("url") or not up.get("key"):
        raise HTTPException(502, "服务器未配置 LLM 上游")
    body = await request.body()
    status, content = await run_in_threadpool(_llm_forward, up, body)

    add = 0
    if status < 400:
        try:
            add = int(json.loads(content).get("usage", {}).get("total_tokens") or 0)
        except Exception:  # noqa: BLE001
            add = 0
    with _lock, _db() as c2:
        _audit(c2, key, "llm_key", ip, f"{status} {add}tok")
        if add:
            if row["period"] == period:
                c2.execute("UPDATE api_keys SET used=used+? WHERE key=?", (add, key))
            else:
                c2.execute("UPDATE api_keys SET used=?, period=? WHERE key=?",
                           (add, period, key))
    headers = ({"X-LLM-Quota": str(quota),
                "X-LLM-Used": str(min(quota, used + add))} if quota else {})
    return Response(content=content, status_code=status,
                    media_type="application/json", headers=headers)


@app.post("/llm/chat/completions")
async def llm_proxy(request: Request,
                    authorization: str = Header(default="")):
    from starlette.concurrency import run_in_threadpool

    token = (authorization or "")
    if token.startswith("Bearer "):
        token = token[7:]
    token = token.strip()
    # ★ 独立 AI key:wpk_ 开头且不带 `|` —— 不碰软件卡那一套校验。
    if token.startswith("wpk_") and "|" not in token:
        return await _llm_proxy_by_api_key(request, token)
    card_key, sep, mc = token.partition("|")
    if not sep or not card_key or not mc:
        raise HTTPException(401, "鉴权头格式错误(应传 卡密|机器码)")
    if not _rate_ok(f"llm:{card_key}", 60):
        raise HTTPException(429, "AI 调用过于频繁(每分钟 30 次),请稍后再试")
    ip = _client_ip(request)
    period = _now()[:7]                  # 额度按自然月重置(YYYY-MM)
    with _db() as conn:
        row = conn.execute(
            "SELECT status, machine_code, expires_at, llm_quota, llm_used,"
            " llm_period FROM cards WHERE key=?",
            (card_key,)).fetchone()
    if row is None:
        raise HTTPException(403, "卡密不存在")
    if row["status"] == "revoked":
        with _lock, _db() as c2:
            _audit(c2, card_key, "llm_denied", ip, "已禁用")
        raise HTTPException(403, "卡密已被禁用")
    if row["machine_code"] != mc:
        raise HTTPException(403, "机器码不匹配")
    if row["expires_at"] and row["expires_at"] < _now():
        raise HTTPException(403, "卡密已过期")

    # ★ 每月 LLM 额度(2026-11-19):套餐卡用完即停;llm_quota=0 的老卡不限额
    #   (不能让上线新套餐把已售卡的 AI 掐掉)。按自然月重置,不依赖定时任务。
    quota = int(row["llm_quota"] or 0)
    used = int(row["llm_used"] or 0) if row["llm_period"] == period else 0
    # ★ 2026-12-03:quota=0 不再当"不限额"。后台手发的卡没有 AI 额度;
    #   只有支付套餐发的卡才带 tokens。老口径把 0 当无限=白送 AI,已堵。
    if quota <= 0:
        with _lock, _db() as c2:
            _audit(c2, card_key, "llm_no_quota", ip, "卡无AI额度")
        raise HTTPException(
            403, "该软件卡不含 AI 额度。请在客户端或网站购买 AI 额度套餐,"
                 "拿到 wpk_ 开头的 key 后填入 .env 的 LLM_KEY=")
    if used >= quota:
        with _lock, _db() as c2:
            _audit(c2, card_key, "llm_quota", ip, f"{used}/{quota} tok")
        raise HTTPException(
            429, f"本月 AI 额度已用完({used}/{quota} tokens),"
                 "下月 1 日自动恢复;需要更多可升级套餐")

    up = _llm_upstream()
    if not up.get("url") or not up.get("key"):
        raise HTTPException(502, "服务器未配置 LLM 上游")
    body = await request.body()
    status, content = await run_in_threadpool(_llm_forward, up, body)

    # 计量:用上游返回的 usage.total_tokens。拿不到就记 0 —— 猜出来的数字
    # 会让客户觉得"数额度",比不记更坏。
    add = 0
    if status < 400:
        try:
            add = int(json.loads(content).get("usage", {}).get("total_tokens") or 0)
        except Exception:  # noqa: BLE001
            add = 0
    with _lock, _db() as c2:
        _audit(c2, card_key, "llm", ip, f"{status} {add}tok")
        if add:
            if row["llm_period"] == period:
                c2.execute("UPDATE cards SET llm_used=llm_used+? WHERE key=?",
                           (add, card_key))
            else:
                c2.execute(
                    "UPDATE cards SET llm_used=?, llm_period=? WHERE key=?",
                    (add, period, card_key))
    headers = {}
    if quota > 0:
        headers = {"X-LLM-Quota": str(quota),
                   "X-LLM-Used": str(min(quota, used + add))}
    return Response(content=content, status_code=status,
                    media_type="application/json", headers=headers)





# ---------------- 最低客户端版本(2026-11-02) ----------------
def _ver_tuple(v: str) -> tuple:
    try:
        return tuple(int(x) for x in str(v or "").strip().split(".") if x != "")
    except ValueError:
        return (0,)


#: 全局 MIN_CLIENT_VERSION 只对这里列出的既有产品生效（版本线同源）。
#: wanp 等后接入产品版本线独立，不套用别人的版本闸 —— 没专属
#: MIN_CLIENT_VERSION_<产品> 配置就不做版本检查。
_GLOBAL_MIN_PRODUCTS = {"matrix", "gzhzdfw", "zhidao"}


def _check_client_version(v: str, product: str = "") -> None:
    """MIN_CLIENT_VERSION 未配置时放行；配置后旧客户端一律 426。

    ★ 旧客户端只要还走云端生成/打分/发布，就会被这里挡住，必须更新。

    🚨 2026-11-02 事故修复：这个闸原来**全局**生效（MIN_CLIENT_VERSION=
    2.1.3 是给 gzhzdfw 设的），而 wanp 客户端不发送版本号 ⇒ wanp 的
    /action_token 全被 426 挡掉、客户端一直走断网宽限 —— 令牌闸形同虚设。
    现在：各产品先查专属 `MIN_CLIENT_VERSION_<产品>`；没有专属配置的
    既有产品沿用全局值，wanp（后接入、版本线独立）不套用别人的版本线。
    """
    p = (product or "").strip().upper().replace("-", "_")
    want = os.environ.get(f"MIN_CLIENT_VERSION_{p}", "").strip()
    if not want and product in _GLOBAL_MIN_PRODUCTS:
        want = os.environ.get("MIN_CLIENT_VERSION", "").strip()
    if not want:
        return
    if not v or _ver_tuple(v) < _ver_tuple(want):
        raise HTTPException(
            426, f"客户端版本过低({v or '未知'})，请更新到 {want} 或更高版本后再使用")


def _publish_msg(action, card, mc, article_id, content_sha, verdict, ts, nonce):
    return (f"publish|{action}|{card}|{mc}|{int(article_id)}|"
            f"{content_sha}|{verdict}|{ts}|{nonce}")


def _publish_token(action, card, mc, article_id, content_sha, verdict):
    import base64
    import json as _json
    ts = _now()
    nonce = secrets.token_hex(12)
    sig = _sign_key().sign(_publish_msg(action, card, mc, article_id,
                                        content_sha, verdict, ts,
                                        nonce).encode()).hex()
    payload = {"v": 1, "action": action, "article_id": int(article_id),
               "content_sha": content_sha, "verdict": verdict,
               "ts": ts, "nonce": nonce}
    raw = _json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=") + "." + sig, ts


def _policy_msg(action, card, mc, verdict, content_sha, ts):
    return f"policy|{action}|{card}|{mc}|{verdict}|{content_sha}|{ts}"


def _policy_token(action, card, mc, verdict, content_sha):
    import base64
    import json as _json
    ts = _now()
    sig = _sign_key().sign(_policy_msg(action, card, mc, verdict,
                                       content_sha, ts).encode()).hex()
    payload = {"v": 1, "action": action, "verdict": verdict,
               "content_sha": content_sha, "ts": ts}
    raw = _json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=") + "." + sig, ts


def _verify_policy(token, card, mc, action, content_sha):
    import base64
    import json as _json
    try:
        b64, sig = (token or "").split(".", 1)
        pad = "=" * (-len(b64) % 4)
        payload = _json.loads(base64.urlsafe_b64decode(b64 + pad))
    except Exception:
        return None
    if payload.get("v") != 1 or payload.get("action") != action:
        return None
    if payload.get("verdict") not in ("allow", "hold"):
        return None
    if payload.get("content_sha") != content_sha:
        return None
    ts = str(payload.get("ts") or "")
    try:
        _sign_key().public_key().verify(
            bytes.fromhex(sig),
            _policy_msg(action, card, mc, payload["verdict"], content_sha, ts).encode())
        t = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None
    if abs((datetime.now() - t).total_seconds()) > 600:
        return None
    return payload


class PolicyIn(BaseModel):
    card_key: str
    machine_code: str
    product: str = ""
    action: str = "generate"
    title: str = ""
    content: str = ""
    client_version: str = ""


@app.post("/policy/check")
async def policy_check(payload: PolicyIn, request: Request):
    """服务端权威内容判定：红线/合规由服务端决定，返回签名 decision_token。"""
    import hashlib
    import gzh_policy as _gp

    ip = _client_ip(request)
    _check_client_version(payload.client_version, payload.product)
    if not _rate_ok(f"policy:{payload.card_key}", 120):
        raise HTTPException(429, "判定请求过于频繁，请稍后再试")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM cards WHERE key=?", (payload.card_key,)).fetchone()
    if row is None:
        raise HTTPException(403, "卡密不存在")
    if not _product_ok(row, payload.product):
        raise HTTPException(403, "这张卡属于其他软件")
    if row["status"] == "revoked":
        raise HTTPException(403, "卡密已被禁用")
    if row["machine_code"] != payload.machine_code:
        raise HTTPException(403, "机器码不匹配")
    if row["expires_at"] and row["expires_at"] < _now():
        raise HTTPException(403, "卡密已过期")
    verdict, reasons = _gp.evaluate(payload.title, payload.content)
    content_sha = hashlib.sha256(
        (payload.title + "\n" + payload.content).encode()).hexdigest()
    token, ts = "", _now()
    if verdict != "deny":
        token, ts = _policy_token(payload.action, payload.card_key,
                                  payload.machine_code, verdict, content_sha)
    with _lock, _db() as c2:
        _audit(c2, payload.card_key, "policy", ip, verdict)
    return {"ok": verdict != "deny", "verdict": verdict, "reasons": reasons,
            "token": token, "content_sha": content_sha, "ts": ts}


class DecideCandidate(BaseModel):
    article_id: int
    title: str = ""
    blocks: list[str] = Field(default_factory=list)
    factors: list[dict] = Field(default_factory=list)
    raw: dict = Field(default_factory=dict)


class DecideIn(BaseModel):
    card_key: str
    machine_code: str
    product: str = ""
    account_id: int = 0
    candidates: list[DecideCandidate] = Field(default_factory=list)
    client_version: str = ""


@app.post("/decide")
async def decide(payload: DecideIn, request: Request):
    """云端选题打分：客户端只发因子分数，权重/阈值/action 由服务端决定。"""
    import gzh_decide as _gd
    import gzh_policy as _gp

    ip = _client_ip(request)
    _check_client_version(payload.client_version, payload.product)
    if not _rate_ok(f"decide:{payload.card_key}", 60):
        raise HTTPException(429, "选题打分过于频繁，请稍后再试")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM cards WHERE key=?", (payload.card_key,)).fetchone()
    if row is None:
        raise HTTPException(403, "卡密不存在")
    if not _product_ok(row, payload.product):
        raise HTTPException(403, "这张卡属于其他软件")
    if row["status"] == "revoked":
        raise HTTPException(403, "卡密已被禁用")
    if row["machine_code"] != payload.machine_code:
        raise HTTPException(403, "机器码不匹配")
    if row["expires_at"] and row["expires_at"] < _now():
        raise HTTPException(403, "卡密已过期")
    items = []
    for cand in payload.candidates:
        data = cand.model_dump() if hasattr(cand, "model_dump") else cand.dict()
        items.append(_gd.evaluate_candidate(data, _gp.blocked_reason, _gp.evaluate))
    with _lock, _db() as c2:
        _audit(c2, payload.card_key, "decide", ip, str(len(items)))
    return {"items": items, "weights": _gd.WEIGHTS,
            "pass_line": _gd.PASS_LINE, "hold_line": _gd.HOLD_LINE}




@app.get("/data/health")
def data_health():
    """数据快照新鲜度：客户端/运维用来判断云端打分是否可信。"""
    import gzh_cloud as _cd

    h = _cd.health()
    out = {}
    for key in ("redian", "memory"):
        row = h.get(key) or {}
        out[key] = {k: row.get(k) for k in
                    ("exists", "rows", "age_hours", "size", "error")}
    return out


@app.post("/data/reload")
def data_reload(x_admin_key: str = Header(default="")):
    """替换快照后清缓存；需要管理员密钥。"""
    _require_admin(x_admin_key)
    import gzh_cloud as _cd

    _cd.reload()
    return {"ok": True}


class CandidatesIn(BaseModel):
    card_key: str
    machine_code: str
    product: str = ""
    account_id: int = 0
    days: int = 7
    limit: int = 30
    keyword: str = ""
    min_read: int = 0
    exclude_ids: list[int] = Field(default_factory=list)
    client_version: str = ""


@app.post("/data/candidates")
async def data_candidates(payload: CandidatesIn, request: Request):
    """云端候选池：只返回本轮候选，不提供全库导出/任意分页。"""
    import gzh_cloud as _cd

    _check_client_version(payload.client_version, payload.product)
    ip = _client_ip(request)
    if not _rate_ok(f"cand:{payload.card_key}", 30):
        raise HTTPException(429, "候选请求过于频繁，请稍后再试")
    if payload.limit < 1 or payload.limit > 50:
        raise HTTPException(400, "limit 必须在 1~50 之间")
    if payload.days < 1 or payload.days > 30:
        raise HTTPException(400, "days 必须在 1~30 之间")
    if len(payload.keyword or "") > 40:
        raise HTTPException(400, "关键词过长")
    if len(payload.exclude_ids) > 500:
        raise HTTPException(400, "exclude_ids 过多")
    max_age = float(os.environ.get("DATA_MAX_AGE_H", "48") or 0)
    age = _cd.data_age_hours()
    if age is None:
        raise HTTPException(503, "云端数据快照不可用，请稍后再试")
    if max_age > 0 and age > max_age:
        raise HTTPException(503, f"云端数据已 {age:.1f} 小时未更新，已停止出稿")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM cards WHERE key=?", (payload.card_key,)).fetchone()
    if row is None:
        raise HTTPException(403, "卡密不存在")
    if not _product_ok(row, payload.product):
        raise HTTPException(403, "这张卡属于其他软件")
    if row["status"] == "revoked":
        raise HTTPException(403, "卡密已被禁用")
    if row["machine_code"] != payload.machine_code:
        raise HTTPException(403, "机器码不匹配")
    if row["expires_at"] and row["expires_at"] < _now():
        raise HTTPException(403, "卡密已过期")
    left = _cand_daily_left(payload.card_key)
    if left == 0:
        raise HTTPException(429, "今日候选额度已用完，请明天再试")
    limit = payload.limit if left < 0 else min(payload.limit, left)
    items = _cd.list_candidates(
        days=payload.days, limit=limit, keyword=payload.keyword,
        min_read=payload.min_read, exclude_ids=set(payload.exclude_ids))
    # 按实际返回条数记账，不按请求 limit 预扣（见 _cand_daily_left 说明）
    _cand_daily_add(payload.card_key, len(items))
    with _lock, _db() as c2:
        _audit(c2, payload.card_key, "candidates", ip,
               f"n={len(items)} acct={payload.account_id}")
    return {"items": items, "data_age_hours": round(age, 2),
            "count": len(items)}


class PublishIn(BaseModel):
    card_key: str
    machine_code: str
    product: str = ""
    action: str = "publish"
    article_id: int = 0
    account_id: int = 0
    title: str = ""
    content: str = ""
    client_version: str = ""


@app.post("/publish/authorize")
async def publish_authorize(payload: PublishIn, request: Request):
    """发布前授权：绑定卡密/机器码/文章/内容 SHA，返回签名令牌。

    ★ 这是「客户端被逆向也拿不到发布许可」的边界：令牌由服务端私钥签发，
      客户端改缓存/改分数/改内容都对不上签名；卡被禁用/过期/换机也会被拒。
      真正的执行仍在客户端（账号登录态在本机），所以它是强闸门而非绝对不可绕。
    """
    import hashlib
    import gzh_policy as _gp

    _check_client_version(payload.client_version, payload.product)
    ip = _client_ip(request)
    if not _rate_ok(f"pub:{payload.card_key}", 60):
        raise HTTPException(429, "发布授权请求过于频繁，请稍后再试")
    if not (payload.title or "").strip():
        raise HTTPException(400, "标题不能为空")
    if len(payload.content or "") > 2_000_000:
        raise HTTPException(413, "正文过大")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM cards WHERE key=?", (payload.card_key,)).fetchone()
    if row is None:
        raise HTTPException(403, "卡密不存在")
    if not _product_ok(row, payload.product):
        raise HTTPException(403, "这张卡属于其他软件")
    if row["status"] == "revoked":
        raise HTTPException(403, "卡密已被禁用")
    if row["machine_code"] != payload.machine_code:
        raise HTTPException(403, "机器码不匹配")
    if row["expires_at"] and row["expires_at"] < _now():
        raise HTTPException(403, "卡密已过期")
    verdict, reasons = _gp.evaluate(payload.title, payload.content)
    content_sha = hashlib.sha256(
        (payload.title + "\n" + payload.content).encode()).hexdigest()
    if verdict == "deny":
        with _lock, _db() as c2:
            _audit(c2, payload.card_key, "publish_deny", ip,
                   "；".join(reasons)[:180])
        raise HTTPException(403, "内容红线，拒绝发布: " + "；".join(reasons))
    token, ts = _publish_token(payload.action, payload.card_key,
                               payload.machine_code, payload.article_id,
                               content_sha, verdict)
    with _lock, _db() as c2:
        _audit(c2, payload.card_key, "publish_auth", ip,
               f"{payload.article_id} {verdict}")
    return {"ok": True, "verdict": verdict, "reasons": reasons,
            "token": token, "content_sha": content_sha, "ts": ts}


class GenerateIn(BaseModel):
    card_key: str
    machine_code: str
    product: str = ""
    decision_token: str = ""
    task: str = "rewrite"
    mode: str = "rewrite"
    title: str = ""
    content: str = ""
    placeholders: dict[str, str] = Field(default_factory=dict)
    image_count: int = 0
    style: str = "auto"
    min_images: int = 2
    bench_note: str = ""
    len_range: list[int] | None = None
    skeleton_brief: str = ""
    origin: str = "redian"
    no_source: bool = False
    ref_note: str = ""
    extra_instruction: str = ""
    temperature: float | None = None
    client_version: str = ""


@app.post("/llm/generate")
async def llm_generate(payload: GenerateIn, request: Request):
    """结构化生成：prompt 只在服务端组装，客户端只发参数与素材。"""
    from starlette.concurrency import run_in_threadpool

    import json as _json
    import gzh_prompts as _gp

    ip = _client_ip(request)
    _check_client_version(payload.client_version, payload.product)
    if not _rate_ok(f"gen:{payload.card_key}", 30):
        raise HTTPException(429, "AI 调用过于频繁(每分钟 30 次),请稍后再试")
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM cards WHERE key=?", (payload.card_key,)).fetchone()
    if row is None:
        raise HTTPException(403, "卡密不存在")
    if not _product_ok(row, payload.product):
        with _lock, _db() as c2:
            _audit(c2, payload.card_key, "gen_wrong_product", ip,
                   f"card={row['product']} want={payload.product}")
        raise HTTPException(403, "这张卡属于其他软件")
    if row["status"] == "revoked":
        with _lock, _db() as c2:
            _audit(c2, payload.card_key, "gen_denied", ip, "已禁用")
        raise HTTPException(403, "卡密已被禁用")
    if row["machine_code"] != payload.machine_code:
        with _lock, _db() as c2:
            _audit(c2, payload.card_key, "gen_mismatch", ip)
        raise HTTPException(403, "机器码不匹配")
    if row["expires_at"] and row["expires_at"] < _now():
        raise HTTPException(403, "卡密已过期")
    if payload.task != "rewrite":
        raise HTTPException(400, "未知任务")
    import hashlib
    content_sha = hashlib.sha256(
        (payload.title + chr(10) + payload.content).encode()).hexdigest()
    decision = _verify_policy(payload.decision_token, payload.card_key,
                              payload.machine_code, "generate", content_sha)
    if not decision:
        if os.environ.get("POLICY_REQUIRE_TOKEN", "1") != "1":
            with _lock, _db() as c2:
                _audit(c2, payload.card_key, "gen_no_token", ip, "grace")
        else:
            raise HTTPException(403, "内容判定令牌缺失或无效")
    up = _llm_upstream()
    if not up.get("url") or not up.get("key"):
        raise HTTPException(502, "服务器未配置 LLM 上游")
    lr = None
    if payload.len_range and len(payload.len_range) >= 2:
        lr = (int(payload.len_range[0]), int(payload.len_range[1]))
    user = _gp.build_user_prompt(
        payload.mode, payload.title, payload.content, payload.placeholders,
        payload.image_count, style=payload.style, min_images=payload.min_images,
        bench_note=payload.bench_note, len_range=lr,
        skeleton_brief=payload.skeleton_brief, origin=payload.origin,
        no_source=payload.no_source, ref_note=payload.ref_note)
    if payload.extra_instruction:
        user += f"\n\n【本次附加要求】{payload.extra_instruction}"
    body = _json.dumps({
        "model": "gzhzdfw",
        "messages": [{"role": "system", "content": _gp.SYSTEM},
                     {"role": "user", "content": user}],
        "temperature": 0.8 if payload.temperature is None else payload.temperature,
        "stream": False,
    }).encode()
    status, content = await run_in_threadpool(_llm_forward, up, body)
    with _lock, _db() as c2:
        _audit(c2, payload.card_key, "gen", ip, f"{status}")
    if status >= 400:
        raise HTTPException(status_code=status,
                            detail=content.decode("utf-8", "ignore")[:300])
    data = _json.loads(content)
    try:
        text = data["choices"][0]["message"]["content"]
    except Exception as exc:
        raise HTTPException(502, f"上游返回结构异常: {exc}") from exc
    usage = data.get("usage") or {}
    return {"content": text or "", "model": data.get("model", ""),
            "tokens": int(usage.get("total_tokens", 0))}

# ============ 网页控制台(2026-10-31,「软件执行 + 网站管理」) ============
# 只做「查状态 + 自助换绑」两件事,是管理面的最薄一层:
# - 不暴露机器码/IP/备注等管理端信息,查询结果只给客户该看的;
# - 换绑必须持「卡密 + 当前已绑定机器的机器码」双凭证 —— 纯偷到卡密
#   字符串的人没法远程把别人在用的卡抢走;
# - 所有输入走同一句通用报错(防枚举),每 IP 限流,全部审计留痕。

import html as _html
import re as _re
from urllib.parse import parse_qs as _pqs


async def _form(request) -> dict:
    """手动解析 urlencoded 表单 —— 不引入 python-multipart 依赖,
    服务器扔到任何一台 VPS 上都不用多装一个包。"""
    body = await request.body()
    return {k: v[0] for k, v in
            _pqs(body.decode("utf-8", "ignore")).items()}


_CSRF: dict[str, float] = {}


def _csrf_new() -> str:
    t = secrets.token_urlsafe(24)
    _CSRF[t] = time.time() + 1800          # 30 分钟有效
    if len(_CSRF) > 5000:                  # 顺手清理过期项
        now = time.time()
        for k in [k for k, v in _CSRF.items() if v < now]:
            _CSRF.pop(k, None)
    return t


def _csrf_ok(t: str) -> bool:
    """一次性:校验即销毁,重放无效。"""
    exp = _CSRF.pop(t or "", 0)
    return bool(exp) and exp > time.time()


_STYLE = """<style>
body{font-family:system-ui,'Microsoft YaHei',sans-serif;background:#f5f6f8;
     margin:0;color:#222}
.wrap{max-width:640px;margin:48px auto;padding:0 16px}
.card{background:#fff;border-radius:12px;padding:28px 32px;margin-bottom:16px;
      box-shadow:0 1px 4px rgba(0,0,0,.08)}
h1{font-size:22px;margin:0 0 8px} h2{font-size:17px;margin:0 0 12px}
.mut{color:#888;font-size:13px;line-height:1.7}
input{width:100%;box-sizing:border-box;padding:10px 12px;margin:6px 0 14px;
      border:1px solid #ccc;border-radius:8px;font-size:15px}
button{background:#2f6fed;color:#fff;border:0;border-radius:8px;
       padding:10px 22px;font-size:15px;cursor:pointer}
button:hover{background:#2557c4}
table{width:100%;border-collapse:collapse;font-size:14px}
td{padding:7px 4px;border-bottom:1px solid #eee}
td:first-child{color:#888;width:110px}
.ok{color:#0a8f4e;font-weight:600}.bad{color:#c0392b;font-weight:600}
a{color:#2f6fed;text-decoration:none}
.err{background:#fdecea;color:#c0392b;border-radius:8px;padding:10px 14px;
     font-size:14px;margin-bottom:12px}
.good{background:#e8f6ee;color:#0a8f4e;border-radius:8px;padding:10px 14px;
      font-size:14px;margin-bottom:12px}
</style>"""


def _shell(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta name=robots content=noindex,nofollow>"
        f"<title>{_html.escape(title)}</title>{_STYLE}</head>"
        f"<body><div class=wrap>{body}</div></body></html>", status_code)


def _err_page(msg: str, status_code: int = 400) -> HTMLResponse:
    body = (f"<div class=card><div class=err>{_html.escape(msg)}</div>"
            f"<a href=/console>&larr; 返回查询</a></div>")
    return _shell("提示", body, status_code)


_PRE = ("background:#f5f6f8;border:1px solid #e6e8eb;border-radius:8px;"
        "padding:10px 14px;overflow:auto;font-size:13px;line-height:1.7;"
        "font-family:Consolas,'Courier New',monospace;margin:8px 0 14px")
_CODE = ("background:#f0f2f5;border-radius:5px;padding:1px 6px;"
         "font-family:Consolas,'Courier New',monospace;font-size:13px")

#: 安装教程(2026-11-25)。面客文案:只写客户手上真有的东西 —— 站点下载的
#: matrix.zip、卡密、Windows。不写任何开发机路径/内部工具名。
_INSTALL_GUIDE: dict[str, str] = {
"matrix": f"""
<div class=card>
  <h1>安装教程 · 自动发帖矩阵系统</h1>
  <p class=mut>本站有三种包,选一个下载就行。卡住的地方直接加作者 QQ
  <b style="user-select:all">2228294664</b> 发截图,不用自己猜。</p>
  <table>
    <tr>
      <td style="width:170px"><b>PC 安装包</b> · 约 520MB<br>
        <span class=mut>matrix-setup.exe</span></td>
      <td><b>最省事。</b>下载后双击安装,自动建桌面图标,像普通软件一样用;
        不用解压、不用找 exe、不用装 Python。第一次打开按提示填卡密即可。</td>
    </tr>
    <tr>
      <td style="width:170px"><b>完整版</b> · 约 520MB<br>
        <span class=mut>matrix-full.zip</span></td>
      <td>自带运行环境和浏览器,解压后双击
        <b>矩阵控制台.exe</b> 就能用 —— <b>不用装 Python、不用敲命令、
        不用联网下载任何东西</b>。下面的章节<b>全部跳过</b>,只看「完整版三步走」。</td>
    </tr>
    <tr>
      <td><b>一键版</b> · 约 10MB<br>
        <span class=mut>matrix-auto.zip</span></td>
      <td>流量/网速紧张时选这个。解压后双击「一键安装并启动.bat」,
        运行环境和依赖由程序自己下载装好(首次约 480MB,3-10 分钟),
        同样不用装 Python、不用敲命令。</td>
    </tr>
  </table>
  <p class=mut style='margin-bottom:0'><b>AI 额度</b>:每张软件卡每月送
  100 万 token(够仿写约 1000 篇),按自然月自动重置,<b>不用另买 key</b>。
  用超了、或想要一份不绑软件卡的额度,到
  <a href=/buy/aikey>AI 写作额度</a> 买 <code>wpk_</code> 开头的 key,
  填进程序目录 <code>.env</code> 的 <code>LLM_KEY=</code> 即可。</p>
</div>

<div class=card>
  <h2>完整版 · 三步走</h2>
  <ol style='padding-left:20px;line-height:1.9;margin:0'>
    <li>解压到<b>纯英文路径</b>(如 <code style="{_CODE}">D:\\matrix</code>),
        别放桌面、下载、中文目录。</li>
    <li>双击 <b>矩阵控制台.exe</b>。会弹一个黑窗口显示启动日志,
        <b>不要关</b>(关掉服务就停了)。<br>
        <span class=mut>Windows 若提示「已保护你的电脑」,点「更多信息」→
        「仍要运行」;被杀毒拦了就双击同目录的 <b>启动.bat</b>,效果一样。</span></li>
    <li>浏览器自动弹出设置页:粘贴卡密点激活,之后自动进入控制台。
        <span class=mut>控制台会自动登录,口令不用记;只有换过浏览器才需要手填一次
        (口令在程序目录 .env 的 WEB_PASSWORD= 后面)。</span></li>
  </ol>
  <p class=mut>包内还有《使用说明.txt》和《安装教程.md》,内容一样。</p>
</div>

<div class=card>
  <h2>一、装之前先看三条(仅精简版需要)</h2>
  <ul style='padding-left:20px;line-height:1.9;margin:0'>
    <li>系统要求:Windows 10 / 11 64 位,内存 8G 以上,硬盘留 5G。</li>
    <li><b>解压到纯英文路径</b>,例如 <code style="{_CODE}">D:\\matrix</code>。
        不要放在桌面、下载、中文目录里 —— 中文/空格路径会让后面的依赖装不上,
        而且报错很难懂。</li>
    <li>解压后目录里应该能看到 <code style="{_CODE}">app</code>、
        <code style="{_CODE}">config</code>、
        <code style="{_CODE}">tools</code>、
        <code style="{_CODE}">requirements.txt</code> 这几项。看不到就是解压错层了
        (压包套了一层文件夹,把里面那层提出来)。</li>
  </ul>
</div>

<div class=card>
  <h2>二、安装 Python 3.13(仅精简版)</h2>
  <ol style='padding-left:20px;line-height:1.9;margin:0'>
    <li>打开 <a href="https://www.python.org/downloads/" target="_blank"
        rel="noopener">python.org/downloads</a>,下载
        <b>Python 3.13 (64-bit)</b>。</li>
    <li>双击安装时,<b>务必勾选最下面的「Add python.exe to PATH」</b>,
        然后点 Install Now。这一步漏了,后面所有命令都会提示"不是内部或外部命令"。</li>
    <li>装完按 <code style="{_CODE}">Win + R</code> 输入
        <code style="{_CODE}">cmd</code> 回车,敲下面这行验证:</li>
  </ol>
  <pre style="{_PRE}">python --version</pre>
  <p class=mut>回 <code style="{_CODE}">Python 3.13.x</code> 就对了。回 3.14
  也能用;提示找不到命令 = PATH 没勾,重装一次并勾上。</p>
</div>

<div class=card>
  <h2>三、装运行依赖(两条命令,仅精简版)</h2>
  <p class=mut>在解压出来的目录里,<b>点一下地址栏,把路径删掉输入 cmd 回车</b>,
  就会在这个目录打开命令行(比 cd 切目录稳)。然后依次执行:</p>
  <pre style="{_PRE}">python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple</pre>
  <pre style="{_PRE}">python -m playwright install chromium</pre>
  <p class=mut>第一条装 Python 依赖(走清华镜像,国内快),约 3-8 分钟;
  第二条下载内置浏览器 chromium,约 1-3 分钟。
  两条都要<b>等它自己跑完回到提示符</b>再执行下一条。<br>
  若第二条卡在下载:先执行
  <code style="{_CODE}">set PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright</code>,
  再跑一次。</p>
</div>

<div class=card>
  <h2>四、填配置(仅精简版需要;完整版/一键版自动生成)</h2>
  <ol style='padding-left:20px;line-height:1.9;margin:0'>
    <li>把目录里的 <code style="{_CODE}">.env.example</code> 复制一份,
        改名为 <code style="{_CODE}">.env</code>(注意前面有个点,Windows 会提示
        "改扩展名可能导致不可用",点「是」)。</li>
    <li>生成加密密钥,把输出整行复制下来:</li>
  </ol>
  <pre style="{_PRE}">python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"</pre>
  <ol start="3" style='padding-left:20px;line-height:1.9;margin:0'>
    <li>用记事本打开 <code style="{_CODE}">.env</code>,填两项:</li>
  </ol>
  <pre style="{_PRE}">SECRET_KEY=上一步复制的那串
WEB_PASSWORD=自己设一个控制台登录口令</pre>
  <p class=mut>其余项不用动:<code style="{_CODE}">LICENSE_SERVER_URL</code>
  已填好。AI 额度两种来源:买矩阵套餐时软件卡自带每月额度;
  额外需要就到本站 <a href=/buy/aikey>购买独立 AI 额度</a>,拿到
  <code style="{_CODE}">wpk_</code> 开头的 key,填一行
  <code style="{_CODE}">LLM_KEY=wpk_你的key</code>。</p>
</div>

<div class=card>
  <h2>五、用卡密激活(完整版/一键版在设置页里填)</h2>
  <pre style="{_PRE}">python tools/license_activate.py --card 你的20位卡密</pre>
  <p class=mut>回「激活成功」即完成,一卡绑一台电脑。换电脑请先到本站
  <a href=/console>查询卡密</a> 里自助换绑(每卡 5 次),再在新机器上激活。</p>
</div>

<div class=card>
  <h2>五·补、AI 额度不够用?买独立 key</h2>
  <p class=mut>买矩阵套餐时,软件卡自带每月 100 万 token 额度;额度用完,
  到本站 <a href=/buy/aikey>购买独立 AI 额度</a>,付款后自动得到一个
  <code style="{_CODE}">wpk_</code> 开头的 key。<b>它和软件卡是两回事</b>:
  key 不绑机器码、不占软件授权,软件卡到期/换机都不影响它。</p>
  <ol style='padding-left:20px;line-height:1.9;margin:0'>
    <li>用记事本打开程序目录的 <code style="{_CODE}">.env</code>,加一行:
        <pre style="{_PRE}">LLM_KEY=wpk_付款后拿到的那串</pre></li>
    <li><code style="{_CODE}">LLM_VIA_LICENSE_SERVER=1</code> 保持默认,不要改;
        不需要填 <code style="{_CODE}">LLM_API_KEY</code>。</li>
    <li>保存后回到控制台点一次<b>「重启服务」</b>(看门狗 1–5 分钟自动拉起),
        AI 写作就会走这张 key 的额度。</li>
  </ol>
  <p class=mut>★ 填了 key 就优先用它;没填时走软件卡自带的额度
  (仅买的矩阵套餐卡有,后台手发的卡不含 AI)。
  key 的额度用完再到购买页续一份即可。</p>
</div>

<div class=card>
  <h2>六、启动</h2>
  <p class=mut><b>完整版/一键版:双击启动程序就行</b>,
  下面这条命令是精简版用的。</p>
  <pre style="{_PRE}">python -m app.main --all</pre>
  <p class=mut>看到服务启动日志后,浏览器打开
  <a href="http://127.0.0.1:9006" target="_blank" rel="noopener">http://127.0.0.1:9006</a>,
  输入第四步设的 <code style="{_CODE}">WEB_PASSWORD</code> 即可进控制台。<br>
  这个命令行窗口<b>不要关</b>,关掉服务就停了。想开机自动跑,按包内
  <code style="{_CODE}">docs/新机器部署.md</code> 第 6 节注册计划任务。</p>
</div>

<div class=card>
  <h2>七、控制台日常操作（加号 / 加网盘 / 风险 / 重启）</h2>
  <p class=mut>控制台地址 <a href="http://127.0.0.1:9006" target="_blank"
  rel="noopener">http://127.0.0.1:9006</a>,打开即是登录状态
  (手动安装的版本需输一次口令),日常就这几件事。
  老包里没有这一节,可到<a href=/guide/matrix/manual>新版教程</a>下载替换。</p>
  <ol style='padding-left:20px;line-height:1.9;margin:0'>
    <li><b>加平台号(贴吧/知乎/微博)</b>:「账号矩阵」顶部选平台、填备注、
        填<b>领域</b>(必填,如「考研资料」)、选出口 IP,点
        <b>「扫码登记(推荐)」</b> —— 一步到位:建号、绑出口、弹浏览器扫码、
        抓凭据、封印 UA 和出口。「登记空号」只是占位,还要再点卡片上的
        「扫码登录」才会活。手填 Cookie 只用于替换失效旧号。</li>
    <li><b>微博号显示「需重新授权」</b>:点号卡片上的「去重新授权」,
        登录后把回调地址里的 <code style="{_CODE}">code</code> 复制回来提交。</li>
    <li><b>加网盘号(百度/夸克/迅雷)</b>:「网盘账号池」选盘型、填备注,
        点<b>「扫码添加(推荐)」</b>,扫码后自动抓凭据、验活、进池。
        百度 <code style="{_CODE}">BDUSS</code>+<code style="{_CODE}">STOKEN</code>,
        夸克 <code style="{_CODE}">__puus</code>,迅雷只能扫码;填进去的值加密保存。</li>
    <li><b>看风险提醒</b>:控制台第一屏「养号与发帖风险」,上面是当前告警,
        下面是红线(贴吧/知乎每天 1 条、微博 5 条,养号时段别乱动)。照红线走。</li>
    <li><b>重启服务</b>:改了配置或续费后点「重启服务」,看门狗 1–5 分钟
        自动拉起。重启会中断正在跑的任务,避开发帖时间点再点。</li>
  </ol>
  <p class=mut>★ 扫码窗口开在<b>运行服务的那台电脑桌面</b>上;远程访问控制台
  时看不到窗口,要在服务电脑上操作。</p>
</div>

<div class=card>
  <h2>八、以后升级 / 换机</h2>
  <ul style='padding-left:20px;line-height:1.9;margin:0'>
    <li><b>升级</b>:下载新 zip 解压到<b>另一个目录</b>,把旧目录里的
        <code style="{_CODE}">.env</code> 和 <code style="{_CODE}">data</code>
        整个文件夹复制过去,再用新目录启动 —— 账号、任务、素材都在 data 里,
        不复制等于从零开始。</li>
    <li><b>换机</b>:老机器不用动数据;新机器照本篇装完,先到本站
        <a href=/console>查询卡密</a> 换绑,再激活。</li>
  </ul>
</div>

<div class=card>
  <h2>九、常见问题</h2>
  <table>
    <tr><td style="width:150px">提示「不是内部或外部命令」</td>
        <td>Python 没勾 PATH,重装并勾选;或改用
        <code style="{_CODE}">py -3.13</code> 代替 <code style="{_CODE}">python</code></td></tr>
    <tr><td>启动打印「本机未获授权」</td>
        <td>没激活 / 卡被禁用 / 系统时间被回拨,先联网重跑第五步激活</td></tr>
    <tr><td>打印「完整性自检失败」</td>
        <td>包内代码被改动过(杀毒误隔离也算),重新解压原始 zip;别改包内任何文件</td></tr>
    <tr><td>发帖报「拿不到动作令牌」</td>
        <td>授权服务器暂时连不上,等一会儿即可(6 小时内缓存自动兜底)</td></tr>
    <tr><td>AI 仿写不出内容</td>
        <td>先看 .env 里 <code style="{_CODE}">LLM_VIA_LICENSE_SERVER=1</code> 是否被改成 0;
        用独立 AI key 的,确认 <code style="{_CODE}">LLM_KEY=wpk_...</code> 填对且额度没用完,
        改完 .env 要重启服务;用卡密自带额度的,确认卡的有效期与额度</td></tr>
    <tr><td>发帖时弹出浏览器窗口</td>
        <td>正常现象。无头模式风控风险高,默认就是弹真窗</td></tr>
    <tr><td>9006 端口被占用</td>
        <td>上一份没关干净:任务管理器结束残留的 python 进程,或重启电脑</td></tr>
  </table>
  <p class=mut>还有解决不了的:加作者 QQ <b style="user-select:all">2228294664</b>
  (附软件名 + 报错截图),或发邮件到
  <a href="mailto:2228294664@qq.com">2228294664@qq.com</a>。</p>
  <p><a href=/product/matrix>&larr; 返回产品页</a> ·
     <a href=/downloads>下载中心</a> · <a href=/>授权中心</a></p>
</div>
""",
}


def _dl_ready(pid: str) -> bool:
    """该产品的安装包是否已就位(downloads 目录里有注册的文件)。"""
    fn = (_PRODUCTS.get(pid) or {}).get("dl") or ""
    return bool(fn) and (_PRODUCT_FILE_DIR / fn).is_file()


def _product_card(pid: str, p: dict) -> str:
    """首页产品卡:名称链到详情页,带功能摘要与下载/详情按钮。"""
    name, desc = _html.escape(p["name"]), _html.escape(p["desc"])
    dl_btn = (f'<a href=/dl/{pid} style="margin-left:12px">&darr; 下载安装包</a>'
              if _dl_ready(pid) else
              '<span class=mut style="margin-left:12px">(安装包整理中,可联系客服获取)</span>')
    return f"""
<div class=card>
  <h2><a href=/product/{pid}>{name}</a></h2>
  <p class=mut>{desc}</p>
  <p><a href=/product/{pid}>查看详细介绍 &rarr;</a>{dl_btn}</p>
</div>"""


@app.get("/")
def home():
    # 产品区由 _PRODUCTS 注册表生成 —— 以后加新软件只改注册表,门户自动带出
    cards = "".join(_product_card(pid, p) for pid, p in _PRODUCTS.items())
    body = f"""
<div class=card>
  <h1>软件授权中心</h1>
  <p class=mut>购买后获得卡密,下载对应客户端输入卡密即可激活,一卡绑定一台电脑。</p>
</div>
{cards}
<div class=card>
  <h2>已购卡密?</h2>
  <p><a href=/console>&rarr; 查询卡密状态 / 自助换绑</a></p>
  <p class=mut>换机请准备:卡密 + 原绑定电脑上「关于」页显示的机器码。</p>
</div>
<div class=card>
  <h2>公告 · 联系作者</h2>
  <p class=mut>
  · 作者 QQ:<b style="user-select:all">2228294664</b>
    (购买咨询、激活失败、换绑,直接加即可)<br>
  · BUG 反馈邮箱:<a href="mailto:2228294664@qq.com">2228294664@qq.com</a>
    (请注明软件名 + 问题现象截图,修复后会在本区公告)</p>
</div>
<div class=card>
  <h2>更多服务</h2>
  <p class=mut>
  · <a href=/downloads>下载中心</a>(全部软件安装包)<br>
  · <a href=/buy/aikey>购买独立 AI 额度</a>(wpk_ key,不绑软件)<br>
  · 使用教程 — <a href=/guide/matrix>看这里</a></p>
</div>
<div class=card>
  <h2>常见问题</h2>
  <p class=mut>
  · 卡密在哪里?— 购买成功后由卖家发送,请自行妥善保管。<br>
  · 能否多台电脑同时用?— 不能,一卡一机;共用会被自动标记并停用。<br>
  · 换电脑怎么办?— 在上方「自助换绑」操作,每张卡限 5 次;<br>
  &nbsp;&nbsp;原电脑已损坏无法提供机器码时,联系客服人工处理。</p>
</div>"""
    return _shell("软件授权中心", body)


@app.get("/product/{pid}")
def product_page(pid: str):
    """产品详情页:详细介绍 + 功能列表 + 使用流程 + 下载入口。"""
    p = _PRODUCTS.get(pid)
    if not p:
        return _err_page("产品不存在", 404)
    feats = "".join(f"<li style='margin:6px 0'>{_html.escape(f)}</li>"
                    for f in p.get("features", []))
    label1 = p.get("dl1_label") or "下载完整版(zip,免安装)"
    label2 = p.get("dl2_label") or "下载安装版(exe)"
    label3 = p.get("dl3_label") or "下载安装版(exe)"
    if _dl_ready(pid):
        btns = []
        if p.get("dl3") and (_PRODUCT_FILE_DIR / p["dl3"]).is_file():
            btns.append(
                f"<a class=good style='display:inline-block;padding:10px 22px;"
                f"border-radius:8px;text-decoration:none' "
                f"href=/dl/{pid}?ver=3>&darr; {_html.escape(label3)}</a>")
        btns.append(
            f"<a style='display:inline-block;padding:10px 22px;border-radius:8px;"
            f"text-decoration:none' href=/dl/{pid}>"
            f"&darr; {_html.escape(label1)}</a>")
        if p.get("dl2") and (_PRODUCT_FILE_DIR / p["dl2"]).is_file():
            btns.append(
                f"<a style='display:inline-block;padding:10px 22px;"
                f"border-radius:8px;text-decoration:none' "
                f"href=/dl/{pid}?ver=2>&darr; {_html.escape(label2)}</a>")
        btns.append(
            f"<a style='display:inline-block;padding:10px 22px;border-radius:8px;"
            f"text-decoration:none;border:1px solid #2f6fed' "
            f"href=/guide/{pid}>查看安装教程</a>")
        dl_html = "<p>" + " ".join(btns) + "</p>"
    else:
        dl_html = ("<p class=mut>安装包整理中 —— 可先联系客服获取最新版本。</p>"
                   f"<p><a href=/guide/{pid}>先看安装教程 &rarr;</a></p>")
    plans_html = ""
    if pid in _PLANS:
        has_ai = any(v.get("tokens") for v in _PLANS[pid].values())
        head = ("<th style='padding:6px 10px;text-align:left'>套餐</th>"
                "<th style='padding:6px 10px;text-align:left'>价格</th>"
                "<th style='padding:6px 10px;text-align:left'>时长</th>"
                + ("<th style='padding:6px 10px;text-align:left'>每月 AI 额度</th>"
                   if has_ai else ""))
        rows = ""
        for v in _PLANS[pid].values():
            ai = (f"<td style='padding:6px 10px'>"
                  f"{v['tokens'] / 10000:.0f} 万 tok(约 1000 篇)</td>"
                  if v.get("tokens") else "")
            rows += (f"<tr><td style='padding:6px 10px'>{v['name']}</td>"
                     f"<td style='padding:6px 10px'><b>{v['money']} 元</b></td>"
                     f"<td style='padding:6px 10px'>{v['days']} 天</td>{ai}</tr>")
        if pid == "aikey":
            note = ("<p class=mut>付款后自动发 <code>wpk_</code> key,填进 .env 的 "
                    "<code>LLM_KEY=</code> 即可;不绑机器码、不占软件授权。"
                    "<b>立即购买:<a href=/buy/aikey>去支付</a></b></p>")
        elif has_ai:
            note = ("<p class=mut>此套餐的软件卡自带每月 100 万 token 额度"
                    "(够仿写约 1000 篇),按自然月重置,有额度就不用另买 key;"
                    "额度用超了、或想要一份不绑软件卡的额度,可到"
                    "<a href=/buy/aikey>购买独立 AI 额度</a>(wpk_ key,"
                    "不绑软件、不绑机器码)。</p>")
        else:
            note = ""
        plans_html = f"""
<div class=card>
  <h2>价格</h2>
  <table style='border-collapse:collapse'><tr class=mut>{head}</tr>{rows}</table>
  {note}
</div>"""
    if pid == "aikey":
        flow_html = """<p class=mut>
  ① 点上方「去支付」,选套餐并付款<br>
  ② 付完页面直接显示 <code>wpk_</code> key(也可到
  <a href=/buy/aikey>订单查询</a>用订单号取回)<br>
  ③ 打开程序目录 .env,加一行 <code>LLM_KEY=wpk_你的key</code><br>
  ④ 回控制台点「重启服务」,AI 仿写即走这张 key 的额度</p>
  <p class=mut><b>不需要安装包、不需要卡密激活、不绑机器码。</b></p>"""
    else:
        flow_html = """<p class=mut>
  ① 购买获得卡密(20 位)<br>
  ② 下载安装包并解压,双击「启动」按提示初始化<br>
  ③ 首次启动输入卡密激活(绑定本机,一卡一机)<br>
  ④ 换电脑:在本站「查询卡密」里自助换绑(每卡 5 次)</p>""" + dl_html

    # 2026-12-04:口径定为「买软件送 100 万 token/月,不够再买 key」。
    # 包内 README 的「卡密自带额度、不用买 key」现在是对的,只是没写完
    # 「用完之后怎么办」—— 价格表下方已写明每月额度,这里只补后半句,不重复。
    ai_note = ("<p class=mut style='margin-bottom:0'>"
               "<b>额度用超了、或想要一份不绑软件卡的额度</b>:到 "
               "<a href=/buy/aikey>AI 写作额度</a> 买 <code>wpk_</code> key,"
               "填进程序目录 <code>.env</code> 的 <code>LLM_KEY=</code>,"
               "重启服务即生效。</p>"
               if pid == "matrix" else "")

    body = f"""
<div class=card>
  <h1>{_html.escape(p["name"])}</h1>
  <p class=mut>{_html.escape(p["long"])}</p>
</div>
<div class=card>
  <h2>功能一览</h2>
  <ul style='padding-left:20px;margin:0;line-height:1.6'>{feats}</ul>
</div>{plans_html}
<div class=card>
  <h2>使用流程</h2>
  {flow_html}{ai_note}
  <p><a href=/console>&rarr; 已有卡密?查询状态 / 换绑</a></p>
</div>
<div class=card>
  <p class=mut>遇到 BUG?联系作者 QQ:2228294664 或发邮件到
  <a href="mailto:2228294664@qq.com">2228294664@qq.com</a>(附软件名+截图)。
  <a href=/>&larr; 返回授权中心</a></p>
</div>"""
    return _shell(p["name"], body)


@app.get("/downloads")
def downloads_page():
    """下载中心:全部产品的安装包入口,就位的亮按钮。"""
    rows = ""
    for pid, p in _PRODUCTS.items():
        name = _html.escape(p["name"])
        if _dl_ready(pid):
            links = f"<a href=/dl/{pid}>&darr; 下载</a>"
            if p.get("dl3") and (_PRODUCT_FILE_DIR / p["dl3"]).is_file():
                links += (f"<br><a style='color:#1a7f37;font-size:12px' "
                          f"href=/dl/{pid}?ver=3>"
                          f"{_html.escape(p.get('dl3_label') or '安装版 exe')}</a>")
            if p.get("dl2") and (_PRODUCT_FILE_DIR / p["dl2"]).is_file():
                links += (f"<br><a style='color:#888;font-size:12px' "
                          f"href=/dl/{pid}?ver=2>"
                          f"{_html.escape(p.get('dl2_label') or '备用下载')}</a>")
            extra = (f"<br><a style='color:#0a58ca;font-size:12px' "
                      f"href='/guide/matrix/manual'>新版教程(2026-12-03,含独立 AI key)</a>"
                      if pid == "matrix" else "")
            rows += (f"<tr><td>{name}</td><td>{links}</td>"
                     f"<td><a href=/guide/{pid}>安装教程</a>{extra}</td></tr>")
        else:
            rows += (f"<tr><td>{name}</td>"
                     f"<td class=mut>安装包整理中</td>"
                     f"<td><a href=/guide/{pid}>安装教程</a></td></tr>")
    body = f"""
<div class=card>
  <h1>下载中心</h1>
  <p class=mut>安装包不含卡密,首次启动输入购买的卡密激活。
  不知道怎么装?每行右侧有<b>安装教程</b>,照着做即可。<br>
  <b>AI 额度</b>:每张软件卡每月送 100 万 token,自然月自动重置,不用另买 key;
  用超了到 <a href=/buy/aikey>AI 写作额度</a> 买 <code>wpk_</code> key 填
  <code>LLM_KEY=</code>。</p>
  <table>{rows}</table>
  <p><a href=/>&larr; 返回授权中心</a></p>
</div>"""
    return _shell("下载中心", body)


@app.get("/guide/matrix/manual")
def matrix_manual():
    """下载新版《安装教程.md》(2026-12-01,含控制台日常操作节),
    供老包用户替换包内旧教程。只认固定文件名,无目录穿越面。"""
    from fastapi.responses import FileResponse
    f = _PRODUCT_FILE_DIR / "矩阵系统-安装教程-20261201.md"
    if not f.is_file():
        return _err_page("教程整理中,请联系客服", 404)
    return FileResponse(f, filename="安装教程-20261201.md",
                        media_type="text/markdown; charset=utf-8")


@app.get("/guide/{pid}")
def guide_page(pid: str):
    """安装教程页(2026-11-25)。有专属教程用专属;没有就照实说"看包内说明",
    不假装有教程 —— 空教程比没有教程更伤。"""
    p = _PRODUCTS.get(pid)
    if not p:
        return _err_page("产品不存在", 404)
    body = _INSTALL_GUIDE.get(pid)
    if body is None:
        body = f"""
<div class=card>
  <h1>{_html.escape(p['name'])} · 安装教程</h1>
  <p class=mut>这款软件的安装步骤写在下载包内的说明文件里
  (README_交付 / 安装教程.md),解压后直接照着做;也可以加作者 QQ
  <b style="user-select:all">2228294664</b> 远程协助。</p>
  <p><a href=/dl/{pid}>&darr; 去下载</a> ·
     <a href=/product/{pid}>产品介绍</a> ·
     <a href=/downloads>&larr; 下载中心</a></p>
</div>"""
    return _shell(f"{p['name']} 安装教程", body)


@app.get("/dl/{pid}")
def dl(pid: str, request: Request, ver: int = 0):
    """下载安装包。文件名取自注册表(不收用户路径,无目录穿越面);
    文件没上传就是友好的「整理中」,不暴露服务器路径。
    2026-11-03:支持 ?ver=2 取第二下载项(dl2)。
    2026-11-26:支持 ?ver=3 取第三下载项(dl3,PC 安装包 exe)。
    2026-12-03:附加包(dl2/dl3)换包/下架期间回落到主包 —— 老链接不能 404,
    也别让人下到正在被替换的半截文件。"""
    if not _rate_ok(f"dl:{_client_ip(request)}", 20):
        return _err_page("下载过于频繁,请 1 分钟后再试", 429)
    p = _PRODUCTS.get(pid)
    if not p:
        return _err_page("产品不存在", 404)
    fn = (p.get("dl2") if ver == 2 else
          p.get("dl3") if ver == 3 else p.get("dl")) or ""
    f = _PRODUCT_FILE_DIR / fn if fn else None
    if (not f or not f.is_file()) and ver in (2, 3):
        # 附加包暂缺:回落到主包(同一个软件,客户拿到照样能装)
        fn = p.get("dl") or ""
        f = _PRODUCT_FILE_DIR / fn if fn else None
    if not f or not f.is_file():
        return _err_page(f"「{p['name']}」安装包整理中,请联系客服获取", 404)
    from fastapi.responses import FileResponse

    media = ("application/zip" if f.suffix.lower() == ".zip"
             else "application/octet-stream")
    return FileResponse(f, filename=f.name, media_type=media)


@app.get("/buy/aikey")
def buy_aikey(order_no: str = ""):
    extra = ""
    if order_no:
        try:
            with _db() as conn:
                r = conn.execute(
                    "SELECT status,plan,money,card_key FROM orders WHERE order_no=?",
                    (order_no,)).fetchone()
            if r:
                if r["status"] == "paid":
                    extra = ("<div class=card><h2>订单已完成 - 你的 AI key</h2>"
                             "<p style='font-family:monospace;font-size:17px;user-select:all'>"
                             + _html.escape(r["card_key"]) + "</p>"
                             "<p class=mut>填入 .env 的 <code>LLM_KEY=</code> 并重启服务。"
                             + _html.escape(r["card_key"][:8]) + "... </p></div>")
                else:
                    extra = ("<div class=card><p class=mut>订单 "
                             + _html.escape(order_no) + " 状态:"
                             + _html.escape(r["status"]) +
                             "。支付完成后刷新本页即可看到 key。</p></div>")
        except Exception:
            pass
    opts = ""
    for code, pp in _plans_for("aikey").items():
        opts += ('<label style="display:block;padding:8px 0">'
                 '<input type=radio name=plan value="' + code + '" '
                 'style="width:auto;margin:0 8px" '
                 + ('checked' if code == "monthly" else '') + '>'
                 '<b>' + _html.escape(pp["name"]) + '</b> · ' + pp["money"] + ' 元 · '
                 + str(pp["days"]) + ' 天 · 每月 '
                 + str(int(pp.get("tokens", 0)) / 10000) + ' 万 token</label>')
    body = """<div class=card>
  <h1>购买 AI 写作额度</h1>
  <p class=mut>独立 key,不绑软件、不绑机器码。付款后得到
  <code>wpk_</code> 开头的 key,填进程序目录 <code>.env</code> 的
  <code>LLM_KEY=</code> 即可,软件卡到期或换机都不影响它。</p>
</div>
<div class=card>
  <h2>选择套餐</h2>
  <form method=post action=/buy/aikey/order>
    """ + opts + """
    <p style='margin-top:10px'>支付方式:
      <select name=pay_type style="width:auto;padding:8px">
        <option value=alipay>支付宝</option>
        <option value=wxpay>微信支付</option>
      </select></p>
    <button type=submit>去支付</button>
  </form>
</div>
<div class=card>
  <h2>已付款?查订单取 key</h2>
  <form method=get action=/buy/aikey>
    <input name=order_no placeholder="订单号(付款后页面会显示)">
    <button style=background:#888>查 询</button>
  </form>
</div>""" + extra
    return _shell("购买 AI 额度", body)


@app.post("/buy/aikey/order")
async def buy_aikey_order(request: Request):
    form = await _form(request)
    ip = _client_ip(request)
    if not _rate_ok("aibuy:" + ip, 20):
        return _err_page("下单过于频繁,请稍后再试", 429)
    plan = str(form.get("plan") or "")
    if plan not in _plans_for("aikey"):
        return _err_page("未知套餐", 400)
    pay_type = str(form.get("pay_type") or "alipay")
    if pay_type not in ("alipay", "wxpay"):
        pay_type = "alipay"
    try:
        out = pay_order(PayOrderIn(plan=plan, machine_code="",
                                   product="aikey", pay_type=pay_type), request)
    except HTTPException as exc:
        return _err_page(str(exc.detail), exc.status_code)
    pay_url = str(out.get("pay_url") or "")
    if not pay_url.startswith("http"):
        return _err_page("支付平台未返回收银台地址,请联系客服", 502)
    return HTMLResponse(
        "<meta charset='utf-8'><body style='font-family:sans-serif;"
        "text-align:center;padding-top:60px'><h2>正在跳转收银台…</h2>"
        "<p>订单 " + _html.escape(str(out.get("order_no", ""))) + " · "
        + _html.escape(str(out.get("money", ""))) + " 元</p>"
        "<script>location.href=" + json.dumps(pay_url) + "</script>"
        "<p><a href=" + _html.escape(pay_url) + ">点此手动跳转</a></p></body>")


@app.get("/console")
def console_page():
    body = f"""
<div class=card>
  <h2>卡密状态查询 / 自助换绑</h2>
  <form method=post action=/console/lookup>
    <input name=card_key placeholder="请输入 20 位卡密" required
           autocomplete=off maxlength=40>
    <button type=submit>查 询</button>
  </form>
  <p class=mut>查询不含任何敏感信息;连续错误查询会被暂时限制。</p>
</div>"""
    return _shell("卡密查询", body)


@app.post("/console/lookup")
async def console_lookup(request: Request):
    ip = _client_ip(request)
    if not _rate_ok(f"clu:{ip}", 6):        # 防枚举:每 IP 6 次/分钟
        return _err_page("查询过于频繁,请 1 分钟后再试", 429)
    form = await _form(request)
    raw = str(form.get("card_key") or "").strip().lower()
    with _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (raw,)).fetchone()
        conn.commit()
    # 格式错 / 不存在 → 同一句话,防「试探出哪些卡是真的」
    if row is None or not _re.fullmatch(r"[0-9a-f]{20}", raw):
        return _err_page("卡密无效或不正确", 400)
    expired = bool(row["expires_at"]) and row["expires_at"] < _now()
    status_map = {"unused": "<span class=ok>未激活(可下载软件激活)</span>",
                  "active": "<span class=ok>使用中</span>",
                  "revoked": "<span class=bad>已停用,请联系客服</span>"}
    st = status_map.get(row["status"], row["status"])
    if row["status"] == "active" and expired:
        st = "<span class=bad>已过期,请续费</span>"
    left = max(0, 5 - int(row["reset_count"] or 0))
    pname = _PRODUCTS.get(row["product"] if "product" in row.keys()
                          else "", {}).get("name") or "未知产品"
    fx = row["fixed_expires"] if "fixed_expires" in row.keys() else ""
    if row["expires_at"]:
        valid_disp = _html.escape(row["expires_at"])
    elif fx:
        valid_disp = f"激活后有效期至 {fx[:10]}"
    else:
        valid_disp = f"激活后 {row['duration_days']} 天有效"
    rows = (f"<tr><td>所属软件</td><td>{_html.escape(pname)}</td></tr>"
            f"<tr><td>卡密</td><td>{_html.escape(raw)}</td></tr>"
            f"<tr><td>状态</td><td>{st}</td></tr>"
            f"<tr><td>有效期</td><td>{valid_disp}</td></tr>"
            f"<tr><td>剩余换绑次数</td><td>{left} / 5</td></tr>")
    rebind = ""
    if row["status"] == "active" and not expired:
        rebind = f"""
<h2 style=margin-top:22px>换机自助换绑</h2>
<p class=mut>需填写<b>当前已绑定电脑</b>的机器码(在软件「关于」页可查),
证明是本人在原机器旁操作。换绑后卡密退回未激活状态。</p>
<form method=post action=/console/rebind>
  <input type=hidden name=card_key value="{_html.escape(raw)}">
  <input type=hidden name=csrf value="{_csrf_new()}">
  <input name=machine_code placeholder="原绑定电脑的机器码" required
         autocomplete=off maxlength=80>
  <button type=submit>确认换绑</button>
</form>"""
    body = (f"<div class=card><h2>查询结果</h2><table>{rows}</table>"
            f"{rebind}</div>"
            f"<div class=card><a href=/console>&larr; 查其他卡密</a></div>")
    return _shell("查询结果", body)


@app.post("/console/rebind")
async def console_rebind(request: Request):
    ip = _client_ip(request)
    if not _rate_ok(f"crb:{ip}", 3):        # 每 IP 3 次/分钟
        return _err_page("操作过于频繁,请 1 分钟后再试", 429)
    form = await _form(request)
    raw = str(form.get("card_key") or "").strip().lower()
    mc = str(form.get("machine_code") or "").strip()
    if not _csrf_ok(str(form.get("csrf") or "")):
        return _err_page("页面已过期,请返回重新查询", 400)
    if not _re.fullmatch(r"[0-9a-f]{20}", raw):
        return _err_page("卡密无效或不正确", 400)
    with _lock, _db() as conn:
        row = conn.execute("SELECT * FROM cards WHERE key=?",
                           (raw,)).fetchone()
        if row is None:
            _audit(conn, raw, "rebind_denied", ip, "卡不存在")
            conn.commit()
            return _err_page("卡密无效或不正确", 400)
        _audit(conn, raw, "rebind_attempt", ip, f"mc={mc[:60]}")
        if row["status"] != "active":
            conn.commit()
            return _err_page("当前卡密状态不支持换绑", 400)
        # 双凭证:必须提供「当前已绑机器」的机器码,防纯持卡密者远程抢绑
        if not mc or row["machine_code"] != mc:
            conn.commit()
            return _err_page("机器码与当前绑定不一致,请在原绑定电脑的"
                             "软件「关于」页查看后重填", 403)
        n = int(row["reset_count"] or 0)
        if n >= 5:
            conn.commit()
            return _err_page("换绑次数已用完(5 次),请联系客服人工处理",
                             403)
        _freeze_expiry(conn, raw, row)
        conn.execute(
            "UPDATE cards SET status='unused', machine_code='',"
            " activated_at='', expires_at='', reset_count=? WHERE key=?",
            (n + 1, raw))
    body = (f"<div class=card><div class=good>换绑成功!"
            f"请在新电脑上用本卡密重新激活。</div>"
            f"<p class=mut>剩余换绑次数:{4 - n} / 5</p>"
            f"<a href=/console>&larr; 返回</a></div>")
    return _shell("换绑成功", body)


# ============ 管理后台(网页模式,2026-10-31) ============
# 浏览器里发卡/禁卡/解绑/查审计,替代命令行日常操作:
# - 登录=管理员密钥(LICENSE_ADMIN_KEY),登录后换成随机会话 Cookie
#   (HttpOnly+SameSite=Strict),密钥本身不进浏览器;
# - 登录每 IP 10 次/分钟,暴力试密钥当场 429;
# - 所有写操作带会话绑定 CSRF;管理页 no-store,不进浏览器缓存;
# - 新发的卡密只在结果页展示一次,与 CLI 语义一致;
# - /adminweb 不在公开门户放链接,知道路径才有入口。

_AW_SESS: dict[str, float] = {}      # 会话token -> 过期时间
_AW_CSRF: dict[str, str] = {}        # 会话token -> csrf
_AW_COOKIE = "lwsess"


def _aw_sess_new() -> str:
    t = secrets.token_urlsafe(32)
    _AW_SESS[t] = time.time() + 12 * 3600       # 12 小时
    _AW_CSRF[t] = secrets.token_urlsafe(24)
    if len(_AW_SESS) > 500:
        now = time.time()
        for k in [k for k, v in _AW_SESS.items() if v < now]:
            _AW_SESS.pop(k, None)
            _AW_CSRF.pop(k, None)
    return t


def _aw_sess_ok(request) -> str | None:
    t = request.cookies.get(_AW_COOKIE, "")
    exp = _AW_SESS.get(t, 0)
    if exp and exp > time.time():
        return t
    _AW_SESS.pop(t, None)
    _AW_CSRF.pop(t, None)
    return None


def _aw_resp(body, status: int = 200, request: Request = None,
             sess: str | None = None, clear_sess: bool = False):
    """body 可为 HTML 字符串或已构造的 Response;统一加 no-store/会话 Cookie。"""
    resp = body if isinstance(body, Response) else HTMLResponse(body, status)
    resp.headers["Cache-Control"] = "no-store"
    if sess:
        resp.set_cookie(_AW_COOKIE, sess, max_age=12 * 3600,
                        httponly=True, samesite="strict",
                        secure=bool(request and request.url.scheme == "https"))
    if clear_sess:
        resp.delete_cookie(_AW_COOKIE)
    return resp


def _aw_login_page(err: str = "") -> str:
    e = f'<div class=err>{_html.escape(err)}</div>' if err else ""
    return f"""
<div class=card style=max-width:380px;margin:80px auto>
  <h2>管理后台登录</h2>{e}
  <form method=post action=/adminweb/login>
    <input type=password name=key placeholder="管理员密钥" required autofocus>
    <button type=submit>登 录</button>
  </form>
  <p class=mut>连续错误会被暂时限制。</p>
</div>"""


def _aw_dash(body: str, csrf: str) -> str:
    return f"""
<div class=card>
  <div style=float:right><form method=post action=/adminweb/logout>
    <input type=hidden name=csrf value="{csrf}">
    <button style="background:#888;font-size:13px;padding:6px 14px">退出</button>
  </form></div>
  <h1>授权管理后台</h1>
</div>
{body}"""


def _aw_card_table(rows, csrf: str) -> str:
    trs = ""
    for r in rows:
        st = {"unused": "未激活", "active": "使用中",
              "revoked": "已停用"}.get(r["status"], r["status"])
        expired = bool(r["expires_at"]) and r["expires_at"] < _now()
        stc = "ok" if r["status"] == "active" and not expired else (
            "ok" if r["status"] == "unused" else "bad")
        if r["status"] == "active" and expired:
            st, stc = "已过期", "bad"
        fx = r["fixed_expires"] if "fixed_expires" in r.keys() else ""
        if r["expires_at"]:
            exp_disp = r["expires_at"]
        elif fx:
            exp_disp = f"激活后至 {fx[:10]}"
        else:
            exp_disp = f"激活后 {r['duration_days']} 天"
        flag = f"<span class=bad>{_html.escape(r['flag'])}</span>" if r["flag"] else "-"
        act = ""
        if r["status"] != "revoked":
            act = f"""<form method=post action=/adminweb/revoke style=display:inline>
              <input type=hidden name=csrf value="{csrf}">
              <input type=hidden name=card_key value="{r['key']}">
              <button style="background:#c0392b;font-size:12px;padding:3px 10px"
                onclick="return confirm('确定禁用 {r['key']} ?')">禁用</button></form>"""
        if r["status"] == "active":
            act += f"""<form method=post action=/adminweb/reset style=display:inline>
              <input type=hidden name=csrf value="{csrf}">
              <input type=hidden name=card_key value="{r['key']}">
              <button style="background:#888;font-size:12px;padding:3px 10px"
                onclick="return confirm('解绑后客户需重新激活,确定?')">解绑</button></form>"""
        trs += (f"<tr><td style=font-family:monospace>{r['key']}</td>"
                f"<td>{_html.escape((_PRODUCTS.get(r['product'] if 'product' in r.keys() else '', {}) or {}).get('name') or r['product'] if 'product' in r.keys() else '-')}</td>"
                f"<td class={stc}>{st}</td>"
                f"<td>{_html.escape(exp_disp)}</td>"
                f"<td style=max-width:120px;overflow:hidden;text-overflow:ellipsis>"
                f"{_html.escape((r['machine_code'] or '-')[:18])}</td>"
                f"<td>{_html.escape(r['last_ip'] or '-')}</td>"
                f"<td>{int(r['reset_count'] or 0)}</td>"
                f"<td>{flag}</td><td>{act}</td></tr>")
    return f"""<table>
<tr style=color:#888><td>卡密</td><td>产品</td><td>状态</td><td>到期</td>
<td>机器码</td><td>最近IP</td><td>换绑</td><td>标记</td><td>操作</td></tr>
{trs}</table>"""


def _aw_key_table(rows, csrf: str) -> str:
    """AI key 列表:与软件卡分开,不显示机器码(key 不绑机器)。"""
    trs = ""
    for r in rows:
        st = {"active": "生效中", "revoked": "已停用"}.get(r["status"], r["status"])
        expired = bool(r["expires_at"]) and r["expires_at"] < _now()
        stc = "bad" if (r["status"] == "revoked" or expired) else "ok"
        if r["status"] == "active" and expired:
            st = "已过期"
        quota = int(r["quota"] or 0)
        used = int(r["used"] or 0)
        q = "不限额" if quota == 0 else f"{used:,} / {quota:,}"
        exp = r["expires_at"] or "长期有效"
        act = ""
        if r["status"] != "revoked":
            act = f"""<form method=post action=/adminweb/key/revoke style=display:inline>
              <input type=hidden name=csrf value="{csrf}">
              <input type=hidden name=key value="{_html.escape(r['key'])}">
              <button style="background:#c0392b;font-size:12px;padding:3px 10px"
                onclick="return confirm('确定停用 AI key {_html.escape(r['key'])} ?')">停用</button></form>"""
        trs += (f"<tr><td style=font-family:monospace>{_html.escape(r['key'])}</td>"
                f"<td>{_html.escape(r['note'] or '-')}</td>"
                f"<td class={stc}>{st}</td><td>{q}</td>"
                f"<td>{_html.escape(exp)}</td><td>{act}</td></tr>")
    return f"""<table>
<tr style=color:#888><td>AI key</td><td>备注</td><td>状态</td>
<td>本月用量/额度</td><td>到期</td><td>操作</td></tr>
{trs or '<tr><td colspan=6>暂无 AI key</td></tr>'}</table>"""


@app.get("/adminweb")
def adminweb(request: Request):
    sess = _aw_sess_ok(request)
    if not sess:
        return _aw_resp(_shell("管理后台", _aw_login_page()))
    csrf = _AW_CSRF[sess]
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM cards ORDER BY rowid DESC LIMIT 200")]
        key_rows = [dict(r) for r in conn.execute(
            "SELECT key,note,status,quota,used,expires_at FROM api_keys"
            " ORDER BY rowid DESC LIMIT 100")]
    prod_opts = "".join(
        f'<option value="{_html.escape(pid)}">{_html.escape(p["name"])}</option>'
        for pid, p in _PRODUCTS.items())
    body = _aw_dash(f"""
<div class=card>
  <h2>发卡 · 软件卡密(激活软件、绑机器)</h2>
  <form method=post action=/adminweb/issue>
    <input type=hidden name=csrf value="{csrf}">
    <table>
      <tr><td>产品</td><td><select name=product style="width:100%;padding:8px">{prod_opts}</select></td></tr>
      <tr><td>数量</td><td><input name=n value=1 required pattern="[0-9]+" style="width:80px"></td></tr>
      <tr><td>有效期</td><td>
        <div style=margin-bottom:6px>
          <button type=button onclick="this.form.days.value=3" style="background:#888;font-size:12px;padding:4px 10px">3天</button>
          <button type=button onclick="this.form.days.value=7" style="background:#888;font-size:12px;padding:4px 10px">7天</button>
          <button type=button onclick="this.form.days.value=30" style="background:#888;font-size:12px;padding:4px 10px">月卡</button>
          <button type=button onclick="this.form.days.value=90" style="background:#888;font-size:12px;padding:4px 10px">季卡</button>
          <button type=button onclick="this.form.days.value=180" style="background:#888;font-size:12px;padding:4px 10px">半年</button>
          <button type=button onclick="this.form.days.value=365" style="background:#888;font-size:12px;padding:4px 10px">年卡</button>
          <button type=button onclick="this.form.days.value=3650;this.form.expire_date.value=''" style="background:#888;font-size:12px;padding:4px 10px">永久</button>
        </div>
        按天数 <input name=days value=30 required pattern="[0-9]+" style="width:80px;display:inline-block"> 天
        <span class=mut>(1~3650,从客户激活日起算)</span><br>
        或指定到期日 <input type=date name=expire_date style="width:auto;display:inline-block;padding:6px">
        <span class=mut>(填了它,天数被忽略,到期时间固定不随激活日变)</span>
      </td></tr>
      <tr><td>备注</td><td><input name=note placeholder="客户名/渠道(选填)" maxlength=120></td></tr>
    </table>
    <button type=submit>生成卡密</button>
  </form>
</div>
<div class=card>
  <h2>发 AI key · 独立 AI 额度(不买软件的客户)</h2>
  <form method=post action=/adminweb/key/issue>
    <input type=hidden name=csrf value="{csrf}">
    <table>
      <tr><td>数量</td><td><input name=n value=1 required pattern="[0-9]+" style="width:80px"></td></tr>
      <tr><td>每月额度</td><td><input name=quota value=1000000 required pattern="[0-9]+" style="width:130px">
        <span class=mut>(token 数;0=不限额)</span></td></tr>
      <tr><td>有效期</td><td>
        <button type=button onclick="this.form.days.value=30" style="background:#888;font-size:12px;padding:4px 10px">30天</button>
        <button type=button onclick="this.form.days.value=90" style="background:#888;font-size:12px;padding:4px 10px">季</button>
        <button type=button onclick="this.form.days.value=365" style="background:#888;font-size:12px;padding:4px 10px">年</button>
        <button type=button onclick="this.form.days.value=0" style="background:#888;font-size:12px;padding:4px 10px">长期</button>
        <input name=days value=30 required pattern="[0-9]+" style="width:80px;display:inline-block"> 天
        <span class=mut>(0=长期有效)</span></td></tr>
      <tr><td>备注</td><td><input name=note placeholder="客户名/渠道(选填)" maxlength=120></td></tr>
    </table>
    <button type=submit>生成 AI key</button>
    <p class=mut>客户在 .env 填 <code>LLM_VIA_LICENSE_SERVER=1</code> +
      <code>LLM_KEY=wpk_...</code> 即用;不查软件卡、不绑机器码。</p>
  </form>
  <h3 style=margin-top:20px>AI key 列表(最近 100 条)</h3>
  {_aw_key_table(key_rows, csrf)}
</div>
<div class=card>
  <h2>卡列表(最近 200 张)</h2>
  {_aw_card_table(rows, csrf)}
</div>

<div class=card>
  <h2>审计回查</h2>
  <form method=get action=/adminweb/events>
    <input name=card placeholder="输入卡密查该卡全部记录(留空看最新300条)">
    <button style=background:#888>查 询</button>
  </form>
</div>""", csrf)
    return _aw_resp(body, request=request)


@app.post("/adminweb/login")
async def adminweb_login(request: Request):
    ip = _client_ip(request)
    if not _rate_ok(f"awl:{ip}", 10):
        return _aw_resp(_shell("管理后台", _aw_login_page("尝试过于频繁,请 1 分钟后再试"), 429))
    form = await _form(request)
    key = str(form.get("key") or "")
    want = os.environ.get("LICENSE_ADMIN_KEY", "")
    if not want or not secrets.compare_digest(key, want):
        return _aw_resp(_shell("管理后台", _aw_login_page("密钥不正确"), 403))
    sess = _aw_sess_new()
    return _aw_resp(_shell("管理后台", "<script>location.href='/adminweb'</script>"),
                    request=request, sess=sess)


@app.post("/adminweb/logout")
async def adminweb_logout(request: Request):
    sess = _aw_sess_ok(request)
    if sess:
        form = await _form(request)
        if str(form.get("csrf") or "") == _AW_CSRF.get(sess, ""):
            _AW_SESS.pop(sess, None)
            _AW_CSRF.pop(sess, None)
    return _aw_resp(_shell("管理后台", _aw_login_page()), clear_sess=True)


@app.post("/adminweb/issue")
async def adminweb_issue(request: Request):
    sess = _aw_sess_ok(request)
    if not sess:
        return _aw_resp(_shell("管理后台", _aw_login_page(), 401))
    ip = _client_ip(request)
    if not _rate_ok(f"awa:{ip}", 60):
        return _err_page("操作过于频繁", 429)
    form = await _form(request)
    if str(form.get("csrf") or "") != _AW_CSRF.get(sess, ""):
        return _err_page("页面已过期,请返回重试", 400)
    product = str(form.get("product") or "matrix")
    if product not in _PRODUCTS:
        return _err_page("未知产品", 400)
    try:
        n = int(form.get("n") or 1)
    except ValueError:
        return _err_page("数量必须是数字", 400)
    expire_date = str(form.get("expire_date") or "").strip()
    if expire_date:
        # 指定到期日模式:到期时间固定,不随激活日漂移
        fixed = _norm_fixed(expire_date)
        if fixed is None:
            return _err_page("到期日期格式不正确", 400)
        if fixed <= _now():
            return _err_page("到期日期必须晚于现在", 400)
        days = 1                      # 占位,_issue_cards 会存 fixed_expires
        label = f"有效期至 {expire_date}"
    else:
        fixed = ""
        try:
            days = int(form.get("days") or 30)
        except ValueError:
            return _err_page("天数必须是数字", 400)
        if days >= 3650:
            label = "永久卡"
        else:
            label = f"{days} 天(自客户激活日起算)"
    note = str(form.get("note") or "")
    keys = _issue_cards(product, n, days, note, fixed)
    lis = "".join(
        f'<li style="font-family:monospace;font-size:16px;margin:6px 0">{k}</li>'
        for k in keys)
    pname = _PRODUCTS[product]["name"]
    body = (f"<div class=card><h2>发卡成功:{n} 张 {pname}"
            f"({label})</h2>"
            f"<div class=err>卡密只显示这一次,请立即复制保存!</div>"
            f"<ul style=line-height:1.9>{lis}</ul>"
            f"<a href=/adminweb>&larr; 返回后台</a></div>")
    return _aw_resp(body, request=request)


@app.post("/adminweb/key/issue")
async def adminweb_key_issue(request: Request):
    sess = _aw_sess_ok(request)
    if not sess:
        return _aw_resp(_shell("管理后台", _aw_login_page(), 401))
    ip = _client_ip(request)
    if not _rate_ok(f"awak:{ip}", 60):
        return _err_page("操作过于频繁", 429)
    form = await _form(request)
    if str(form.get("csrf") or "") != _AW_CSRF.get(sess, ""):
        return _err_page("页面已过期,请返回重试", 400)
    try:
        n = int(form.get("n") or 1)
        quota = int(form.get("quota") or 0)
        days = int(form.get("days") or 30)
    except ValueError:
        return _err_page("数量/额度/天数必须是数字", 400)
    keys, exp = _issue_api_keys(n, quota, days, str(form.get("note") or ""))
    lis = "".join(
        f'<li style="font-family:monospace;font-size:16px;margin:6px 0">{_html.escape(k)}</li>'
        for k in keys)
    qlabel = "不限额" if quota == 0 else f"每月 {quota:,} token"
    elabel = f"有效期至 {exp}" if exp else "长期有效"
    body = (f"<div class=card><h2>发 AI key 成功:{n} 张({qlabel},{elabel})</h2>"
            f"<div class=err>key 只显示这一次,请立即复制保存!</div>"
            f"<ul style=line-height:1.9>{lis}</ul>"
            f"<a href=/adminweb>&larr; 返回后台</a></div>")
    return _aw_resp(body, request=request)


@app.post("/adminweb/key/revoke")
async def adminweb_key_revoke(request: Request):
    sess = _aw_sess_ok(request)
    if not sess:
        return _aw_resp(_shell("管理后台", _aw_login_page(), 401))
    ip = _client_ip(request)
    if not _rate_ok(f"awak:{ip}", 60):
        return _err_page("操作过于频繁", 429)
    form = await _form(request)
    if str(form.get("csrf") or "") != _AW_CSRF.get(sess, ""):
        return _err_page("页面已过期,请返回重试", 400)
    key = str(form.get("key") or "")
    with _lock, _db() as conn:
        cur = conn.execute(
            "UPDATE api_keys SET status='revoked' WHERE key=?", (key,))
        if cur.rowcount:
            _audit(conn, key, "admin_key_revoke", ip, "网页后台停用 AI key")
    return _aw_resp(_err_page(f"已停用 {key}" if cur.rowcount
                              else "AI key 不存在", 200), request=request)


@app.post("/adminweb/revoke")
async def adminweb_revoke(request: Request):
    sess = _aw_sess_ok(request)
    if not sess:
        return _aw_resp(_shell("管理后台", _aw_login_page(), 401))
    ip = _client_ip(request)
    if not _rate_ok(f"awa:{ip}", 60):
        return _err_page("操作过于频繁", 429)
    form = await _form(request)
    if str(form.get("csrf") or "") != _AW_CSRF.get(sess, ""):
        return _err_page("页面已过期,请返回重试", 400)
    card = str(form.get("card_key") or "")
    with _lock, _db() as conn:
        cur = conn.execute("UPDATE cards SET status='revoked' WHERE key=?",
                           (card,))
        if cur.rowcount:
            _audit(conn, card, "admin_revoke", ip, "网页后台禁用")
    return _aw_resp(_err_page(f"已禁用 {card}" if cur.rowcount
                              else "卡密不存在", 200), request=request)


@app.post("/adminweb/reset")
async def adminweb_reset(request: Request):
    sess = _aw_sess_ok(request)
    if not sess:
        return _aw_resp(_shell("管理后台", _aw_login_page(), 401))
    ip = _client_ip(request)
    if not _rate_ok(f"awa:{ip}", 60):
        return _err_page("操作过于频繁", 429)
    form = await _form(request)
    if str(form.get("csrf") or "") != _AW_CSRF.get(sess, ""):
        return _err_page("页面已过期,请返回重试", 400)
    card = str(form.get("card_key") or "")
    ok, info = _do_reset(card, False, ip, "admin_reset")
    if ok is True:
        msg = f"已解绑 {card},客户可重新激活(累计第 {info} 次)"
    else:
        msg = f"解绑失败:{info}(如确认正常,可用命令行 reset --force)"
    return _aw_resp(_err_page(msg, 200), request=request)


@app.get("/adminweb/events")
def adminweb_events(request: Request, card: str = ""):
    sess = _aw_sess_ok(request)
    if not sess:
        return _aw_resp(_shell("管理后台", _aw_login_page(), 401))
    with _db() as conn:
        if card:
            rows = [dict(r) for r in conn.execute(
                "SELECT ts, card_key, kind, ip, detail FROM events"
                " WHERE card_key=? ORDER BY id DESC LIMIT 300", (card,))]
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT ts, card_key, kind, ip, detail FROM events"
                " ORDER BY id DESC LIMIT 300")]
    trs = "".join(
        f"<tr><td>{_html.escape(r['ts'])}</td>"
        f"<td style=font-family:monospace>{_html.escape(r['card_key'])}</td>"
        f"<td>{_html.escape(r['kind'])}</td><td>{_html.escape(r['ip'])}</td>"
        f"<td>{_html.escape(r['detail'] or '')}</td></tr>"
        for r in rows) or "<tr><td colspan=5>无记录</td></tr>"
    body = _aw_dash(f"""<div class=card>
  <h2>审计记录{("(卡 " + _html.escape(card) + ")") if card else "(最新300条)"}</h2>
  <table style=font-size:12.5px>
  <tr style=color:#888><td>时间</td><td>卡密</td><td>事件</td><td>IP</td><td>详情</td></tr>
  {trs}</table>
  <p><a href=/adminweb>&larr; 返回后台</a></p>
</div>""", _AW_CSRF[sess])
    return _aw_resp(body, request=request)
