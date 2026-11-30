"""定时调度: 定期消费 redian 的新文章, 自动洗稿并(可选)投草稿箱

用法:
    python main.py cron                # 常驻, 每 AUTO_INTERVAL_MIN 分钟跑一轮
    python main.py cron --once         # 只跑一轮就退出(适合交给系统计划任务)

自动模式下"投哪一版"的规则: 只投**原创度最高且判定为 safe** 的那一版,
风险稿一律不自动投, 留在控制台等人工确认。
"""
from __future__ import annotations

import os
import signal
import time
from datetime import datetime
from pathlib import Path

from config.settings import settings
from core import db
from core.log import log as _log
from pipeline import runner
from sources.redian_source import list_candidates

_STOP = False

#: 本轮已确认登录态失效的号。第一次投放失败后不再给它继续试,
#: 否则一个掉线的号会把本轮剩下几篇稿全部白白生成+失败一遍。
_PUSH_BAD: set[int] = set()

# 单实例锁: 同一个库里同时跑两个 cron(或 cron + 网页触发的任务)会互相踩。
# ★ 实测风险不是理论上的: 两个进程同时决定"今天该发哪篇" → 都判 publish →
#   同一篇被洗两遍(token 双倍)、同一篇被投两次(草稿箱里两份一样的稿)。
#   代码里的锁只管进程内, 跨进程必须落到文件。
_LOCK: str = ""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:  # noqa: BLE001
        return False


def acquire_lock() -> bool:
    """抢占单实例锁。返回 False = 已有一个在跑。陈旧锁(进程已死)会被回收。"""
    global _LOCK
    d = Path(settings.db_path).parent       # 锁和库放同一个目录, 换机器不用改配置
    d.mkdir(parents=True, exist_ok=True)
    p = d / "scheduler.lock"
    _LOCK = str(p)
    for _ in range(2):
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                old = int((p.read_text(encoding="utf-8") or "0").strip() or 0)
            except Exception:  # noqa: BLE001
                old = 0
            if old and _pid_alive(old):
                _log(f"已有调度进程在跑(pid={old}), 本进程退出。"
                     f"要强杀请先结束它, 或删掉 {p}")
                return False
            _log(f"发现陈旧的调度锁(pid={old} 已不在), 回收后继续")
            try:
                p.unlink()
            except OSError:
                pass
            continue
        except OSError as e:      # 目录只读等极端情况: 不因为锁文件跑不起来
            _log(f"! 无法创建调度锁({e}), 继续运行(请自行确保只有一个实例)")
            return True
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    return False


def release_lock() -> None:
    if not _LOCK:
        return
    try:
        p = Path(_LOCK)
        if p.exists() and p.read_text(encoding="utf-8").strip() == str(os.getpid()):
            p.unlink()
    except OSError:
        pass


def _install_signal():
    def h(signum, frame):
        global _STOP
        _STOP = True
        _log("\n收到停止信号, 当前轮结束后退出…")

    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(s, h)
        except Exception:  # noqa: BLE001
            pass


def _rval(r, key, default=0):
    """从 dict 或 sqlite3.Row 里安全取字段。

    Row 缺字段抛 IndexError、dict 缺字段抛 KeyError —— 统一吞成 default,
    让 rank_key 对"老数据/精简行"都安全(网页批量投放传的 dict 可能不带某些列)。
    """
    try:
        v = r[key]
    except (KeyError, IndexError):
        return default
    return default if v is None else v


