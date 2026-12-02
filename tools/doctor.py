# -*- coding: utf-8 -*-
"""★ 总体检 —— 跑完**只给一条"下一步该做什么"的命令**。

抄 redian `xhs_doctor.py` 的设计:**状态 ≠ 动作**。
工具如果只输出一堆红绿,用户还得自己推断该干嘛;那不叫体检,叫看图说话。
所以本脚本最后只打印**一条命令**。

用法:
    python tools/doctor.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

OK, WARN, BAD = "  ✓", "  !", "  ✗"

#: ★ 哪些平台的发布**依赖 forum 型目标位**(`Target`)。
#:   只有贴吧:采集时 vendor 会带 `forum_name`(吧名),`harvester._ensure_target`
#:   据此沉淀目标位,发帖要指到具体吧。
#:   知乎/微博没有等价物 —— 知乎发专栏/回答由发布通道自己决定位置,
#:   `strategist.plan()` 对"该平台没采到目标位"是**合法**走 `[None]`
#:   (见 `targets_by_platform` 的 docstring)。
#:   ★ 2026-10-19 加这道判据:体检以前无条件报"目标位 0 个 —— 发帖没地方发",
#:   而库里两个都是知乎号 —— **假告警**会把人打发去设一堆贴吧吧名,
#:   设完照样被养号门禁拦住。假红和假绿同罪:都让人把力气花在错的地方。
FORUM_TARGET_PLATFORMS = frozenset({"tieba"})


def vendor_patch_status() -> tuple[bool, str, str]:
    """vendor 里的本地新增还在不在。返回 `(ok, 展示文本, 失败说明)`。

    ★ 为什么体检要管这个(2026-10-26 夜审第 4 轮):10-25 一次重抽把手打补丁
      **静默**洗掉了(配额门 / 目录重建 / 代理透传全没),抽取脚本当时打印的还是
      `[ok]` —— 采集当场 TypeError、转存报"分享内无文件"。`_extract_vendor.py
      --verify` 现在能查,但它只在"抽完"才有人想起;接到体检里才算站在人会看的地方。
    ★ 判据来源单一:`_extract_vendor.verify`(与冒烟第 41 组同一份),这里不重写。
    ★ 抽成普通函数是为了能单独验(不用跑整份体检,不碰网络/账号)。
    """
    try:
        from tools._extract_vendor import verify

        lost = verify()
    except Exception as exc:  # noqa: BLE001 - 自查挂了不许把整份体检带崩
        return (False, "vendor 本地新增 查不了",
                f"自查跑不动:{exc.__class__.__name__}: {exc}")
    if lost:
        return (False, f"vendor 本地新增 缺 {len(lost)} 处",
                "; ".join(lost[:2])
                + " —— 修:python tools/_extract_vendor.py --verify")
    return True, "vendor 本地新增 全在", ""


def main() -> int:
    from datetime import datetime

    from app.infra.credentials import credential_of
    from config.settings import get_settings

    st = get_settings()
    print("\n网盘资源矩阵系统 · 总体检")
    print("=" * 60)

    checks: list[tuple[str, bool, str]] = []
    #: ★ 按 key 取,不要按下标取 —— 上面每加一项检查,下标就全错位,
    #   而错位的后果是"下一步"指向错误的命令,比没有更糟
    by_key: dict[str, tuple[bool, str]] = {}

    def _add(key: str, text: str, ok: bool, note: str = "") -> None:
        checks.append((text, ok, note))
        by_key[key] = (ok, note)

    # 1 数据库
    try:
        from app.db.database import init_db

        p = init_db()
        _add("db", f"数据库 {p}", True)
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 数据库不可用:{exc}")
        print("\n下一步:  python -m app.main --initdb")
        return 1

    # 2 账号
    from app.db.database import get_session_factory

    with get_session_factory()() as db:
        from app.db.models import Account, PanLink, PublishedPost, SourcePost
        from app.services.account_hub import AccountHub

        hub = AccountHub(db)
        snap = hub.snapshot()
        n_total = len(hub.all())
        _add("accounts", f"账号 {n_total} 个(可用 {len(snap['usable'])} / "
                         f"等待 {len(snap['wait'])} / 需人工 {len(snap['human'])} / "
                         f"受限 {len(snap['shadowed'])})", n_total > 0,
             "还没有账号" if n_total == 0 else "")

        # 3 凭据
        from app.db.models import Credential

        n_cred = db.query(Credential).count()
        _add("cred", f"已存凭据 {n_cred} 条", n_cred > 0, "账号没配凭据,跑不动")

        # 4 矩阵隔离
        from app.services.matrix import validate_isolation

        problems = validate_isolation(db)
        _add("isolation",
             f"矩阵隔离 {'合规' if not problems else f'{len(problems)} 处问题'}",
             not problems, "; ".join(problems[:2]))

        # 5 采集
        n_src = db.query(SourcePost).count()
        _add("collect", f"已采集源帖 {n_src} 条", n_src > 0, "还没采过")

        # 6 转存
        # ★ 口径统一:pan_status 是"什么算可用"的唯一定义处(2026-10-22)
        from app.services.pan_status import USABLE_STATUSES

        n_pan = db.query(PanLink).count()
        # ★ 复用来的链(`reused`)也算可用 —— 只数 done 会把判重省下来的
        #   成果显示成"没转存",看起来像功能没生效
        n_done = db.query(PanLink).filter(
            PanLink.status.in_(USABLE_STATUSES)).count()
        n_dup = db.query(PanLink).filter(
            PanLink.status == "duplicate").count()
        n_reuse = db.query(PanLink).filter(
            PanLink.status == "reused").count()
        # ★ 2026-10-25:cookie 口径走**账号池**(`pan_accounts.has_cookie`),
        #   不再读 .env 字段 —— 池里加了号而这里还说"没配"是假红。
        from app.services.pan_accounts import has_cookie, pool

        pan_ok = has_cookie(db, "baidu", st) or has_cookie(db, "quark", st)
        _add("pan", f"盘链 {n_pan} 条(可用 {n_done},其中复用 {n_reuse}"
                    f",已有但无链 {n_dup})", pan_ok,
             "" if pan_ok else
             "未配置网盘 cookie,转存这一步走不通"
             "(迅雷转存未接入,迅雷链会记 unsupported 终态,不重试)")

        # 6.0 ★ 按**盘型**分别报 cookie(2026-10-22 实测才发现的盲区):
        #   上面那行 `pan_quark_cookie or pan_baidu_cookie` 是"有一个就算过",
        #   于是机器上的真实状态被盖住了 —— 百度 cookie 有(但盘被锁)、
        #   夸克 cookie 没有,而库里 **339 条夸克链一条都动不了**,
        #   `bridge_pending` 每次直接整轮跳过。体检却显示 ✓,
        #   人根本不知道"只差一个夸克 cookie 就能转 339 条"。
        #   ★ 判据要带"当前环境是否需要它"(第 ㉘ 条):库里没有该盘型的链
        #   就不报,免得没事也挂一条红。
        _PAN_KIND_KEY = {"baidu": "pan_baidu_cookie", "quark": "pan_quark_cookie"}
        # ★ 状态口径走 `pan_status`(不在这儿再写一遍字面量)
        from app.services.pan_status import TODO_STATUSES

        for _kind, _key in _PAN_KIND_KEY.items():
            _n_wait = db.query(PanLink).filter(
                PanLink.kind == _kind,
                PanLink.status.in_(TODO_STATUSES)).count()
            _has = has_cookie(db, _kind, st)
            if not _n_wait:
                continue            # 没有这个盘型的待办 ⇒ 不需要这个 cookie
            _add(f"pan_cookie_{_kind}",
                 f"{_kind} 待转存 {_n_wait} 条"
                 + ("(cookie 已配)" if _has else "(**未配 cookie**)"),
                 _has,
                 "" if _has else
                 f"库里 {_n_wait} 条 {_kind} 链在等这个 cookie —— "
                 f"转存作业每轮整轮跳过它们。控制台「网盘账号池」加一个,或 "
                 f"python tools/login_capture.py --platform {_kind}_pan --apply")

        # 6.1 ★ 配额门(2026-10-19 实测教训):SVIP 过期后空间降级到 2TB,
        #     账号处于超额状态 ⇒ 百度拒绝**一切**转存(连 0 字节目录分享都回
        #     `errno=-32`)。此时"待转存 200 条"看着正常,实际一条都做不成,
        #     而且每条会被记一次 failed —— 光看盘链统计发现不了。
        #     ★ 2026-10-25:多号池之后,**有没有一个号能写**才是判据。
        _creds = pool(db, "baidu", st)
        if _creds:
            from app.services.pan_accounts import quota_for

            _usable = 0
            _lines = []
            for _c in _creds[:3]:
                q = quota_for(_c.cookie, st, timeout=8.0)
                if not q.get("ok"):
                    # 查不到 ≠ 空间不足:不能因为接口抖动报红
                    _lines.append(f"{_c.short}:配额查询失败"
                                  f"({(q.get('reason') or '')[:40]})")
                    _usable += 1
                    continue
                _lines.append(f"{_c.short} {(q.get('used') or 0) / 2**40:.2f}"
                              f"/{(q.get('total') or 0) / 2**40:.2f} TB"
                              + ("(SVIP 已过期)" if q.get("expire") else ""))
                if q.get("blocked"):
                    continue
                _usable += 1
            _add("pan_quota", "; ".join(_lines), _usable > 0,
                 "" if _usable else "所有百度号都写不了:转存整轮停下")

        # 7 发布
        n_pub = db.query(PublishedPost).count()
        _add("publish", f"已发布 {n_pub} 条", True)

        # 8 ★ 出口绑定(一号一 IP)。共用本机出口的号会连坐
        from app.infra.egress import proxy_of

        n_proxy = sum(1 for a in hub.all() if proxy_of(db, a.id) is not None)
        n_bare = n_total - n_proxy
        # ★ 本机出口**本身就是一条合法出口**,只要只有一个号用它就不算问题
        #   (这是最省钱的正解:N 个号买 N-1 条代理,留一个号走本机)。
        #   所以判据是"代理数 + 本机这一条 ≥ 号数",差 1 条不报警。
        need = max(0, n_total - n_proxy - 1)
        _add("egress", f"独立出口 {n_proxy}/{n_total} 个号"
                       + ("(本机出口承载 1 个)" if n_bare == 1 else ""),
             need == 0,
             f"还差 {need} 条独立代理;IP 数量就是矩阵规模硬上限,"
             f"共用出口会连坐" if need else "")

        # 9 ★ 发帖资格:没有号养到门槛,门禁会一直拦,链路看着通其实发不出去
        n_ready = sum(1 for a in hub.all()
                      if int(a.warm_level or 0) >= st.warm_post_gate)
        _add("warm_gate",
             f"达到发帖门槛(warm_level>={st.warm_post_gate})的号 {n_ready} 个",
             n_ready > 0,
             f"还没有号养到 {st.warm_post_gate} 分 —— 发帖门禁会一直拦,"
             f"先跑养号" if n_ready == 0 else "")

        # 10 ★ 凭据种类覆盖(每号的 cookie 是不是本平台认的那一种)
        #     cookie 登录最容易漏:贴吧要 BDUSS、知乎要整串 cookie、微博要 SUB,
        #     填错 kind 的话库里有凭据但适配器取不到 —— 症状是"登录了却还是匿名"
        KIND = {"tieba": "bduss", "zhihu": "cookie", "weibo": "sub"}
        all_acc = hub.all()
        miss_kind = [a.id for a in all_acc
                     if not credential_of(a, KIND.get(a.platform, ""))]
        _add("cred_kind",
             f"凭据种类覆盖 {len(all_acc) - len(miss_kind)}/{len(all_acc)} 个号",
             not miss_kind,
             f"账号 {miss_kind} 缺本平台凭据(贴吧=bduss / 知乎=cookie / 微博=sub)"
             if miss_kind else "")

        # 11 ★ 微博 cookie 必须带 XSRF-TOKEN —— 协议发布要用它当请求头和表单 st,
        #     没有就"诚实报错不硬发"(发布直接走不通,而且这个错只有发帖时才暴露)
        wb_bad = []
        for a in all_acc:
            if a.platform != "weibo":
                continue
            ck = credential_of(a, "sub")
            if ck and "XSRF-TOKEN=" not in ck:
                wb_bad.append(a.id)
        _add("weibo_xsrf", f"微博 cookie 带 XSRF-TOKEN {len([a for a in all_acc if a.platform == 'weibo']) - len(wb_bad)}"
                           f"/{len([a for a in all_acc if a.platform == 'weibo'])} 个",
             not wb_bad,
             f"微博号 {wb_bad} 的 cookie 缺 XSRF-TOKEN,协议发布会直接失败"
             if wb_bad else "")

        # 11b ★ 身份核验:库里有凭据 ≠ 登进去了,更 ≠ 知道登的是哪个号。
        #      没有 uid 的号无法判重(扫两次同一个 App = 两个档案一个人)
        _with_uid = [a.id for a in all_acc if (a.platform_uid or "").strip()]
        _add("whoami", f"已核验身份 {len(_with_uid)}/{len(all_acc)} 个号",
             not all_acc or len(_with_uid) == len(all_acc),
             f"账号 {[a.id for a in all_acc if not (a.platform_uid or '').strip()]} "
             f"没核验过身份(用 login_capture --verify 补)" if all_acc else "")

        # 12 ★ 登录现场封印:号是不是还在用**兜底 UA 池**里的 UA
        #     (register 时自动发的)。没封印 = 指纹与 cookie 不同源 ——
        #     redian 那次"新号活不过一天"就是这个根因
        from app.infra.identity import _UA_POOL, normalize_ua

        from app.db.models import Identity

        ua_of = {i.account_id: (i.ua or "")
                 for i in db.query(Identity).all()}
        pool = {normalize_ua(u[1]) for u in _UA_POOL}
        unsealed = [a.id for a in all_acc if (ua_of.get(a.id) or "") in pool]
        _add("seal", f"登录现场已封印 {len(all_acc) - len(unsealed)}/{len(all_acc)} 个号",
             not unsealed,
             f"账号 {unsealed} 还在用兜底 UA(没做 /seal)—— 指纹与 cookie 不同源"
             if unsealed else "")

        # 13 ★ 代理预热:绑了代理的号要过 48h 才准发帖(预热在号侧)
        warming = []
        for a in all_acc:
            if a.proxy_id and not a.proxy_warmed_up:
                left = ((a.warmup_until or datetime.now())
                        - datetime.now()).total_seconds() / 3600
                warming.append(f"#{a.id}(剩{left:.1f}h)")
        _add("warmup", f"代理预热中 {len(warming)} 个号",
             not warming,
             f"{' '.join(warming[:3])} 未过 48h 预热,发帖门禁会拦 —— 这段时间只养号"
             if warming else "")

        # 14 目标位(低于 5 个 Warmer 会从公域补,但一个都没有就是没配)
        #    ★ 只对**真的需要 forum 型目标位**的平台判红(见 FORUM_TARGET_PLATFORMS)。
        #      知乎/微博号一个目标位都没有是**正常状态**,不该报警。
        from app.db.models import Target

        _need_tgt = [a for a in all_acc if a.platform in FORUM_TARGET_PLATFORMS]
        n_tgt = db.query(Target).count()
        if not _need_tgt:
            _add("targets",
                 f"目标位 {n_tgt} 个(当前账号平台不需要,知乎/微博自己决定发到哪)",
                 True)
        else:
            _plat = sorted({a.platform for a in _need_tgt})
            n_own = sum(1 for t in db.query(Target).all()
                        if (t.platform or "") in FORUM_TARGET_PLATFORMS)
            _add("targets",
                 f"目标位 {n_own} 个({'/'.join(_plat)} 账号要发到具体吧)",
                 n_own > 0,
                 f"{'/'.join(_plat)} 号没有目标位可发 —— 采集跑一轮就会自动沉淀吧名")

    # 15 ★ 浏览器发布通道:贴吧/知乎的发布**只能**走真浏览器(贴吧 `_BSK`
    #     由页面 JS 采集行为特征生成,自研协议实测必被判机器人)。
    #     没装 Playwright = 这两个平台一条都发不出去,而且这个缺失
    #     **只在第一次发帖时才暴露** —— 那时候号已经养了两天。
    from importlib.util import find_spec

    _pw_ok = find_spec("playwright") is not None
    _need_browser = any(a.platform in ("tieba", "zhihu") for a in hub.all()) \
        if n_total else False
    _add("browser",
         f"浏览器发布通道 {'可用' if _pw_ok else '不可用(未装 Playwright)'}",
         _pw_ok or not _need_browser,
         "贴吧/知乎发帖要走真浏览器,装不了就发不出去" if _need_browser else "")

    # 16 关键词(采集的入口,没配就采不到东西)
    kws = [k.strip() for k in (st.default_keywords or "").split(",") if k.strip()]
    _add("keywords", f"默认关键词 {len(kws)} 个", bool(kws),
         "default_keywords 为空,调度器的采集作业无从下手" if not kws else "")

    # 16 LLM
    llm_ok = bool(st.llm_base_url and st.llm_api_key)
    _add("llm", f"LLM {'已配置' if llm_ok else '未配置'}", llm_ok,
         "" if llm_ok else "仿写会退回原文")

    # 11 加密 key
    key_ok = bool((st.secret_key or "").strip())
    _add("key", f"凭据加密 {'已配置 secret_key' if key_ok else '未配置(临时口令)'}",
         key_ok, "" if key_ok else "重启后旧凭据将无法解密")

    # 16.5 ★ vendor 本地新增(重抽洗掉就整组功能消失,且抽取脚本自己不报错)
    _vp_ok, _vp_text, _vp_note = vendor_patch_status()
    _add("vendor_patches", _vp_text, _vp_ok, _vp_note)

    for text, ok, note in checks:
        print(f"{OK if ok else WARN} {text}" + (f" —— {note}" if note and not ok else ""))

    # ---------------- ★ 只给一条下一步 ----------------
    print("\n" + "=" * 60)
    print("下一步:")

    if not by_key["key"][0]:
        print("  把 secret_key 写进 .env(先备份!丢了它库里凭据全废):")
        print("    python -c \"from cryptography.fernet import Fernet;"
              "print(Fernet.generate_key().decode())\"")
        return 0

    if not by_key["accounts"][0]:
        print("  登记第一个贴吧账号(登录工具一条命令做完:"
              "登记 → 开真浏览器登录 → 存凭据 → 封印现场):")
        print("    python tools/login_capture.py --platform tieba --label tb1 "
              "--domain 考研资料 \\")
        print("        --proxy http://user:pass@ip:port --apply")
        print("    (★ 顺序:先绑代理再登录 —— 反了会被『出口已变』门禁一直拦)")
        return 0

    if not by_key["cred"][0]:
        print("  用登录工具抓凭据(开真浏览器登录,自动存凭据 + 封印现场):")
        print("    python tools/login_capture.py --platform tieba --account 1 --apply")
        return 0

    if not by_key["whoami"][0]:
        print("  核验登录身份(确认登进去的到底是哪个人,也能查出重复登记):")
        print("    python tools/login_capture.py --platform zhihu --account 1 --verify")
        return 0

    if not by_key["cred_kind"][0]:
        print("  补本平台的凭据(贴吧=bduss / 知乎=cookie / 微博=sub):")
        print("    python tools/login_capture.py --platform tieba --account 1 --apply")
        return 0

    if not by_key["weibo_xsrf"][0]:
        print("  微博号重抓 cookie:**必须带 XSRF-TOKEN 那一段**(登录工具会拦住不合格的):")
        print("    python tools/login_capture.py --platform weibo --account 1 --apply")
        return 0

    if not by_key["seal"][0]:
        print("  封印登录现场(登录工具一次做完:真实 UA + 出口 IP + 凭据):")
        print("    python tools/login_capture.py --platform tieba --account 1 --apply")
        return 0

    if not by_key["targets"][0]:
        # ★ 先让采集去沉淀吧名(harvester._ensure_target 会自动建),
        #   手敲吧名容易敲出"考研吧"这种口语名,和真实吧名对不上
        print("  跑一轮采集,吧名会自动沉淀成目标位(不用手敲):")
        print("    curl -X POST http://127.0.0.1:9006/api/pipeline/collect")
        print("  已有明确要去逛的吧,也可以直接挂到号上(低于 5 个会自动从公域补):")
        print("    curl -X POST http://127.0.0.1:9006/api/accounts/1/targets "
              "-H 'Content-Type: application/json' -d '[\"考研吧\",\"考研资料吧\"]'")
        return 0

    if not by_key["keywords"][0]:
        print("  在 .env 里配 default_keywords(必须带『网盘/资料/资源』限定词):")
        print("    default_keywords=考研资料 网盘,考研网盘资源,公共课 资料 网盘")
        return 0

    if not by_key["collect"][0]:
        print("  跑一轮采集(贴吧匿名可用,立刻能验证):")
        print("    python tools/probe_collect.py --platform tieba "
              "--keyword \"考研资料 网盘\"")
        return 0

    if not by_key["pan"][0]:
        print("  把网盘 cookie 写进 .env,**先用 pan_check 验证它真的能用**"
              "(转存换链是变现环节,填错了要等到第一次转存才发现):")
        print("    python tools/pan_check.py")
        print("    curl -X POST http://127.0.0.1:9006/api/pipeline/bridge?n=10")
        return 0

    # ★ 按盘型的 cookie 缺口(2026-10-22):这是"只差一个 cookie 就能动起来"
    #   的那类卡点,优先级排在配额之前 —— 配额那条是"有 cookie 但盘被锁",
    #   **先得有 cookie 才谈得上锁不锁**。
    for _kind, _key in (("baidu", "pan_baidu_cookie"),
                        ("quark", "pan_quark_cookie"),
                        ("xunlei", "pan_xunlei_cred")):
        if by_key.get(f"pan_cookie_{_kind}", (True, ""))[0]:
            continue
        print(f"  ★ {_kind} 盘没配 cookie,库里那批 {_kind} 链一条都动不了"
              f"(转存作业每轮整轮跳过它们):")
        print("    " + (by_key[f"pan_cookie_{_kind}"][1] or "")[:120])
        print(f"    python tools/login_capture.py --platform {_kind}_pan --apply")
        return 0

    if "pan_quota" in by_key and not by_key["pan_quota"][0]:
        print("  ★ 百度盘现在**写不进去**,转存会被全部拒绝(这不是链坏了):")
        print("    " + (by_key["pan_quota"][1] or "")[:120])
        print("    两条路选一条:① 续 SVIP(空间回到 5TB,超额解除);"
              "② 清掉不需要的目录把已用降到 2TB 以下。")
        print("    期间判重/复用照常工作(不占空间),只有'真的要落盘'那一小部分会停:")
        print("    curl -X POST http://127.0.0.1:9006/api/pipeline/bridge?n=10")
        return 0

    if not by_key["egress"][0]:
        print("  补独立代理(一号一 IP;本机出口最多只承载 1 个号):")
        print("    curl -X POST http://127.0.0.1:9006/api/accounts/1/proxy "
              "-H 'Content-Type: application/json' "
              "-d '{\"url\":\"http://user:pass@host:port\"}'")
        return 0

    if not by_key["warmup"][0]:
        print("  等代理预热满 48h(这段时间只养号,发帖门禁会拦 —— 提前发是白送号):")
        print("    curl -X POST http://127.0.0.1:9006/api/pipeline/warm")
        return 0

    if not by_key["warm_gate"][0]:
        print(f"  跑养号把号养到 {st.warm_post_gate} 分(发帖门禁的硬线):")
        print("    curl -X POST http://127.0.0.1:9006/api/pipeline/warm")
        return 0

    if not by_key["llm"][0]:
        print("  配好 LLM(base_url + api_key)后生成物料:")
        print("    curl -X POST http://127.0.0.1:9006/api/pipeline/rewrite "
              "-H 'Content-Type: application/json' -d '{\"domain\":\"考研资料\"}'")
        return 0

    print("  链路已通,可以起服务:")
    print("    python -m app.main --all        # 调度 + 控制台(默认)")
    print("    python -m app.main --api        # 只起控制台 http://127.0.0.1:9006")
    print("    python -m app.main --scheduler  # 只起守护进程")
    return 0


if __name__ == "__main__":
    sys.exit(main())
