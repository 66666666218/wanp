# -*- coding: utf-8 -*-
"""★ 网盘链路**自检**(2026-10-20)—— 每天替你翻一遍"看着在跑,其实空转"。

## 它解决什么(抄 redian `pan_self_check` 的问题定义)
转存/判重这条链最大的风险不是"报错",而是**静默空转**:
  · 判重层没接上 ⇒ 每条链都重新转一份,日志一切正常,盘被重复文件塞满;
  · 盘快到顶 ⇒ 转存开始被拒,而失败会被记成"这条链坏了";
  · 缺提取码的链越积越多 ⇒ 每条每 30 分钟白试一次,把接口打到限流;
  · 单个包比剩余空间大 ⇒ 队列停摆,而界面上显示"待处理 N 条"像没事。
这些在 `pan_links` 里**都记着**,但没人每天去翻。本模块就是那个"每天翻一遍"。

## 边界(三条,别越界)
1. **只读**:不列盘、不转存、不删除 —— 只查库、查配置、查配额探针。
2. **正常也留痕**:每轮都打一行日志。自检自己没跑,会是整个体系里
   **最安静的那个静默失败**;而"该来没来"由 `job_status.stalled_jobs()`
   的心跳机制兜底(本作业与其它作业一样落 `JobHeartbeat`)。
3. **异常才告警**,且**必配恢复确认**(`resolve_alert`)—— 只报坏不报好,
   运营学会无视告警比没有告警更糟。

## 判据表(每一项都带"当前环境需不需要它",见教训㉘:假红假绿同罪)
| key | 判据 | 不需要时报什么 |
|---|---|---|
| `bridge_job` | 有待转存的链时,bridge 作业不停滞(`job_status.stalled_jobs`,含冷启动宽限) | 没有盘链 ⇒ ✓ 说明"这条链还没启用" |
| `last_round` | 没有 bridge 的活跃 job_fail 告警 | — |
| `capacity` | 至少一个号没被锁,且**没有号超** `pan_quota_warn_ratio`(多号池:任一号超阈值即预警) | 没配百度 cookie ⇒ ✓ 不查 |
| `reuse` | 有 done 时,reused/duplicate 至少一个非 0 | 一条都没转成过 ⇒ ✓ 还没到判这一步 |
| `space_short` | 没有"单包太大"的链 | 0 条 ⇒ ✓ |
| `missing_code` | 缺提取码的链 < 20 条 | 0 条 ⇒ ✓ |
| `verify` | `pan_verify_enabled` 开着(内容体检默认跟随) | — |
| `retry_max` | `pan_retry_max` ≥ 3 | — |
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Alert, JobHeartbeat, PanLink
# ★ 停滞判据的单一来源(2026-10-24 夜审第 4 轮):看板 / 巡检 / 这里共用,
#   且从 scheduler 里抽出来才不成环(pan_health → scheduler → pan_health)
from app.services.job_status import stalled_jobs
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 告警类别(与 `alerts.kind` 对齐;key = 各项检查名)
KIND = "pan_health"

#: 缺提取码的链超过这个数就提醒(少了不值得打扰)
_MISSING_CODE_WARN = 20


def run_checks(db: Session, st: Settings | None = None) -> dict:
    """跑一遍全部检查。**只读** —— 除了告警记账不写任何业务表。

    返回 `{"checks": [...], "summary": str, "n_bad": int}`。
    """
    st = st or get_settings()
    checks: list[dict] = []

    def _add(key: str, ok: bool, message: str, level: str = "warning") -> None:
        checks.append({"key": key, "ok": bool(ok), "message": message,
                       "level": level})

    # ---- 盘链总量与状态分布(后面几项的分母) ----
    # ★ 口径统一走 `pan_status`:以前这里手工把 done+reused 再加一遍,
    #   和 pan_bridge 的 USABLE_STATUSES、控制台的计数是**三份** ——
    #   加新状态时改一处漏两处,页面与自检就会给出互相矛盾的数字。
    from app.services.pan_status import (TODO_STATUSES, count_todo, count_total,
                                         count_usable, status_counts)

    n_total = count_total(db)
    by_status = status_counts(db)
    todo = count_todo(db)
    usable = count_usable(db)

    # ---- 1. bridge 作业时效 ----
    # ⚠️ 必须按 `job_id` 查:**不能**用 `db.get(JobHeartbeat, "bridge")` ——
    #    那张表的主键是 `id`(int),`job_id` 只是唯一索引。`db.get` 传字符串
    #    永远查不到行(2026-10-20 实测),会把"跑过"读成"从未跑过"。
    beat = db.scalars(select(JobHeartbeat).where(
        JobHeartbeat.job_id == "bridge")).first()
    if n_total == 0:
        _add("bridge_job", True, "库里没有盘链 —— 转存这条链还没启用,不判", "info")
    elif beat is None:
        _add("bridge_job", False,
             f"有 {n_total} 条盘链,但 bridge 作业**从未跑过** —— "
             f"调度器没起或作业没注册", "critical")
    else:
        # ★ 2026-10-24 夜审第 4 轮:停滞判据**统一委托
        #   `job_status.stalled_jobs`** —— 以前这里另写一个 26h 阈值,与
        #   看板 `/api/jobs`、`_run_monitor` 的"间隔×2.5+5"是三处判据,
        #   阈值各写各的迟早漂移(架构纪律:判据单一来源)。顺带拿到冷启动
        #   宽限:调度器刚起时作业还没轮到第一班,不算"该来没来" —— 否则
        #   桌面端每次开会话的前 30 分钟都报严重,而作业其实好着呢
        #   (第 ㉘ 条:假红和假绿同罪)。
        _gap = {j: g for j, g, _iv in stalled_jobs(db)}.get("bridge")
        if _gap is not None:
            _add("bridge_job", False,
                 f"bridge 作业已 {_gap:.0f} 分钟没心跳(待转存 {todo} 条)"
                 f" —— 调度可能停了", "critical")
        else:
            age_h = (datetime.now() - beat.last_run_at).total_seconds() / 3600
            _add("bridge_job", True,
                 f"bridge 作业 {age_h:.1f}h 前跑过(待转存 {todo} 条)",
                 "critical")

    # ---- 2. 最近一轮结果(用活跃告警当信号) ----
    fails = [a for a in db.scalars(select(Alert).where(
        Alert.kind == "job_fail", Alert.resolved_at.is_(None))).all()
        if a.key.startswith("bridge")]
    _add("last_round", not fails,
         "; ".join(f"{a.key}:{a.message[:60]}" for a in fails[:2])
         if fails else "没有 bridge 相关的未恢复告警", "critical")

    # ---- 2.5 按**盘型**报 cookie(2026-10-22 实测才看见的盲区) ----
    #   以前只看"百度有没有 cookie",于是机器上真实的状态被盖住:
    #   百度有 cookie(但盘被锁)、夸克没有,而库里 **339 条夸克链一条都动不了**
    #   —— `bridge_pending` 每轮整轮跳过它们,自检却一条都不提。
    #   ★ 判据带"当前环境是否需要它"(第 ㉘ 条):该盘型没有待办链就不报。
    for _kind, _key in (("baidu", "pan_baidu_cookie"),
                        ("quark", "pan_quark_cookie"),
                        ("xunlei", "pan_xunlei_cred")):
        # ★ 状态口径走 `pan_status`(不在这儿再写一遍字面量 ——
        #   加新状态时改一处漏一处,页面和自检会给出互相矛盾的数字)
        _wait = int(db.scalar(select(func.count()).select_from(PanLink).where(
            PanLink.kind == _kind,
            PanLink.status.in_(TODO_STATUSES))) or 0)
        if not _wait:
            continue
        # ★ 2026-10-25:判据从"读 .env 字段"改成"池里或 .env 有没有活的一条"。
        #   否则池里加了号、这里还报"未配 cookie,作业每轮整轮跳过"——
        #   假红和假绿同罪(第 ㉘ 条)。
        from app.services.pan_accounts import has_cookie, summary

        _has = has_cookie(db, _kind, st)
        _cred = summary(db, st).get(_kind) or {}
        _add(f"cookie_{_kind}", _has,
             (f"{_kind} 待转存 {_wait} 条,cookie 已配"
              f"(池里 {_cred.get('inline_pool', 0)} 个号"
              f"{',其中 .env 兜底' if _cred.get('env_fallback') else ''})")
             if _has else
             f"库里 {_wait} 条 {_kind} 链在等 cookie —— "
             f"转存作业每轮整轮跳过它们"
             f"(控制台「网盘账号池」加一个,或 python tools/login_capture.py "
             f"--platform {_kind}_pan --apply)",
             "info" if _has else "critical")

    # ---- 2.6 盘型"近期连续失败"(2026-11-02):cookie 在 ≠ 能用 ----
    #   迅雷 refresh_token 死了(实测:invalid_grant 连刷 216 次)、百度盘
    #   被锁,链接层的表现是"每条都失败",而 `cookie_<kind>` 检查照样报
    #   info 假绿 —— 池里有 cookie 就算好。判据纯库、零网络:
    #   近 24h 该盘型失败 ≥10 条 → critical。正常日子失败是零星的
    #   (个别死链/缺码),连片失败只可能是凭据/账号整体不可用 ——
    #   这正是"要人去重登/清空间"的信号,不报出来就只能等用户自己发现
    #   链路断粮。
    _day_ago = datetime.now() - timedelta(hours=24)
    for _kind in ("baidu", "quark", "xunlei"):
        _fail24 = int(db.scalar(select(func.count()).select_from(PanLink).where(
            PanLink.kind == _kind, PanLink.status == "failed",
            PanLink.checked_at >= _day_ago)) or 0)
        _add(f"recent_fail_{_kind}", _fail24 < 10,
             (f"{_kind} 近24h 失败 {_fail24} 条 —— 凭据/账号可能整体不可用"
              f"(token 过期、盘被锁、被限流),去控制台「网盘账号池」重登或清空间")
             if _fail24 >= 10 else f"{_kind} 近24h 失败 {_fail24} 条(零星,正常)",
             "critical")

    # ---- 3. 盘容量(只有百度查得到;多号池:每个号分别报) ----
    # ★ 2026-10-25:以前只查 `.env` 那一个号。多号池之后"容量"不再是单值 ——
    #   判据是"**有没有一个号还能写**",这正是"盘满了换下一个"的意义。
    #   全被锁才报 critical,否则如实列出每个号的用量(被锁的那个也要看得见)。
    from app.services import pan_accounts

    _creds = pan_accounts.pool(db, "baidu", st)
    if not _creds:
        _add("capacity", True, "没有百度账号,查不到容量 —— 不猜也不报", "info")
    else:
        _lines: list[str] = []
        _usable = 0
        # ★ 有没有号超阈值(2026-10-26 夜审第 2 轮):`pan_quota_warn_ratio`
        #   以前**只进文案、不进判定** —— 超阈值的号照常 `_usable += 1`,
        #   capacity 恒 ok,tick() 顺手把既往容量告警 resolve 掉。settings 的
        #   注释写的是"达到这个比例就告警",本模块判据表写的是"使用率 <
        #   warn_ratio 且未被 blocked",两边都被这一行假绿蒙着:盘慢慢涨到
        #   100%,转存开始被拒,失败还被记成"这条链坏了"(到 100% 才报就晚了)。
        #   超阈值 ≠ 写不了(还能写,所以照常计入 _usable),但必须判红预警。
        _over = False
        _warn = float(getattr(st, "pan_quota_warn_ratio", 0.9) or 0.9)
        # ★ 2026-11-24 修(审计 #10):以前写死 `_creds[:4]`,若可用的号排在
        #   第 5 个之后,前 4 个全满 ⇒ `_usable=0` ⇒ 误报"所有号都写不了"。
        #   判据是"有没有一个号还能写",必须遍历**全部**;`[:4]` 只用于
        #   详情展示(避免文案刷屏),不参与判定。
        for _idx, _c in enumerate(_creds):
            _shown = _idx < 4
            _q = pan_accounts.quota_for(_c.cookie, st, timeout=10.0,
                                        account_id=_c.account_id)
            if not _q.get("ok"):
                # 探针自己抖:放行。闸门自己失败就把整条链带崩,比不判还糟
                if _shown:
                    _lines.append(f"{_c.short}:配额查询失败"
                                  f"({(_q.get('reason') or '')[:50]}) —— 不据此下结论")
                _usable += 1
                continue
            _tot = int(_q.get("total") or 0)
            _used = int(_q.get("used") or 0)
            _ratio = (_used / _tot) if _tot else 0.0
            _base = (f"{_c.short}:{_used / 2**40:.2f}/{_tot / 2**40:.2f} TB"
                     f"({_ratio * 100:.0f}%)"
                     + ("(SVIP 已过期)" if _q.get("expire") else ""))
            if _q.get("blocked"):
                if _shown:
                    _lines.append(_base + f" —— 写能力被锁:"
                                          f"{( _q.get('reason') or '')[:60]}")
            elif _ratio >= _warn:
                if _shown:
                    _lines.append(_base + f" —— 超过阈值 {_warn * 100:.0f}%,"
                                          f"转存随时开始被拒")
                _usable += 1
                _over = True
            else:
                if _shown:
                    _lines.append(_base)
                _usable += 1
        _add("capacity", _usable > 0 and not _over,
             "; ".join(_lines)
             + ("" if _usable else " —— 所有号都写不了:转存整轮停下,"
                                   "加一个号或续费/清空间"),
             "warning" if _usable else "critical")

    # ---- 3.5 转存权限 + 已发链存活(2026-11-23) ----
    #   两个盲区,都实测踩到过:
    #   ① 账号 `blocked=0`,而 `blocked_reason` 里写着「41030 当前用户封禁转存
    #      功能受限」—— `capacity` 只看 blocked 位,于是"有号在用"照报绿,
    #      转存却一条都成不了。判据改成"有没有账号**真的能转**"。
    #   ② 发出去之后没人回头看。实测抽样 83%~100% 的链已死(死因 41031
    #      分享者被封),而导航页把这些链全列着,知乎帖 CTA 全指那里。
    #      "没探过"和"探过全是死的"必须分开报 —— 前者是不知情,后者是空头支票。
    from app.services import pan_supply

    _sup = pan_supply.summary(db, st)
    _acc = _sup["accounts"]
    _waits = int(db.scalar(select(func.count()).select_from(PanLink).where(
        PanLink.status.in_(TODO_STATUSES))) or 0)
    if not _acc["ok"]:
        _why = ";".join((a["reason"] or a["kind"])[:60] for a in _acc["blocked"][:3])
        _add("transfer_perm", False,
             f"没有**可转存**的网盘账号(待转存 {_waits} 条)"
             + (f":{_why}" if _why else ""),
             "critical" if _waits else "warning")
    else:
        _add("transfer_perm", True,
             "可转存账号:" + ", ".join(f"#{a['id']}{a['kind']}" for a in _acc["ok"][:4]),
             "critical")

    _lk = _sup["links"]
    if _lk["total"] == 0:
        _add("share_alive", True, "还没有已发链,留给 `pansupply` 去探", "info")
    elif _lk["checked"] == 0:
        _add("share_alive", False,
             f"{_lk['total']} 条已发链**一次都没探过活** —— "
             f"跑一次 `POST /api/pan/supply/refresh` 或等 pansupply 作业", "warning")
    elif _lk["alive"] == 0:
        _add("share_alive", False,
             f"已探 {_lk['checked']} 条,全部打不开(死率 {_lk['dead_rate']}%)"
             f" —— 资源帖发出去就是空头支票", "critical")
    elif (_lk["dead_rate"] or 0) >= 60:
        _add("share_alive", False,
             f"已发链死率 {_lk['dead_rate']}%(可用 {_lk['alive']} 条)"
             f" —— 先补链再放量", "warning")
    else:
        _add("share_alive", True,
             f"可用 {_lk['alive']} 条,死率 {_lk['dead_rate']}%"
             f"(探过 {_lk['checked']}/{_lk['total']})", "warning")

    # ---- 4. 复用率(redian 最有价值的一条) ----
    #     "转存成功过,却一次复用都没有" = 判重入口可能根本没接上。
    #     这个数字不主动算出来,就只能信口说"省了"。
    n_done = by_status.get("done", 0)
    n_reuse = by_status.get("reused", 0)
    n_dup = by_status.get("duplicate", 0)
    if n_done == 0:
        _add("reuse", True, "还没有转存成功的链,判重省没省下还谈不上", "info")
    else:
        _add("reuse", (n_reuse + n_dup) > 0,
             f"转存成功 {n_done} 条,其中复用 {n_reuse} / 已有但无链 {n_dup} —— "
             f"判重可能没接上(每条都在重转一份)"
             if (n_reuse + n_dup) == 0 else
             f"转存成功 {n_done} 条,判重省下 {n_reuse + n_dup} 条", "warning")

    # ---- 5. 单包太大 ----
    n_short = by_status.get("space_short", 0)
    _add("space_short", n_short == 0,
         f"{n_short} 条链比盘上剩余空间大(清盘/续费/换账号后才搬得动) —— "
         f"用 GET /api/pipeline/pan-health 看明细"
         if n_short else "没有'单包太大'的链", "warning")

    # ---- 6. 缺提取码堆积 ----
    n_code = int(db.scalar(select(func.count()).select_from(PanLink).where(
        PanLink.status == "failed",
        PanLink.dead_reason.like("缺提取码%"))) or 0)
    _add("missing_code", n_code < _MISSING_CODE_WARN,
         f"{n_code} 条链卡在'缺提取码'(补码即可救回,不会自己好)"
         if n_code >= _MISSING_CODE_WARN else
         f"缺提取码的链 {n_code} 条", "warning")

    # ---- 7. 验活配置 ----
    if not getattr(st, "pan_verify_enabled", True):
        _add("verify", False,
             "pan_verify_enabled 关着 —— 发帖前不验活,死链会直接发出去"
             "(白烧一个号的额度)", "warning")
    elif not getattr(st, "pan_verify_content", True):
        _add("verify", True,
             "活体验着,但内容体检(货不对版)关着 —— 打得开但装错了的链会发出去",
             "info")
    else:
        _add("verify", True, "活体 + 内容体检都开着", "info")

    # ---- 8. 重试上限 ----
    rmax = max(1, int(getattr(st, "pan_retry_max", 5) or 5))
    # ★ 文案跟结论走(同 capacity 那条):OK 时说"够用",别说"偏小"
    _add("retry_max", rmax >= 3,
         f"pan_retry_max={rmax} 偏小 —— 瞬时失败(限流/接口抖)会被过早判成终态"
         if rmax < 3 else f"pan_retry_max={rmax}(瞬时失败有重试余地)",
         "warning")

    n_bad = sum(1 for c in checks if not c["ok"])
    summary = (f"网盘自检:{len(checks) - n_bad}/{len(checks)} 项正常"
               f"(盘链 {n_total} 条:待转存 {todo} / 可用 {usable} / "
               f"复用 {n_reuse} / 单包太大 {n_short} / 缺码 {n_code})")
    return {"checks": checks, "summary": summary, "n_bad": n_bad,
            "by_status": by_status}


def tick(db: Session | None = None, st: Settings | None = None) -> dict:
    """跑一遍 + 落告警(带恢复确认)+ 打一行日志。调度器与 API **共用**这一份。

    ★ 为什么共用:API 手动点一次和调度自动跑一次必须是同一套判据 ——
      两处各写一遍,迟早飘,然后看板显示正常、自检却在报警(第 8 条纪律)。
    """
    st = st or get_settings()
    from app.db.database import get_session_factory

    own = db is None
    if own:
        db = get_session_factory()()
    try:
        res = run_checks(db, st)
        # 告警:每一项单独一个 key(合并成一个 key 就会"这一项恢复了、
        # 另一项还挂着,告警却整个消失")
        from app.services.alerting import raise_alert, resolve_alert

        bad_keys = set()
        for c in res["checks"]:
            if c["ok"]:
                resolve_alert(db, KIND, c["key"])
            else:
                bad_keys.add(c["key"])
                raise_alert(db, KIND, c["key"], c["message"][:300],
                            level=c["level"])
        # ★ 正常也留痕:自检自己没跑是最安静的静默失败
        if res["n_bad"]:
            logger.warning("%s —— 异常项:%s", res["summary"],
                           ",".join(sorted(bad_keys)))
        else:
            logger.info(res["summary"])
        return res
    finally:
        if own:
            db.close()