def rank_key(r) -> tuple:
    """同一篇多版之间的排序键(从高到低)。

    顺序: 合规 clean > 事实干净 > 文风分 > 原创分 > 配图数。

    ★ 文风分(flavor_score)以前完全不在排序里 —— 原创分高但 AI 味重的版本会
      因为"原创度高"被选中自动投出去。文风分排到原创分之前, 是因为原创度只保证
      不照搬原文, 读者真正先感知到的是"读着像不像人写的"。缺值(老数据为 0)按
      中性偏下处理, 不会压过同批正常稿。

    ★ 这是**全项目唯一的选版排序权威**: 调度器自动选版(本模块)与网页批量投放
      (server/routers/tasks.py::_choose_variant)都必须 import 它, 不要各写一份
      `max(key=...)` —— 以前批量投放另写一套、漏了文风分, 会把一眼 AI 的版本投出去。
    """
    return (1 if (_rval(r, "compliance", "clean") or "clean") == "clean" else 0,
            1 if not (_rval(r, "facts", "") or _rval(r, "facts_missing", "")) else 0,
            int(_rval(r, "flavor_score", 0) or 0),
            _rval(r, "orig_score", 0) or 0,
            _rval(r, "image_count", 0) or 0)


def auto_pick_best(article_id: int, push: bool, account_id: int | None = None) -> str:
    """从该篇各版里挑最优的一版投草稿: 原创度 safe 且分数最高。

    account_id: None = 投到这条记录出稿时指定的号(多账号下必须按记录走,
                否则 A 号的稿会被投进当前默认的 B 号草稿箱)。
    """
    from pipeline import cover_pick
    from publishers import dispatch as draft_sink

    # ★ 必须只取**目标号**的记录: 同资源多号分发时, 号A 已投 v1 不代表
    #   号B 也投过。以前不按号过滤, 号B 会看到号A 的 drafted 行直接返回
    #   "已有草稿", 结果号B/号F 的稿一直留在本地(2026-10-25 实测)。
    target_hint = int(account_id) if account_id is not None else None
    all_rows = (db.list_tasks(50, article_id=article_id, account_id=target_hint)
                if target_hint is not None
                else db.list_tasks(50, article_id=article_id))
    # ★ 已经有草稿的稿子不再改选: 改选会把 picked 换到另一个版本, 下次不带
    #   --variant 投递时就会把**另一版**投进同一个号(草稿箱里出现两份不同的稿)。
    #   要换版/换号请显式走 `main.py push --variant ... --force` 或网页。
    drafted = [r for r in all_rows if r["status"] == "drafted"]
    if drafted:
        d0 = max(drafted, key=lambda r: r["variant_no"])
        return f"已有草稿 v{d0['variant_no']}, 保持选定(要换版请显式指定版本)"

    rows = [r for r in all_rows if r["status"] == "rewritten" and r["html_path"]]
    if not rows:
        return "无可投版本"

    # 合规红线(诱导分享/夸大宣传)的版本一律不自动投
    clean = [r for r in rows if (r["compliance"] or "clean") != "block"]
    if rows and not clean:
        return "跳过: 全部版本命中合规红线(诱导/夸大), 等人工处理"
    # 与已出过的稿撞车的版本也不自动投: 同一个号连发两篇雷同稿风险太大
    nodup = [r for r in clean if not (r["dup"] or "")]
    if clean and not nodup:
        return "跳过: 全部版本与已出稿撞车, 等人工处理"

    safe = [r for r in clean if (r["orig_level"] or "") == "safe"]
    safe_ok = [r for r in safe if not (r["dup"] or "")]
    # ★ 自动投放绝不能碰 risk：auto_push_review=1 只允许 review，不允许连续照搬。
    #   以前 pool=nodup 会把 risk 一起投出去，这是真实的安全缺口。
    pushable = [r for r in nodup if (r["orig_level"] or "") in ("safe", "review")]
    if push and nodup and not pushable:
        return "跳过: 全部版本原创度 risk(连续照搬), 等人工处理"
    # ★ 含极限词（warn）的版本不自动投：广告法风险，留给人工改词后再发。
    push_clean = [r for r in pushable if (r["compliance"] or "clean") == "clean"]
    if push and pushable and not push_clean:
        return "跳过: 全部版本含合规提醒(极限词), 等人工处理"
    # ★ AI 味闸: 文风分低于下限(默认 60, 即 heavy 档)的版本不自动投。
    #   以前选版排序里根本没有 flavor_score, 结果是"原创分高但一眼 AI"的版本
    #   被自动投出去 —— 原创度只保证不照搬原文, 不保证读起来像人写的。
    min_flavor = int(settings.auto_push_min_flavor or 0)
    if min_flavor and push:
        natural = [r for r in push_clean if int(r["flavor_score"] or 0) >= min_flavor]
        if push_clean and not natural:
            return (f"跳过: 全部版本 AI 味偏重(文风分 < {min_flavor}), "
                    f"建议人工润色后再发")
        push_clean = natural
    safe_push = [r for r in safe_ok if (r["compliance"] or "clean") == "clean"]
    if min_flavor:
        safe_push = [r for r in safe_push if int(r["flavor_score"] or 0) >= min_flavor]
    if not push:
        # 只选定不投放: safe 优先, 没有 safe 也选 review 的最优版供人工确认
        pool = safe_ok or nodup or safe or clean
        is_review = (pool[0]["orig_level"] or "") != "safe"
    elif safe_push:
        pool = safe_push
        is_review = False
    elif settings.auto_push_review and push_clean:
        # 允许 review 进草稿箱(仍然只建草稿, 不群发); risk/warn 已在上面排除
        pool = push_clean
        is_review = True
    else:
        best0 = max(clean, key=rank_key)
        return f"跳过: 最优版原创度 {best0['orig_score']} 分({best0['orig_level']}), 等人工确认"

    # 同篇多版时优先投"合规通过 + 事实干净"的那版: 极限词稿虽然能发, 但没必要自动发出去;
    # 事实待核的版本哪怕原创度更高, 也不该优先于没有事实风险的版本。
    # ★ 文风分(readability)排在原创分之前: 同等的原创度下, 读起来像人写的优先。
    best = max(pool, key=rank_key)
    if not push:
        pick_acct = (target_hint if target_hint is not None
                     else int(best["account_id"] or 0))
        db.pick(article_id, best["variant_no"], account_id=pick_acct)
        tag = "review, 需人工确认" if is_review else "safe"
        return (f"已自动选定 v{best['variant_no']}(原创度 {best['orig_score']} 分/"
                f"{tag}), 未开启自动投放")

    try:
        from pathlib import Path
        target = (target_hint if target_hint is not None
                  else int(best["account_id"] or 0))
        if target in _PUSH_BAD:
            return "跳过: 该号登录态失效(本轮已标记), 请重新登录后再投"
        res = draft_sink.push_draft(
            title=best["new_title"] or best["src_title"],
            html=Path(best["html_path"]).read_text(encoding="utf-8"),
            digest=best["digest"] or "",
            cover=cover_pick.cover_for_task(best).url,
            my_links=db.my_links_of(best),
            account_id=target,
            source=best["html_path"],
            article_id=int(article_id or 0),
        )
        db.pick(article_id, best["variant_no"], account_id=target)
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET draft_media_id=?, status='drafted', "
                      "account_id=? WHERE id=?", (res.media_id, res.account_id, best["id"]))
        # ★ 登记已投: `dispatch` 只读 `pushed_accounts`、不写。原先这条自动投放路径漏了这一步,
        #   结果每小时一轮的调度每轮都认为"没投过", 会把同一篇反复投进同一个号。
        try:
            db.mark_pushed(best["id"], res.account_id, res.media_id, best["html_path"])
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 登记已投失败(下轮可能重复投): {e}")
        return (f"已投草稿 v{best['variant_no']}"
                f"{' (review, 发布前请人工确认)' if is_review else ''}"
                f"({res.account_name}): {res.message}")
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if any(k in msg for k in ("登录态", "invalid session", "cookie 失效",
                                  "未登录", "重新扫码")):
            try:
                _PUSH_BAD.add(int(target))
            except Exception:  # noqa: BLE001
                pass
        return f"投放失败: {e}"


