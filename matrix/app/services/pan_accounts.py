# -*- coding: utf-8 -*-
"""★ 网盘账号池(2026-10-25)—— 盘满了换下一个。

## 为什么必须有它
百度 SVIP 过期后(已用 5.08TB > 免费 2TB)整账号写能力被锁:百度拒绝**一切**
转存(`errno=-32`,连 0 字节目录都拒)。旧实现只有 `.env` 里一份
`pan_baidu_cookie`,后果是整条转存链停摆 —— 750 条盘链全 `quota_hold`、
可用 0。而"再挂一个号就能接着搬"这件事,以前只能改 .env 重启。

## 边界(四条,别越界)
1. **只读配额**:查 `/api/quota`(百度),不转存、不删文件。
2. **只读配额**:查 `/api/quota`(百度)、`/1/clouddrive/member`(夸克),
   不转存、不删文件。
   ★ 2026-11-24 更正:本文原先断言"夸克没有配额接口",这是错的 —— 接口一直
   在,只是没人调。后果是夸克号永远"不知道",按"不知道 ≠ 满"被当**能装下**
   放行,#7 剩 138KB 还在接任务,白跑 478 次"容量不足"。现在已接上;
   接口不回数时仍走 `ok=False, blocked=False`(第 ㉗ 条:不知道不是满)。
3. cookie 是凭据:Fernet 加密落库;列表/日志只出**键名**与指纹,明文不出库
   (与 `views.py` 对账号 cookie 的边界一致)。
4. **`.env` 仍然认**:它等效于一个不在池里的号(`source="env"`)。池里已经有
   同一份 cookie 时按指纹去重,**不重复算** —— 否则同一份配额被查两次,
   界面上看起来像两个号,人被自己骗。

## 判定口径(与 `pan_bridge` 共用,不许各写一份)
- `candidates()` 排两轮:先"确定能装下"的,再"不知道"的。
  **不知道 ≠ 满**,拿不到配额照样放行(否则探针一抖,整条链就停摆)。
- 返回的每个候选都带 `cookie`:检查用 A 号、写用 B 号的话,
  "这个号还有空间"就成了空话。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import PanAccount
from app.infra.credentials import decrypt, encrypt
from app.services.pan_space import human_bytes
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 盘型白名单。三家都接了转存(迅雷 2026-10-25 接入,vendor/xunlei_transfer)。
KINDS = ("baidu", "quark", "xunlei")

#: `.env` 里对应的字段名(env 回退用)
ENV_FIELD = {"baidu": "pan_baidu_cookie", "quark": "pan_quark_cookie",
             "xunlei": "pan_xunlei_cred"}

#: 凭据里**必须**有的键(没有它就不是登录态,收下来 = 收一条永远失败的配置)。
#: 百度:`BDUSS` 是唯一的会话凭据(`STOKEN` 更稳但可缺)。
#: 夸克:`__puus`/`__pus` 是登录态;`__uid` 只做兜底识别。
#: 迅雷:**不是 cookie,是扫码得来的 JSON** —— `refresh_token` 换新 token、
#: `device_id` 参与签名,缺一个整条链都动不了(`captcha_token` 可缺,自取兜底)。
REQUIRED_KEYS: dict[str, tuple[tuple[str, ...], str]] = {
    "baidu": (("bduss",),
              "百度 cookie 里没有 BDUSS —— 这不是一个登录态"
              "(浏览器登录 pan.baidu.com 后复制完整 Cookie)"),
    "quark": (("__puus", "__pus", "__uid"),
              "夸克 cookie 里没有 __puus/__pus —— 这不是一个登录态"
              "(浏览器登录 pan.quark.cn 后复制完整 Cookie)"),
    "xunlei": (("refresh_token", "device_id"),
               "迅雷凭据里没有 refresh_token/device_id —— 跑 "
               "python tools/login_capture.py --platform xunlei_pan 扫码获取"
               "(它不是 cookie,是一段 JSON)"),
}

#: 配额缓存。key = `fingerprint(cookie)` → (查询时刻, quota_info)
#: TTL 10 分钟:配额不会秒变,但也不能永久缓存 —— 用户续费/清空间之后要能自己恢复。
_QUOTA_CACHE: dict[str, tuple[float, dict]] = {}
_QUOTA_TTL = 600.0

#: DB 里"被锁"这个快照的有效期。超过它就重新问一次平台 ——
#: 盘是会被搬空的,一个上周的 blocked 不该永久封掉这个号。
BLOCKED_TTL_H = 6.0


# ============================ cookie 规范化与展示 ============================

def normalize_cookie(raw: str) -> str:
    """把浏览器粘来的 cookie 收拾成一行。

    ★ 为什么必须收拾:从 DevTools 复制时经常带换行(每个键一行)、
      偶尔带 `Cookie:` 前缀、末尾多个分号。不收拾的后果不是报错,而是
      **指纹不同** ⇒ 同一份 cookie 被当成两个号(唯一键失效、配额查两遍)。
    """
    s = (raw or "").strip()
    if s.lower().startswith("cookie:"):
        s = s.split(":", 1)[1]
    s = s.replace("\r\n", ";").replace("\r", ";").replace("\n", ";")
    s = s.replace("\t", " ")
    s = re.sub(r";\s*;+", ";", s)
    parts = [p.strip() for p in s.split(";")]
    return "; ".join(p for p in parts if p)


def canonical_cred(raw: str) -> str:
    """迅雷凭据 JSON 规范化(键排序 + 紧凑)。指纹与唯一键都建在规范化后的串上 ——
    否则同一份凭据换个键序粘贴就变成"两个号"。不是合法 JSON 对象就抛 `ValueError`。"""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("迅雷凭据必须是一个 JSON 对象(不是 cookie)")
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def cookie_names(cookie: str) -> list[str]:
    """cookie/凭据里有哪些键(**只要键名**,值一律不读出来)。

    ★ 迅雷凭据是 JSON:按对象键取(排序后输出,`redact_cookie` 直接复用)。"""
    s = (cookie or "").strip()
    if s.startswith("{"):
        try:
            data = json.loads(s)
        except ValueError:
            return []
        return sorted(str(k) for k in data) if isinstance(data, dict) else []
    names: list[str] = []
    for part in normalize_cookie(cookie).split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        names.append(part.split("=", 1)[0].strip())
    return names


def fingerprint(cookie: str) -> str:
    """cookie 的稳定指纹(**与键顺序无关**)。唯一键 + 配额缓存索引都用它。"""
    parts = sorted(p.strip() for p in normalize_cookie(cookie).split(";") if p.strip())
    return hashlib.sha1(";".join(parts).encode("utf-8")).hexdigest()[:16]


def detect_kind(cookie: str) -> str:
    """从凭据内容猜盘型(批量粘贴时省一列)。猜不出返回空串。

    ★ 只按**键名**猜,不看值 —— 值是凭据,不该被拿来做判断依据再写进日志。
    """
    names = {n.lower() for n in cookie_names(cookie)}
    if "bduss" in names:
        return "baidu"
    if names & {"__puus", "__pus"}:
        return "quark"
    if "refresh_token" in names:
        return "xunlei"
    return ""


def redact_cookie(cookie: str) -> str:
    """脱敏展示:`BDUSS=***; STOKEN=***`(迅雷 JSON 凭据 = 键名列表)。**值一个字符都不出**。"""
    names = cookie_names(cookie)
    if not names:
        return "(空)"
    # ★ 头 8 个(2026-10-25):迅雷凭据 6 个键,截 4 个会把 refresh_token 藏进
    #   "等 N 项"里 —— 脱敏列表的价值就是"哪些键在",藏了等于没列。
    head = "; ".join(f"{n}=***" for n in names[:8])
    return head + (f" 等 {len(names)} 项" if len(names) > 8 else "")


def read_cookie(row: PanAccount) -> str:
    """取这一行的 cookie 明文(解不开返回空串)。**唯一的解密入口** ——
    别让各处自己去 `decrypt(row.cookie_blob)`,那样"解不开"的处理迟早分叉。"""
    return decrypt(row.cookie_blob or "") if row is not None else ""


def tag_of(row: PanAccount) -> str:
    """账号在 `pan_files.path` 里的标签。**必须和 `sync_pan(tag=)` 同一口径**
    (`sync_stale_pans` 用的是 `a.label or f"pan{a.id}"`),否则查不到人。"""
    return (row.label or f"pan{row.id}") if row is not None else ""


def cookie_for_tag(db: Session, kind: str, tag: str) -> str:
    """按索引标签取**持有该文件的号**的 cookie;没有就空串。

    ★ 为什么不能"随便拿一个号去建链"(2026-11-25 实测):文件在 `[pan8]`、
      拿 #2 的 cookie 去 `/share/pset` → `errno=-3 文件已被删除或移动`。
      这个错误和"资源真没了"同形,于是排查会一路走到"盘里没这文件"的
      错误结论,而真相只是用错了号。
    """
    if not tag:
        return ""
    for row in db.scalars(select(PanAccount).where(
            PanAccount.kind == kind, PanAccount.enabled.is_(True))).all():
        if tag_of(row) == tag:
            return read_cookie(row)
    return ""


def validate(kind: str, cookie: str) -> str:
    """校验并返回规范化后的凭据。不合格抛 `ValueError`(文案能指导人改)。"""
    k = (kind or "").strip().lower()
    if k not in KINDS:
        raise ValueError(f"盘型只能是 {' / '.join(KINDS)}")
    if k == "xunlei":
        # 迅雷凭据是 JSON:走规范化(键排序),不是 cookie 那套分号拼接
        try:
            ck = canonical_cred(cookie)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "迅雷凭据不是合法 JSON —— 它**不是 cookie**,用 "
                "python tools/login_capture.py --platform xunlei_pan 扫码生成,"
                "或粘登录脚本输出的那段 JSON") from exc
    else:
        ck = normalize_cookie(cookie)
        if not ck:
            raise ValueError("cookie 是空的 —— 浏览器登录网盘后 F12 复制完整 Cookie")
    need, why = REQUIRED_KEYS[k]
    names = {n.lower() for n in cookie_names(ck)}
    missing = [n for n in need if n not in names]
    if k == "xunlei":
        # ★ 迅雷的必需键是"**全部都要**"(refresh_token+device_id 缺一不可)——
        #   cookie 那套"任一在就算登录态"的交集判据对它不成立:只有
        #   refresh_token 也过得了 JSON 检查,但签名没有 device_id,
        #   整条转存链一动就挂。缺什么要**点名**(文案能直接照着补)。
        if missing:
            raise ValueError(f"迅雷凭据缺 {'/'.join(missing)} —— {why}")
    elif not (names & set(need)):
        raise ValueError(why)
    return ck


# ============================ 池 ============================

@dataclass
class Cred:
    """池里的一条凭据。`account_id=None` = 来自 `.env` 的那条(不在池里)。"""
    kind: str
    label: str
    cookie: str
    account_id: int | None = None
    source: str = "pool"          # pool / env

    @property
    def short(self) -> str:
        return f"{self.kind}/{self.label or ('#' + str(self.account_id))}"


def pool(db: Session | None, kind: str | None = None,
         st: Settings | None = None, include_disabled: bool = False) -> list[Cred]:
    """当前**可用**的凭据,池在前、`.env` 兜在后(按指纹去重)。

    `db=None` 时只认 `.env` —— 这是给"手上没有会话"的只读调用点用的,
    但要清楚它**看不到池子**(`primary_cookie` 会自己开一个短会话,别用它)。
    """
    st = st or get_settings()
    out: list[Cred] = []
    seen: set[str] = set()
    if db is not None:
        q = select(PanAccount).order_by(PanAccount.id)
        if kind:
            q = q.where(PanAccount.kind == kind)
        for row in db.scalars(q).all():
            if not row.enabled and not include_disabled:
                continue
            ck = decrypt(row.cookie_blob)
            if not ck:
                # ★ 解不开 = `secret_key` 换过。**不许静默跳过** —— 那会让
                #   "这个号明明在池里,转存却说没 cookie"变成一个查不出的谜。
                logger.warning("网盘账号 #%s 的 cookie 解不开(secret_key 变过?)"
                               " —— 请重新添加", row.id)
                continue
            seen.add(fingerprint(ck))
            out.append(Cred(row.kind, row.label or f"#{row.id}", ck,
                            row.id, "pool"))
    for k, attr in ENV_FIELD.items():
        if kind and k != kind:
            continue
        raw = getattr(st, attr, "") or ""
        # ★ 迅雷凭据是 JSON:只 strip,不走那套 cookie 的分号规范化(会拆坏 JSON)
        ck = raw.strip() if k == "xunlei" else normalize_cookie(raw)
        if not ck or fingerprint(ck) in seen:
            continue
        seen.add(fingerprint(ck))
        out.append(Cred(k, ".env", ck, None, "env"))
    return out


def _session():
    from app.db.database import get_session_factory

    return get_session_factory()()


def primary_cookie(kind: str, st: Settings | None = None,
                   db: Session | None = None) -> str:
    """该盘型"手上任意一条能用的 cookie"(只读用途:列目录/读分享/验活)。

    ★ 只读操作不挑账号:哪条都一样(读的是**别人的**分享或本方目录树)。
      需要"写"的地方(转存)必须走 `candidates()`,那里才看剩余空间。
    ★ 没有会话时自己开一个短会话读池 —— 这条让 `pan_library` /
      `link_audit` / `pan_check` 不必为了多号池改签名(改签名会连带
      改掉测试里所有打桩点,那是把风险从"读不到池"换成"桩形状不对")。
    """
    st = st or get_settings()
    if db is not None:
        rows = pool(db, kind, st)
        return rows[0].cookie if rows else ""
    try:
        with _session() as s:
            rows = pool(s, kind, st)
            return rows[0].cookie if rows else ""
    except Exception as exc:  # noqa: BLE001 - 库还没建好时退回 env
        logger.warning("读网盘账号池失败(退回 .env):%s", exc)
        return normalize_cookie(getattr(st, ENV_FIELD.get(kind, ""), "") or "")


def has_cookie(db: Session | None, kind: str, st: Settings | None = None) -> bool:
    """该盘型有没有任何一条可用 cookie(池或 .env)。"""
    return bool(pool(db, kind, st or get_settings()))


# ============================ 待转存口径 ============================

def waiting(db: Session, kind: str) -> int:
    """这个盘型还有多少条链**等着搬**(pending / failed 可重试)。

    ★ 口径放在这里而不是 API 层:页面上的"加了号之后有多少条能搬"和
      删最后一个号时的"这些链会整轮跳过"必须是**同一个数**。两处各写一份
      `select(func.count())`,今天一致、半年后必然分叉(架构审查 P0 第①条)。
    ★ 只数 `pending/failed`:其余状态(`done/reused/duplicate/skipped/
      space_short/unsupported`)加了号也不会自己动,算进来就是虚数。
    """
    from app.db.models import PanLink

    return int(db.scalar(select(func.count()).select_from(PanLink).where(
        PanLink.kind == kind,
        PanLink.status.in_(("pending", "failed")))) or 0)


def waiting_by_kind(db: Session) -> dict:
    """按盘型给出待转存条数(三个盘型都有一格,0 也要出现)。"""
    return {k: waiting(db, k) for k in KINDS}


# ============================ 配额 ============================

def quota_for(cookie: str, st: Settings | None = None,
              timeout: float = 30.0, force: bool = False,
              kind: str = "baidu",
              account_id: int | None = None) -> dict:
    """查这个号的配额(**带 10 分钟缓存**),归一成统一形状:
    `{"ok","total","used","left","blocked","reason"}`。

    ★ 单一入口:以前 `pan_bridge.quota_state` 自己持有一份缓存,现在多号池
      要按 cookie 逐个查 —— 两份缓存必然出现"池里说满了、转存说没满"。
      缓存 key 是指纹,与 DB 唯一键同源。
    ★ 查不到 → `ok=False` 且 **blocked=False**:不知道 ≠ 满(第 ㉗ 条同族)。
    ★ 2026-10-25 加 `kind`:迅雷的配额接口形状不同(usage/limit),在这里
      **归一** —— 挑号/容量/自检下游全部复用同一套判据,不各写一份换算。
    """
    fp = fingerprint(cookie)
    now = time.time()
    hit = _QUOTA_CACHE.get(fp)
    if hit and not force and (now - hit[0]) < _QUOTA_TTL:
        return hit[1]
    if kind == "xunlei":
        info = _xunlei_quota(cookie, fresh=force, account_id=account_id)
    elif kind == "quark":
        info = _quark_quota(cookie)
    else:
        from vendor.baidupan_transfer import quota_info

        info = quota_info(cookie, timeout=timeout)
    _QUOTA_CACHE[fp] = (now, info)
    return info


def _quark_quota(cookie: str) -> dict:
    """夸克配额 → 统一形状(2026-11-24 补)。

    ★ 模块头那句"夸克没有配额接口"是错的:`/1/clouddrive/member` 一直回
      `total_capacity`/`use_capacity`。没有它,夸克号在池里永远是"不知道"——
      按"不知道 ≠ 满"的纪律当**能装下**放行,于是 #7 剩 **138KB** 时
      还在接转存任务,实测白跑 478 次(每次都把整个分享协议栈跑完才报错)。
      查得到就必须查:能装下是结论,不是猜测。
    ★ 仍然守第 ㉗ 条:接口不回数 ⇒ `ok=False` 且 `blocked=False`(不知道 ≠ 满)。
    """
    from vendor.quark_transfer import QuarkTransfer

    try:
        return QuarkTransfer(cookie).quota_info()
    except Exception as exc:  # noqa: BLE001 - 探针抖动不许停链
        return {"ok": False, "blocked": False, "reason": f"配额接口异常:{type(exc).__name__}",
                "total": 0, "used": 0, "left": 0}


def _xunlei_quota(cred_json: str, fresh: bool = False,
                  account_id: int | None = None) -> dict:
    """迅雷配额 → 统一形状。拿不到 ⇒ `ok=False`(**不知道 ≠ 满**)。

    ★ 迅雷没有"账号被锁"的探针形态 ⇒ `blocked` 恒 False;"空间不足"只能靠
      转存时平台回的 `file_space_not_enough`(pan_bridge 按号置锁,同百度 -32)。
    ★ 2026-11-06 夜测修:DB 里的凭据 JSON 是**裸 dict**,没有 vendor 用来
      寻址的 `_cookie_key` ⇒ vendor 的 `_file_key` 回退默认 key `"xunlei"`
      ⇒ 探针去加载 **.env 里那份旧凭据**(refresh_token 早就 invalid_grant)
      ⇒ 配额查询每 30 分钟刷一条 RuntimeError,且**池号(如 #10)的配额从未
      被成功探过**(`ok=False` 被当"不知道"放行,不致命但全瞎)。
      修法:调用方知道自己查的是池里哪一行,把 `_cookie_key` 盖回凭据,
      vendor 的寻址/缓存键/重读(`_fresh_cred`)就全部落在正确账号上。
    """
    from vendor import xunlei_transfer as _xt

    try:
        cred = json.loads(cred_json) if (cred_json or "").strip().startswith("{") else {}
    except ValueError:
        cred = {}
    if not isinstance(cred, dict) or not cred.get("refresh_token"):
        return {"ok": False, "reason": "凭据不是合法 JSON 或缺 refresh_token"}
    if account_id:
        cred["_cookie_key"] = f"xunlei#{account_id}"
    try:
        raw = _xt.quota_info(cred, fresh=fresh) or {}
    except Exception as exc:  # noqa: BLE001 - 探针抖动不许停链
        return {"ok": False, "reason": f"配额接口异常:{type(exc).__name__}"}
    if not raw:
        return {"ok": False, "reason": "配额接口没回数据(凭据可能失效,重新扫码)"}
    limit = int(raw.get("limit") or 0)
    usage = int(raw.get("usage") or 0)
    if not limit:
        return {"ok": False, "reason": "配额 limit 为空"}
    return {"ok": True, "total": limit, "used": usage,
            "left": max(0, limit - usage), "blocked": False, "reason": ""}


def block_row(db: Session | None, cookie: str, reason: str,
              account_id: int | None = None) -> None:
    """把这一行**落库**标成"被锁"(面板上要看得见是哪个号被锁了)。

    ★ 为什么内存缓存不够(2026-10-25 冒烟抓到):`mark_blocked` 只改
      `_QUOTA_CACHE`,进程重启/换轮次就没了,而**面板读的是 DB 行** ——
      于是"这个号明明刚被百度拒过,界面上还是一片绿",人看不出该续费哪个号。
      缓存和落库是两件事:缓存省请求,落库才叫**记账**。
    ★ 绝不许外抛:这是记账副产物,失败只 warning(它跑在转存主路径上)。
    """
    if db is None or not cookie:
        return
    try:
        row = _row_by_cred(db, cookie, account_id)
        if row is None:
            return
        row.blocked = True
        row.blocked_reason = (reason or "空间不足")[:255]
        row.checked_at = datetime.now()
        db.add(row)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 记账是副产物
        logger.warning("网盘账号置锁失败(不影响转存):%s", exc)
        db.rollback()


def mark_blocked(cookie: str, reason: str) -> None:
    """把这份 cookie 的配额缓存置 blocked(依据是**平台自己回的错误**,
    比再查一次 `/api/quota` 更可信,也省一次请求)。"""
    if not cookie:
        return
    _QUOTA_CACHE[fingerprint(cookie)] = (time.time(), {
        "ok": True, "blocked": True, "reason": (reason or "空间不足")[:180]})


def forget(cookie: str) -> None:
    """丢掉这份 cookie 的缓存(号被删/被换掉时用)。"""
    _QUOTA_CACHE.pop(fingerprint(cookie), None)


def _blocked_fresh(row: PanAccount) -> bool:
    if not row.blocked:
        return False
    if row.checked_at is None:
        return True
    age_h = (datetime.now() - row.checked_at).total_seconds() / 3600
    return age_h < BLOCKED_TTL_H


def candidates(db: Session, kind: str, st: Settings | None = None,
               need: int | None = None, n: int = 2) -> tuple[list[tuple[Cred, dict]], str]:
    """按"能装下"优先挑号。返回 `(候选列表, 全都不行时的原因)`。

    排序口径(**三轮**,顺序不能反):
      ① **确定能写**:配额查得到、没被锁、`need` 装得下;
      ② **不知道**:配额查不到(探针抖了/接口没回数);
      ③ **确定装不下**:配额查得到但 `need > left`。
    被锁的**进不了候选**,原因逐条收集供人看
    ("A 号:装不下 需 6.88TiB/剩 6.04TiB")—— 只回一句"没有可用账号"
    等于让人自己去猜是哪个号、为什么。

    ★ 为什么"装不下"还要当候选(第③轮):它区分的是**两种完全不同的处置**——
      "所有号都装不下这个包" ⇒ 这条链是 `space_short`(不是失败、不消耗重试、
      清盘/换号后能搬);"所有号都被锁" ⇒ `quota_hold`(整轮不写盘)。
      把两者混成一句"没有可用账号",用户会去查一个不存在的问题。
    """
    st = st or get_settings()
    creds = pool(db, kind, st)
    if not creds:
        return [], f"没有可用的 {kind} 账号 —— 控制台「网盘账号池」里加一个" \
                   f"(或把 cookie 写进 .env)"
    sure: list[tuple[Cred, dict]] = []
    unknown: list[tuple[Cred, dict]] = []
    too_big: list[tuple[Cred, dict]] = []
    why: list[str] = []
    for c in creds:
        info: dict = {}
        if kind in ("baidu", "xunlei", "quark"):
            # 三家都有配额接口(迅雷/夸克的形状在 quota_for 里归一),同一套三轮判据。
            # ★ 2026-11-24 把 quark 并进来:以前夸克走"只看 DB 快照"的分支,
            #   而夸克的 blocked 从没被置过 ⇒ 永远落进"确定能写"那一轮。
            #   #7 剩 138KB 还是首选号,478 次转存全砸在"容量不足"上。
            info = quota_for(c.cookie, st, kind=kind, account_id=c.account_id)
            if not info.get("ok"):
                unknown.append((c, info))
                why.append(f"{c.short}:配额查不到({(info.get('reason') or '')[:40]})")
                continue
            if info.get("blocked"):
                why.append(f"{c.short}:被锁({(info.get('reason') or '')[:60]})")
                _remember_quota(db, c.cookie, info, account_id=c.account_id)
                continue
            left = info.get("left")
            if need and left and int(need) > int(left):
                why.append(f"{c.short}:装不下(需 {human_bytes(need)} / "
                           f"剩 {human_bytes(left, ref=need)})")
                _remember_quota(db, c.cookie, info, account_id=c.account_id)
                too_big.append((c, info))
                continue
            _remember_quota(db, c.cookie, info, account_id=c.account_id)
            sure.append((c, info))
        else:
            # 其它盘型(将来接的):没有配额接口,只能看 DB 里那条快照
            row = db.get(PanAccount, c.account_id) if c.account_id else None
            if row is not None and _blocked_fresh(row):
                why.append(f"{c.short}:{row.blocked_reason or '容量不足'}"[:120])
                continue
            sure.append((c, info))
    out = (sure + unknown + too_big)[:max(1, n)]
    return out, "; ".join(why)


def pick(db: Session, kind: str, st: Settings | None = None,
         need: int | None = None) -> tuple[Cred | None, dict, str]:
    """挑一个号:`(凭据|None, 配额详情, 原因)`。"""
    cands, why = candidates(db, kind, st, need=need, n=1)
    if not cands:
        return None, {}, why
    cred, info = cands[0]
    return cred, info, ""


def _row_by_cred(db: Session, cookie: str,
                 account_id: int | None = None) -> PanAccount | None:
    """按凭据找池行:优先 `account_id`(行 id,**轮换后仍稳定**),指纹兜底。

    ★ 为什么不能只按指纹(2026-10-25):迅雷的 `refresh_token` 会**轮换**,轮换
      写回后 blob 变了 ⇒ 指纹也变了 —— 转存中途置锁/记账若按旧指纹找行就
      **找不到**,而"找不到"不报错,只是悄悄没记账。行 id 永不变,优先用它。
    """
    if db is None:
        return None
    if account_id:
        row = db.get(PanAccount, account_id)
        if row is not None:
            return row
    if not cookie:
        return None
    return db.scalars(select(PanAccount).where(
        PanAccount.cookie_fp == fingerprint(cookie))).first()


def _remember_quota(db: Session, cookie: str, info: dict,
                    account_id: int | None = None) -> None:
    """把这次配额查询的结果写回池里那一行(界面上要看得见"这个号还剩多少")。

    ★ 只在**变化足够大**或"被锁状态翻转"时写:每轮每条链都写一次,
      在 WAL 下也是白烧磁盘 —— 而这个数字一小时内不会有用到 1% 的精度。
    """
    if db is None or not info.get("ok"):
        return
    row = _row_by_cred(db, cookie, account_id)
    if row is None:
        return
    total = int(info.get("total") or 0)
    left = int(info.get("left") or 0)
    blocked = bool(info.get("blocked"))
    if (not blocked and row.blocked == blocked
            and row.checked_at is not None
            and abs(left - int(row.quota_left or 0)) <= max(1, total // 200)
            and (datetime.now() - row.checked_at).total_seconds() < 3600):
        return
    row.blocked = blocked
    row.blocked_reason = (info.get("reason") or "")[:255]
    row.quota_total = total
    row.quota_used = int(info.get("used") or 0)
    row.quota_left = left
    row.checked_at = datetime.now()
    db.add(row)
    db.commit()


# ============================ 记账 ============================

def credit(db: Session, cookie: str, ok: bool, reason: str = "",
           account_id: int | None = None) -> None:
    """这个号搬成/失败了一条。**绝不许外抛**(记账失败不该带崩转存)。"""
    if db is None or not cookie:
        return
    try:
        row = _row_by_cred(db, cookie, account_id)
        if row is None:
            return
        if ok:
            row.done_count = int(row.done_count or 0) + 1
            row.blocked = False
            row.blocked_reason = ""
        else:
            row.fail_count = int(row.fail_count or 0) + 1
            if reason:
                row.blocked_reason = reason[:255]
        db.add(row)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 记账是副产物
        logger.warning("网盘账号记账失败(不影响转存):%s", exc)
        db.rollback()


# ============================ 增删改查(给 API 用) ============================

def add(db: Session, kind: str, cookie: str,
        label: str = "") -> tuple[PanAccount, bool]:
    """加一个号。返回 `(行, 是不是早就有了)`。

    ★ 去重按指纹:同一份 cookie 换个键顺序/换行重新粘一遍 ⇒ `existed=True`,
      **不再新建一行**(否则同一个号两条记录,配额查两遍,界面上像两个号)。
    ★ 但**不同 cookie 的同一个号**(重新登录换了 BDUSS)是两条记录 ——
      没法在不解密比对 uid 的前提下识别,所以列表里要显示键名+添加时间,
      让人自己看出"这是那个号的新凭据",旧的那条删掉。
    """
    ck = validate(kind, cookie)
    k = kind.strip().lower()
    fp = fingerprint(ck)
    row = db.scalars(select(PanAccount).where(
        PanAccount.kind == k, PanAccount.cookie_fp == fp)).first()
    if row is not None:
        return row, True
    row = PanAccount(kind=k, label=(label or "").strip()[:64],
                     cookie_fp=fp, cookie_blob=encrypt(ck))
    db.add(row)
    db.commit()
    return row, False


def probe(db: Session, row: PanAccount, st: Settings | None = None) -> dict:
    """测这一个号:**三家都查配额**(百度/迅雷/夸克),结果写回行。"""
    st = st or get_settings()
    ck = decrypt(row.cookie_blob)
    if not ck:
        return {"ok": False, "blocked": row.blocked,
                "reason": "库里这条 cookie 解不开(secret_key 换过?)—— 请重新添加"}
    if row.kind in ("baidu", "xunlei", "quark"):
        info = quota_for(ck, st, timeout=12.0, force=True, kind=row.kind,
                         account_id=row.id)
        if info.get("ok"):
            row.blocked = bool(info.get("blocked"))
            row.blocked_reason = (info.get("reason") or "")[:255]
            row.quota_total = int(info.get("total") or 0)
            row.quota_used = int(info.get("used") or 0)
            row.quota_left = int(info.get("left") or 0)
            row.checked_at = datetime.now()
            db.add(row)
            db.commit()
        else:
            # ★ 2026-11-06 夜测修:查不到配额也要**如实记账**。以前这条分支
            #   什么都不写 —— 行上的 checked_at/blocked_reason 停在最后一次
            #   成功(可能是几天前),面板一片假绿,人看不出这个号的凭据早已
            #   砖死(实证:迅雷#10 refresh_token 11-05 中午就 invalid_grant,
            #   行上还挂着 09:44 的旧配额)。`blocked` 不动(验不了 ≠ 满,
            #   与夸克分支同一纪律),只刷新时间与原因,让面板看得见"坏了"。
            row.blocked_reason = (f"配额查不到:{(info.get('reason') or '未知')[:200]}")
            row.checked_at = datetime.now()
            db.add(row)
            db.commit()
        return {"ok": bool(info.get("ok")), "blocked": bool(info.get("blocked")),
                "reason": (info.get("reason") or "")[:255],
                "total": int(info.get("total") or 0),
                "used": int(info.get("used") or 0),
                "left": int(info.get("left") or 0),
                "expire": bool(info.get("expire"))}
    # 兜底:将来接的新盘型(没有配额接口的)——只能证明"这个 cookie 还能登录"。
    # 百度/迅雷/夸克三家都走上面的配额分支,这里当前不可达,保留是为了
    # "新盘型接进来时不会因为没写分支而静默当满/当空"。
    from vendor.quark_transfer import QuarkTransfer

    try:
        QuarkTransfer(ck).keepalive()
    except Exception as exc:  # noqa: BLE001 - 401/网络异常都要如实回
        row.blocked = False          # ★ 验不了 ≠ 满了:别顺手封号
        row.blocked_reason = ""
        row.checked_at = datetime.now()
        db.add(row)
        db.commit()
        return {"ok": False, "blocked": False,
                "reason": f"登录态验证失败:{type(exc).__name__}: {str(exc)[:120]}"}
    row.blocked = False
    row.blocked_reason = ""
    row.checked_at = datetime.now()
    db.add(row)
    db.commit()
    return {"ok": True, "blocked": False, "reason": "",
            "note": "该盘型无配额接口 —— 只能确认登录态有效"}


def summary(db: Session, st: Settings | None = None) -> dict:
    """面板顶部那句总览:哪家在池里、谁被锁、是不是还在用 .env。"""
    st = st or get_settings()
    out: dict = {}
    for k in KINDS:
        rows = list(db.scalars(select(PanAccount).where(
            PanAccount.kind == k)).all())
        live = [c for c in pool(db, k, st)]
        out[k] = {
            "total": len(rows),
            "enabled": sum(1 for r in rows if r.enabled),
            "blocked": sum(1 for r in rows if r.blocked and r.enabled),
            "ready": len(live),
            # ★ "在用 .env 兜着"必须说出来:否则人以为池子是空的就没事,
            #   其实转存一直靠 .env 里那份老 cookie 在跑
            "env_fallback": any(c.source == "env" for c in live),
            "inline_pool": sum(1 for c in live if c.source == "pool"),
        }
    return out


# ============================ vendor 挂钩(迅雷凭据存取) ============================
# vendor/xunlei_transfer 不许 import app.*/config.*,凭据的读/写/设置从这注入。
# ★ cookie_key 约定:`xunlei#<row_id>`(池行,轮换写回就落在这行) /
#   `xunlei#fp:<指纹>`(.env 兜底,写不回 —— 12h 后失效,见 _xl_save 的 warning)。

def _xl_load(cookie_key: str) -> str | None:
    tag = cookie_key[len("xunlei#"):] if cookie_key.startswith("xunlei#") else ""
    if not tag:
        return None
    st = get_settings()
    if tag == "env":
        return (getattr(st, "pan_xunlei_cred", "") or "").strip() or None
    if tag.startswith("fp:"):
        want = tag[len("fp:"):]
        raw = (getattr(st, "pan_xunlei_cred", "") or "").strip()
        if raw and fingerprint(raw) == want:
            return raw
        return None
    try:
        rid = int(tag)
    except ValueError:
        return None
    try:
        with _session() as db:
            row = db.get(PanAccount, rid)
            if row is None or row.kind != "xunlei" or not row.enabled:
                return None
            return read_cookie(row) or None
    except Exception:  # noqa: BLE001 - 读不到凭据 = 没凭据,别把转存带崩
        logger.warning("读迅雷凭据失败(key=%s)", cookie_key, exc_info=True)
        return None


def _xl_save(patch: dict, cookie_key: str) -> None:
    """轮换出的新 refresh_token **必须落库**(上游 2026-10-05 实测:不落库,
    下次刷新就 invalid_grant,症状是"刷新完 20 分钟后整条链突然全挂")。"""
    tag = cookie_key[len("xunlei#"):] if cookie_key.startswith("xunlei#") else ""
    if not tag or tag == "env" or tag.startswith("fp:"):
        logger.warning("迅雷凭据来自 .env/非常规来源(key=%s),refresh_token 轮换"
                       "**写不回去** —— 12 小时后这份凭据会失效;"
                       "请把它加进「网盘账号池」", cookie_key)
        return
    try:
        with _session() as db:
            row = db.get(PanAccount, int(tag))
            if row is None or row.kind != "xunlei":
                return
            try:
                cur = json.loads(read_cookie(row) or "{}")
            except ValueError:
                cur = {}
            cur.update({k: v for k, v in (patch or {}).items() if v})
            new_s = json.dumps(cur, ensure_ascii=False, sort_keys=True)
            row.cookie_blob = encrypt(new_s)
            row.cookie_fp = fingerprint(new_s)   # 轮换 ⇒ 指纹变,唯一键跟着走
            row.checked_at = datetime.now()
            db.add(row)
            db.commit()
    except Exception:  # noqa: BLE001 - 写回失败不该把这次刷新作废(本次 token 仍可用)
        logger.warning("迅雷凭据写回失败(key=%s) —— 轮换的 refresh_token 没落库,"
                       "下次刷新会 invalid_grant", cookie_key, exc_info=True)


class _XunleiSettings:
    """把我们的 `pan_xunlei_*` 字段映射成 vendor 读的上游字段名
    (vendor 逐字不改,`resolve_parent_id` 读的是上游的属性名)。"""

    def __init__(self, st: Settings):
        self.xunlei_transfer_parent = getattr(
            st, "pan_xunlei_transfer_parent", "") or ""
        self.xunlei_transfer_parent_id = getattr(
            st, "pan_xunlei_transfer_parent_id", "") or ""
        # 本项目不做"宣传简介并进分享清单"(那是 redian 的变现功能)
        self.pan_intro_xunlei_dir = ""


def _xl_renew_captcha(cookie_key: str) -> bool:
    """借网页版给这个号重铸 captcha,并把页面轮换后的凭据**整包**写回。

    ★ 为什么必须整包写回:页面自己刷 token 时会**轮换 refresh_token**(旧的
      一次即废)—— 只抄 captcha 不抄 refresh_token,等于续期一次烧一次号
      (login_capture 2026-10-25 实测的同款坑:要等页面折腾完再读最终态)。
    ★ 依赖扫码时存下的 `web_cookies`(capture_xunlei 2026-11-04 起会存);
      没有它 = 恢复不了会话,返回 False 让上层走原有报错路径。
    ★ 这是 vendor 注释里"实现在宿主;redian = xunlei_captcha.refresh"的那个
      缺口 —— 上游模块没移植过来,导致 captcha 过期(约 1.5h)只能人工重扫。
    """
    tag = cookie_key[len("xunlei#"):] if cookie_key.startswith("xunlei#") else ""
    if not tag or tag == "env" or tag.startswith("fp:"):
        return False
    try:
        rid = int(tag)
    except ValueError:
        return False
    try:
        with _session() as db:
            row = db.get(PanAccount, rid)
            if row is None or row.kind != "xunlei" or not row.enabled:
                return False
            try:
                cred = json.loads(read_cookie(row) or "{}")
            except ValueError:
                return False
            web_cookies = cred.get("web_cookies") or []
            web_ls = cred.get("web_ls") or {}
        # ↑ 浏览器操作放到 DB 会话外(开页要 10-20s,别占着连接)
        if not web_cookies:
            logger.warning("迅雷 captcha 续期:key=%s 没有 web_cookies"
                           "(2026-11-04 之前扫码的凭据不存它)—— 请重扫一次",
                           cookie_key)
            return False

        from playwright.sync_api import sync_playwright

        from vendor.xunlei_transfer import _WEB_CLIENT_ID as XL_CID

        # 开这个分享页是为了触发网页铸 captcha(它自己会去 captcha/init)
        share = "https://pan.xunlei.com/s/VOtw0rXU99xNQ-XD-0vtBexoA1?pwd=gcsk"
        sniffed: dict = {}
        ls: dict = {}
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 1280, "height": 860})
                ctx.add_cookies([
                    {"name": c["name"], "value": c["value"],
                     "domain": ".xunlei.com", "path": "/"}
                    for c in web_cookies if c.get("name") and c.get("value")])
                if web_ls:
                    # ★ 2026-11-05:**登录态在 localStorage 不在 cookie**(实测:
                    #   只恢复 cookie ⇒ 页面匿名态,铸得出 captcha 却拿不到
                    #   凭据)。用 add_init_script 在页面脚本跑之前把扫码时的
                    #   localStorage 原样种回去,页面才认得这个会话。
                    #   注意传**普通脚本体**(不要包箭头函数 —— init_script 对
                    #   函数形态的解析有歧义,普通语句最稳)。
                    _seed = ";".join(
                        f"try{{localStorage.setItem({json.dumps(k)},"
                        f"{json.dumps(v)})}}catch(e){{}}"
                        for k, v in web_ls.items())
                    ctx.add_init_script(_seed)
                page = ctx.new_page()

                def _sniff(req) -> None:
                    """captcha 没落 localStorage 时,从请求头里捞(与扫码同款兜底)。"""
                    if "/drive/v1/" in req.url and req.headers.get("x-captcha-token"):
                        sniffed.setdefault("captcha_token",
                                           req.headers["x-captcha-token"])
                        sniffed.setdefault("device_id",
                                           req.headers.get("x-device-id") or "")
                        sniffed.setdefault("client_id",
                                           req.headers.get("x-client-id") or "")

                page.on("request", _sniff)
                try:
                    page.goto(share, wait_until="domcontentloaded", timeout=45000)
                except Exception:  # noqa: BLE001 - 导航异常不挡续期
                    pass
                # 别缩短:网页刷 token 会轮换 refresh_token,要等它折腾完再读最终态
                page.wait_for_timeout(15000)
                try:
                    ls = page.evaluate(
                        "() => Object.fromEntries(Object.entries(localStorage))") or {}
                except Exception:  # noqa: BLE001 - 页面跳转中读不到就算了
                    ls = {}
                # 顺带把页面滚动后的最新 cookie 也抓回来(sessionid 可能已续期)
                try:
                    fresh_ck = [{"name": c["name"], "value": c["value"]}
                                for c in ctx.cookies(["https://pan.xunlei.com"])
                                if c.get("value")]
                except Exception:  # noqa: BLE001
                    fresh_ck = []
            finally:
                browser.close()

        patch: dict = {}
        if ls:
            # ★ 会话快照保持新鲜:页面跑完后的 localStorage 覆盖旧快照
            #   (token 轮换后,旧快照里的 refresh_token 就是废纸)
            patch["web_ls"] = {k: v for k, v in ls.items() if v}
        if fresh_ck:
            patch["web_cookies"] = fresh_ck
        try:
            sdk = json.loads(ls.get(f"credentials_{XL_CID}") or "{}")
            patch.update({k: v for k, v in sdk.items() if v})
        except ValueError:
            pass
        for key in ("access_token", "refresh_token", "expires_at", "sub"):
            if ls.get(key):
                patch[key] = ls[key]
        raw_cap = ls.get(f"captcha_{XL_CID}") or ""
        if raw_cap:
            try:
                patch["captcha_token"] = json.loads(raw_cap).get("token") or ""
            except ValueError:
                patch["captcha_token"] = raw_cap
        if sniffed.get("captcha_token"):
            patch["captcha_token"] = sniffed["captcha_token"]
        # 请求头里那组是 captcha 实际绑定的,优先用它(与扫码同一纪律)
        for k in ("device_id", "client_id"):
            if sniffed.get(k):
                patch[k] = sniffed[k]
        if not patch.get("captcha_token"):
            logger.warning("迅雷 captcha 续期:key=%s 页面没铸出新 captcha", cookie_key)
            return False
        _xl_save(patch, cookie_key)
        logger.info("迅雷 captcha 续期成功(key=%s,凭据整包写回)", cookie_key)
        return True
    except Exception:  # noqa: BLE001 - 续期失败不该盖住原始错误
        logger.exception("迅雷 captcha 续期异常(key=%s)", cookie_key)
        return False


def _wire_xunlei() -> None:
    """把存取实现注入 vendor(幂等;模块导入时调用一次)。"""
    from vendor import xunlei_transfer as _xt

    _xt.wire(load=_xl_load, save=_xl_save, renew_captcha=_xl_renew_captcha,
             settings_getter=lambda: _XunleiSettings(get_settings()))


_wire_xunlei()