def _probe_ok(acct) -> tuple[bool, str]:
    """投放前探活：能读列表 **且** 能写草稿才算通过。"""
    from publishers import mp_session

    ok, why = mp_session.probe(acct)
    if not ok:
        return False, why
    write_ok, wwhy = mp_session.can_edit(acct)
    return (True, "") if write_ok else (False, wwhy)


def _renew_then_reprobe(acct, why: str) -> bool:
    """探活失败时先续期一次再复查（用户 2026-11-30 口径），仍失败才放弃。

    ★ 定时任务在 06:00 出稿，而 cookie 会话常在凌晨失效 —— 先拿现有 cookie
      把会话续上（switch/keepalive 都会刷新 token 与 cookie），比直接跳过整个号
      更划算。续期失败/退避/别的进程在续 都直接返回 False，不重试不排队。
    ★ `renew_owner=haoxu` 的号由号续侧托管，本地 switch 会互相作废会话，只复查不改。
    """
    from publishers import mp_renew

    if getattr(acct, "renew_owner", "self") == "haoxu":
        _log(f"  ! 账号 {acct.id} 探活失败({why})；该号由号续托管，本地不续期")
        return False
    _log(f"  · 账号 {acct.id} 探活失败({why}) → 先用现有 cookie 续期，再复查")
    try:
        res = mp_renew.renew(acct)
        mp_renew.save_if_changed(acct, res)
        _log(f"  · 续期结果: {res.reason} {res.text[:120]}")
    except Exception as e:  # noqa: BLE001 - 续期异常按失败处理，不阻断后续日志
        _log(f"  ! 续期异常: {type(e).__name__}: {e}")
        return False
    ok, again = _probe_ok(acct)
    if ok:
        _log(f"  ✓ 续期后复查通过: 账号 {acct.id} 可以继续出稿")
    else:
        _log(f"  ✗ 续期后仍不可用({again})，本轮跳过该号")
    return ok


def run_round(days: int, limit: int, variants: int, push: bool,
              agent: bool = True, account_id: int = 0) -> int:
    """跑一轮。

    agent=True(默认): 先由决策引擎判断"该发哪几篇", 只对 publish 的动手;
                      redian 里有 60 篇候选, 但一天只值得发 3 篇, 盲目按时间顺序洗
                      会把预算浪费在没人要的资源上。
    agent=False: 老行为 —— 按 redian 的原始排序取前 N 篇。

    ★ 每轮开头先看养号稿是否到期: 养号稿的节奏(默认 3 天一篇)比轮询间隔(小时级)慢得多,
      不做"到期就出"的话, 用户得自己记着手动跑 nurture。
    """
    n = _maybe_nurture(account_id)      # 到期就顺手出一篇(不影响资源稿配额)
    _maybe_trend()                      # 顺手采一次趋势(攒够间隔才真的跑)
    _PUSH_BAD.clear()                   # 新一轮允许重试(用户可能刚重新登录)

    # 投放前先探活: 掉线的号不要先花 token 生成一堆稿再逐篇失败。
    if push:
        try:
            from publishers import dispatch as _dsp
            from publishers import mp_session, mp_store

            if _dsp.route_of(account_id) == "cookie":
                acct = mp_store.get(account_id) or mp_store.default()
                if not acct:
                    _log(f"  ! 账号 {account_id} 没有 mp 登录态 → 本轮跳过")
                    return n
                # ★ 能读列表 ≠ 能写草稿。只读 cookie 在这里就拦掉,
                #   不再"先生成 3 篇、再逐篇 200003"。
                ok, why = _probe_ok(acct)
                if not ok:
                    auth_bad = any(k in why for k in
                                   ("登录态", "cookie", "重新扫码", "invalid",
                                    "没有 mp 登录态", "不能写", "写草稿"))
                    if not auth_bad:
                        _log(f"  · 账号 {account_id} 探活异常({why}), 继续尝试出稿")
                    else:
                        # ★ 用户 2026-11-30 口径：先拿现有 cookie 续期一次再复查，
                        #   仍失败才跳过本轮（06:00 的定时任务最常撞上凌晨会话失效）。
                        if not _renew_then_reprobe(acct, why):
                            _log(f"  ! 账号 {account_id} 投放前探活失败且续期无效 → "
                                 f"本轮跳过; 请运行 python main.py mplogin "
                                 f"--account {account_id}")
                            return n
        except Exception as e:  # noqa: BLE001 - 探活异常不阻断本地出稿
            _log(f"  ! 账号 {account_id} 投放前检查异常: {e}")

    if agent:
        from pipeline import decider

        res = decider.apply(limit=limit, days=days, push=push, variants=variants,
                            account_id=account_id)
        return n + int(res.get("tasks", 0))

    done = db.attempted_ids()      # 含 dup: 撞车作废的篇不再自动重洗, 否则每小时烧一次 token
    cds = list_candidates(days=days, only_swapped=True, limit=limit, exclude_ids=done)
    if not cds:
        _log(f"[{datetime.now():%H:%M:%S}] 无新候选")
        return n
    _log(f"[{datetime.now():%H:%M:%S}] 本轮 {len(cds)} 篇 × {variants} 版")
    for cd in cds:
        tasks = runner.process(cd, variants=variants, account_id=account_id)
        ok = [t for t in tasks if t.status == "rewritten"]
        if ok:
            _log(f"    → {auto_pick_best(cd.article_id, push, account_id=account_id)}")
            n += len(ok)
        time.sleep(1.0)
    return n


def _maybe_trend() -> None:
    """趋势采样: 攒够间隔才真的跑, 且任何异常都不能拖垮出稿。

    ★ 为什么挂在出稿轮里: 验证"分数能不能预测热度"需要**时间序列**,
      时间序列只能靠"每隔几小时采一次"攒出来。让人记得手动跑等于永远不跑。

    ★ 2026-11-25 修两处会让台账僵死的地方:
      1) 只从 `decisions` 登记, 而那是空表 → 台账一直停在手工登记的 71 条。
         现在每轮先从 `rewrite_tasks` 登记我们**真的出过**的稿子。
      2) 只按分数取前 40 条采样, 又用这 40 条的最近时间判断"5 小时内采过就跳过"
         → 头部采完后整体跳过, 尾部永远轮不到。现在按"最久没采"全量轮转。
    """
    try:
        from pipeline import trend
    except Exception:      # noqa: BLE001
        return
    try:
        try:
            trend.register_ours()
        except Exception as e:  # noqa: BLE001 - 登记失败不影响采样
            _log(f"  · 趋势登记自有稿跳过: {type(e).__name__}: {e}")
        now = time.time()
        if now - trend.last_sample_at() < 5 * 3600:   # 5 小时内采过就跳过
            return
        rows = trend.pending(limit=500)
        if not rows:
            return
        m = trend.sample([r["article_id"] for r in rows])
        if m:
            _log(f"  · 趋势采样 {m} 条(验证预测准确度用, 不影响出稿)")
    except Exception as e:  # noqa: BLE001
        _log(f"  · 趋势采样跳过: {type(e).__name__}: {e}")


def _drain_nurture(account_id: int, n_new: int) -> int:
    """把积压的养号稿**按每日额度**慢慢推进草稿箱。

    ★ 用户 2026-11-30 口径: 一下投太多会被风控, 所以养号稿不走 `AUTO_PUSH`，
      也不跟着资源稿的节奏走 —— 每天每号默认只投 1 篇(`NURTURE_PUSH_PER_DAY`)。
    ★ 额度由 `nurture.push_backlog` 自己按 `drafted_at` 结算(生成≠投放,
      所以 `n_new` 不扣额度, 只在日志里说明当成稿）。
    ★ 投之前先确认这个号能写草稿(只读 cookie 会一路失败到 200003, 白跑)。
    """
    quota = max(0, int(getattr(settings, "nurture_push_per_day", 1)))
    if quota <= 0:
        return 0
    try:
        from publishers import dispatch as _dsp

        if _dsp.route_of(account_id) == "cookie":
            from publishers import mp_session, mp_store

            acct = mp_store.get(account_id) or mp_store.default()
            can, why = mp_session.can_edit(acct) if acct else (False, "没有 mp 登录态")
            if not can:
                _log(f"  · 养号稿积压投放跳过: 账号 {account_id} 不能写草稿({why})")
                return 0
        from pipeline import nurture

        out = nurture.push_backlog(account_id)
        if out:
            _log(f"  ✓ 养号稿积压投放: {len(out)} 篇(今日额度 {quota}/号"
                 f"{f', 本轮新出 {n_new} 篇' if n_new else ''})")
        return len(out)
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 养号稿积压投放失败: {e}")
        return 0


def _maybe_nurture(account_id: int = 0) -> int:
    """养号稿到期就出一篇；无论到不到期, 都按每日额度补投积压的老稿。

    任何异常都只记日志, 不能拖垮整轮资源稿。

    ★ 到期与否按**目标账号**判断：多账号下每个号各有各的 3 天周期，
      用全局状态会让 A 号的产出把 B 号的养号稿一整天都压住。
    ★ 生成用 `push=False`(只出稿), 投放统一走 `push_backlog` 的每日额度 ——
      否则一到期现场投一篇、又补投一篇积压, 一天就是 2 篇, 正是用户说的风控口径。
    """
    if not settings.nurture_enabled:
        return 0
    n_new = 0
    try:
        from pipeline import nurture

        st = nurture.status(account_id)
        if st["due"]:
            _log(f"\n养号稿到期(账号 {account_id} · 上次 {st['last_text'] or '从无'}, "
                 f"每 {st['interval_days']} 天一篇)")
            out = nurture.generate(account_id=account_id, push=False)
            if out:
                _log(f"  ✓ 养号稿已出(未投): {out[0].task.new_title}")
            n_new = len(out)
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 养号稿生成失败: {e}")
    return n_new + _drain_nurture(account_id, n_new)


def rotation_targets(all_accounts: bool, account_id: int = 0) -> list[int]:
    """这一轮要跑哪些号的 id。

    ★ account_id=0(CLI"没指定")归一成默认号的真实 id —— 与 dispatch /
      decider / runner 三处归一同一个口径: 0 不是任何真实号的 id, 不停留影子号。
    ★ all_accounts 且官方号表为空时回退 mp 后台号: 纯 cookie 矩阵(当前 5 号的
      现实)下只认 accounts 表会让 `cron --all-accounts` 直接返回 1。
    """
    if not all_accounts:
        if account_id:
            return [int(account_id)]
        from publishers import dispatch as _dsp

        return [_dsp._target_id(0)]
    from core import accounts

    targets = [a.id for a in accounts.list_accounts() if a.enabled]
    if not targets:
        from publishers import mp_store

        targets = [m.id for m in mp_store.list_enabled() if m.configured]
    return targets


def _burst_tick(targets: list[int]) -> None:
    """爆款加急检查: 只读扫描 + 发现后立即出稿(只建草稿) + 提醒。

    任何异常都只记日志 —— 爆款通道坏了不能拖垮正常调度。
    """
    if not getattr(settings, "burst_enabled", False):
        return
    try:
        from pipeline import burst

        for aid in burst.order_targets(targets):
            for msg in burst.tick(account_id=aid):
                _log(f"  🔴 爆款加急: {msg}")
        # 热点桥: 热榜爆发 → 已带链的提醒可加急 / 未转存的列清单。
        # 放在爆款之后、同一个 tick 里, 共用它的 10 分钟节奏。
        for msg in burst.hotspot_tick():
            _log(f"  🟠 热点桥: {msg}")
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 爆款检查失败: {e}")


def _rotated(targets: list[int], round_no: int) -> list[int]:
    """多号轮转时每轮换一个起点。

    ★ 实测: 固定按 [1,2,3,4,5,6] 顺序跑, 前面的号把共享候选池吃光,
      后面的号整轮 0 篇(2026-10-25: 号A/B/D 各6篇, 号E/F 0篇)。
      每轮把起点后移一位, 让每个号都有机会先挑。
    """
    if len(targets) <= 1:
        return list(targets)
    k = (max(1, round_no) - 1) % len(targets)
    return list(targets[k:] + targets[:k])


def start(interval_min: int = 0, once: bool = False, days: int = 2,
          limit: int = 3, variants: int = 3, push: bool = False,
          agent: bool = True, account_id: int = 0,
          all_accounts: bool = False) -> int:
    interval = interval_min or int(getattr(settings, "auto_interval_min", 60))
    _install_signal()
    if not acquire_lock():
        return 1

    # ★ 多账号轮转: 一个进程跑所有号, 而不是让用户开 N 个终端。
    #   每个号各自算配额/进度/养号节奏(见 decider 与 nurture 的 account_id),
    #   所以"每轮 3 篇"是**每个号** 3 篇, 不会因为号多而互相挤占。
    targets = rotation_targets(all_accounts, account_id)
    if not targets:
        _log("没有可用的账号（先 main.py account --add 或用 .env 配，"
             "或 python main.py mplogin 扫码登录 mp 后台号）")
        return 1

    _log(f"调度启动: 每 {interval} 分钟一轮 · 每轮最多 {limit} 篇 · 每篇 {variants} 版 · "
          f"自动投草稿={'是' if push else '否'} · 决策={'智能' if agent else '按时间'}")
    _log(f"目标账号: {targets if all_accounts else targets[0]}")
    _log(f"每日配额 {settings.daily_quota} 篇/号"
         + (f"（按号覆盖 {settings.daily_quota_overrides}）"
            if settings.daily_quota_overrides else "")
         + f" · 同资源冷却 {settings.cooldown_days} 天 · "
          f"养号稿每 {settings.nurture_interval_days} 天一篇"
          f" · 投放额度 {settings.nurture_push_per_day} 篇/号/天")
    if not once:
        _log("Ctrl+C 停止")

    round_no = 0
    last_burst = 0.0
    while not _STOP:
        round_no += 1
        _log(f"\n===== 第 {round_no} 轮 =====")
        order = _rotated(targets, round_no)
        if all_accounts and order != targets:
            _log(f"  本轮轮转顺序: {order}(每轮换起点, 避免后面的号永远吃不到候选)")
        for aid in order:
            if _STOP:
                break
            if all_accounts:
                _log(f"--- 账号 id={aid} ---")
            try:
                run_round(days=days, limit=limit, variants=variants, push=push, agent=agent,
                          account_id=aid)
            except Exception as e:  # noqa: BLE001
                _log(f"账号 {aid} 本轮异常: {e}")
        # 每轮结束后先做一次爆款检查；之后在分段休眠里按 BURST_CHECK_MIN 继续查。
        _burst_tick(targets)
        last_burst = time.time()
        if once or _STOP:
            break
        # 分段休眠, 便于响应 Ctrl+C
        for _ in range(interval * 60 // 5):
            if _STOP:
                break
            time.sleep(5)
            if (not _STOP
                    and time.time() - last_burst >= settings.burst_check_min * 60):
                _burst_tick(targets)
                last_burst = time.time()
    _log("调度已停止")
    release_lock()
    return 0
