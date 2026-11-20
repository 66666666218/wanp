"""爆款加急 —— 发现高阅读证据后立即出稿并提醒。

## 为什么

网盘资源/入口类内容的窗口很短：一个题材在别的号跑出 1000+ 阅读时，
等每小时一轮的普通队列排完，热度往往已经过去。这里做一条**加急通道**：

    每 10 分钟只读扫一遍候选 → 发现爆款 → 立即出稿(3 版) → 选定最优版
    → 写提醒(data/burst_alerts.jsonl) + 可选 webhook

## 铁律

- **只建草稿，绝不群发**。提醒里会明确写"请去后台手动发布"。
- 加急不突破账号安全：`BURST_DAILY_CAP` 默认 2 篇/天，独立于普通配额；
  普通配额已满时是否还加急由 `BURST_OVER_QUOTA` 控制。
- 同一篇一天只提醒一次；已经出过稿的不会再出（`decider.evaluate` 已排除）。

## 判定

`max(本文 read_num, 同题/同资源最高 read_num) >= BURST_READ`（默认 1000）。
>= 2× 阈值标记为「强爆款」。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests

from config.settings import settings
from core import db
from core.log import log as _log

_lock = threading.Lock()
#: 号 → (缓存时间, 是否可写, 原因)。写权限探测要 GET 编辑器页, 5 分钟内复用。
_WRITE_CACHE: dict[int, tuple[float, bool, str]] = {}


def _write_ok(acct_id: int, ttl: int = 300) -> tuple[bool, str]:
    """这个号现在能不能写草稿。只读号不该先出稿再投放失败。"""
    from publishers import mp_session, mp_store

    a = mp_store.get(acct_id) or mp_store.default()
    if not a:
        return False, "没有 mp 登录态"
    key = int(getattr(a, "id", 0) or acct_id)
    hit = _WRITE_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1], hit[2]
    can, why = mp_session.can_edit(a)
    _WRITE_CACHE[key] = (time.time(), can, why)
    return can, why


@dataclass
class BurstSignal:
    cd: object
    level: str          # burst / strong
    max_read: int
    own_read: int
    peer_read: int
    score: float = 0.0
    age_days: float | None = None
    reason: str = ""

    @property
    def article_id(self) -> int:
        return int(getattr(self.cd, "article_id", 0) or 0)

    @property
    def title(self) -> str:
        return str(getattr(self.cd, "title", "") or "")


# ---------------------------------------------------------------- 状态
def _state_path() -> Path:
    return Path(settings.db_path).parent / "burst_state.json"


def _alerts_path() -> Path:
    return Path(settings.db_path).parent / "burst_alerts.jsonl"


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _load_state() -> dict:
    p = _state_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        d = {}
    if d.get("date") != _today():
        d = {"date": _today(), "generated": {}, "articles": {}, "alerted": {}}
    d.setdefault("generated", {})
    d.setdefault("articles", {})
    d.setdefault("alerted", {})
    # 兼容旧格式：generated 的 key 是纯 article_id（全局共享名额）。
    # 迁移到 articles（当天全局已出过的稿件），generated 只保留 "账号:文章"。
    gen = d.get("generated") or {}
    if any(str(k).isdigit() for k in gen):
        new_gen, arts = {}, dict(d.get("articles") or {})
        for k, v in gen.items():
            if str(k).isdigit():
                arts.setdefault(str(k), [])
            else:
                new_gen[str(k)] = v
        d["generated"], d["articles"] = new_gen, arts
    # ★ articles 从 {文章: 单个号} 升级为 {文章: [号, ...]}。
    #   旧值可能是 int（老格式）或 0（占位），统一规范成列表。
    arts = {}
    for k, v in (d.get("articles") or {}).items():
        if isinstance(v, (list, tuple)):
            arts[str(k)] = [int(x) for x in v if int(x) > 0]
        elif isinstance(v, (int, float)) and int(v) > 0:
            arts[str(k)] = [int(v)]
        else:
            arts[str(k)] = []
    d["articles"] = arts
    return d


def _article_accounts(st: dict, article_id: int) -> list[int]:
    """这篇文章今天已经交给过哪些号（去重、保序）。"""
    raw = (st.get("articles") or {}).get(str(int(article_id)))
    if not raw:
        return []
    return [int(x) for x in raw]


def _res_accounts(st: dict, cd) -> list[int]:
    """同一**资源**今天已经交给过哪些号（跨文章聚合）。

    ★ 不能按 article_id 记账: 一个资源在 redian 里常对应多篇文章
      (#12341 / #12335 同属 f365b97afaf6), 各篇文章从 0 开始数,
      8 + 2 = 10 个号, 上限等于没有 —— 11-17 实测 13 个号全铺了同一个资源。
    ★ 两处都要合并: burst_state 记的是"本加急通道交出去的号",
      本地库记的是"普通调度已经推进过的号", 只看一边都会漏。
    """
    accs: set[int] = set(
        _article_accounts(st, int(getattr(cd, "article_id", 0) or 0)))
    res_key = str(getattr(cd, "res_key", "") or "")
    if res_key:
        try:
            from pipeline import decider

            accs |= set(decider.today_resource_accounts().get(res_key, set()))
        except Exception:  # noqa: BLE001 - 统计失败按"没铺过"处理, 由 decider 主闸兜底
            pass
    return sorted(int(a) for a in accs if int(a) > 0)


def _acct_key(account_id: int, article_id: int) -> str:
    return f"{int(account_id)}:{int(article_id)}"


def _per_acct_count(st: dict, account_id: int) -> int:
    prefix = f"{int(account_id)}:"
    return sum(1 for k in (st.get("generated") or {}) if str(k).startswith(prefix))


def order_targets(targets: list[int]) -> list[int]:
    """按 BURST_PRIORITY_ACCOUNTS 排序（强号优先），未列出的按 id 排在后面。"""
    pri = [int(x) for x in (getattr(settings, "burst_priority_accounts", []) or [])]
    pos = {aid: i for i, aid in enumerate(pri)}
    return sorted((int(t) for t in targets),
                  key=lambda a: (pos.get(a, len(pri)), int(a)))


def _save_state(d: dict) -> None:
    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 爆款状态写入失败: {e}")


def clear_state() -> None:
    for p in (_state_path(), _alerts_path()):
        try:
            p.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 判定
def detect(cd) -> BurstSignal | None:
    own = int(getattr(cd, "read_num", 0) or 0)
    peer = int(getattr(cd, "peer_read", 0) or 0)
    n = max(own, peer)
    th = max(1, int(settings.burst_read or 1000))
    if n < th:
        return None

    # ★ 时效门槛: 高阅读 + 太老 = 历史数据, 不是当下机会。
    #   资源第 4 天约走完一半传播, 7 天 60%, 14 天 100%。
    age = None
    try:
        from pipeline.decider import _age_days

        age = _age_days(cd)
    except Exception:  # noqa: BLE001
        age = None
    if age is not None and age > settings.burst_max_age_days:
        return None

    level = "strong" if n >= th * 2 else "burst"
    if own >= th:
        reason = f"本文阅读 {own}"
    else:
        reason = f"同题/同资源最高阅读 {peer}"
    if age is not None:
        reason += f" · 发布 {age:.1f} 天"
    else:
        reason += " · 发布时间未知"
    return BurstSignal(cd=cd, level=level, max_read=n, own_read=own,
                       peer_read=peer, age_days=age, reason=reason)


def scan(days: int = 7, pool: int = 0, account_id: int = 0,
         limit: int = 3) -> list[BurstSignal]:
    """只读扫描当前候选里的爆款。不生成、不写库。"""
    if not settings.burst_enabled:
        return []
    from pipeline import decider

    try:
        ds = decider.evaluate(days=days, pool=pool or settings.decide_pool,
                              account_id=account_id)
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 爆款扫描失败: {e}")
        return []
    out: list[BurstSignal] = []
    max_res_acc = int(getattr(settings, "decide_max_accounts_per_res", 0) or 0)
    for d in ds:
        if d.blocks:
            continue
        # ★ 资源覆盖上限必须在这里也挡一道: 加急走的是 evaluate → scan → generate,
        #   不经过 allocate 的 hold, 只看 blocks 的话爆款加急会把它整个绕过去
        #   (2026-11-15 实测: 04:20 加急 + 05:06 正常轮, 同一个号 46 分钟内同一资源两篇)。
        if max_res_acc and not getattr(d, "res_self", False) \
                and int(getattr(d, "res_cov", 0) or 0) >= max_res_acc:
            continue
        sig = detect(d.cd)
        if sig:
            sig.score = float(d.score or 0)
            out.append(sig)
    out.sort(key=lambda s: -s.max_read)
    return out[:max(1, limit)]


# ---------------------------------------------------------------- 热点信号
def alert_hotspot_ready(rep) -> list[str]:
    """把热点桥里「已带我方链」的题材转成加急信号并提醒。

    ★ 这条路**不替代**阅读阈值, 而是并列: 阅读还没破千、但题材已经冲上多平台
      热榜时, 提前告知"现在就有现成带链的稿子可以加急"。真正出稿仍走 `generate`,
      受全部名额/配额/停铺约束 —— 这里只负责"发现 + 通知", 不绕闸。

    返回人话结果, 供命令/调度打印。
    """
    if not rep or not rep.ready:
        return []
    fresh = _hotspot_new("hot", [m.article_id for m in rep.ready])
    out: list[str] = []
    for m in rep.ready:
        if m.article_id not in fresh:
            continue
        text = (f"【热点加急】#{m.article_id}「{m.title[:36]}」\n"
                f"{m.reason} · 成品已带我方链, 可立即加急出稿\n"
                f"命令: python main.py burst --generate --id {m.article_id}")
        _log("🟠 " + text.replace("\n", " | "))
        _write_alert({"kind": "hotspot", "article_id": m.article_id,
                      "title": m.title, "reason": m.reason,
                      "event": m.event.title, "platforms": m.event.platforms})
        _post_webhook(text)
        out.append(f"[热点] #{m.article_id} {m.title[:30]} → {m.reason}")
    return out


def alert_hotspot_pending(rep) -> list[str]:
    """「别人发了带盘链、我方尚未转存」的题材 —— 只能提醒, 不能替它转存。

    ★ 本仓库没有转存能力(见 sources/hotspot.py 顶部边界说明)。转存由上游 redian
      完成; 这里把清单推给人, 让人去 redian 侧确认转存, 或等 redian 采到
      `my_pan_urls` 后自动进候选池。
    """
    from sources import hotspot

    if not rep or not rep.pending:
        return []
    fresh = _hotspot_new("pending", [m.article_id for m in rep.pending])
    if not fresh:
        return []
    lines = hotspot.pending_lines(rep)
    # 只保留今天还没提醒过的条目, 避免每 10 分钟重复刷同一条
    lines = [ln for ln, m in zip(lines, rep.pending) if m.article_id in fresh]
    text = ("【热点待转存】以下题材正在热榜爆发, 有人已发带盘链文章, 但我方还没转存:\n"
            + "\n".join(lines)
            + "\n转存由 redian 侧完成, 转好后会自动进入候选池; 本工具不自行转存。")
    _log("🟡 " + text.replace("\n", " | "))
    _write_alert({"kind": "hotspot_pending",
                  "items": [{"article_id": m.article_id, "title": m.title,
                             "event": m.event.title, "pan_urls": m.pan_urls[:200]}
                            for m in rep.pending]})
    _post_webhook(text)
    return [x for x in lines]


def _hotspot_new(bucket: str, ids: list[int]) -> set[int]:
    """返回今天还没在 `bucket` 里提醒过的 article_id, 并记账。

    ★ 热点扫描跑在 10 分钟一次的循环里, 热点本身会持续几小时。不记当日已提醒,
      同一条会每 10 分钟推一次 webhook, 一上午能刷几十条。与 `alert()` 的
      "同一篇一天一次"口径对齐。
    """
    if not ids:
        return set()
    fresh: set[int] = set()
    with _lock:
        st = _load_state()
        seen = st.setdefault("hotspot_alerted", {}).setdefault(bucket, [])
        seen_set = {int(x) for x in seen}
        for i in ids:
            if int(i) not in seen_set:
                fresh.add(int(i))
                seen.append(int(i))
        _save_state(st)
    return fresh


def _write_alert(rec: dict) -> None:
    """追加一条提醒到 burst_alerts.jsonl(与 alert() 共用同一个文件)。"""
    rec = {"ts": time.time(),
           "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **rec}
    try:
        p = _alerts_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 热点提醒写入失败: {e}")


def hotspot_tick(days: int = 3) -> list[str]:
    """调度器每轮调用: 扫热点 → 已带链的提醒可加急, 未转存的列清单。"""
    if not (settings.burst_enabled and settings.hotspot_bridge):
        return []
    from sources import hotspot

    try:
        rep = hotspot.scan(days=days)
    except Exception as e:  # noqa: BLE001 - 热点桥失败绝不能拖垮主调度
        _log(f"  ! 热点桥扫描失败: {e}")
        return []
    if not rep:
        return []
    _log("  " + hotspot.report_text(rep))
    return alert_hotspot_ready(rep) + alert_hotspot_pending(rep)


# ---------------------------------------------------------------- 提醒
def _post_webhook(text: str) -> bool:
    url = (settings.burst_alert_webhook or "").strip()
    if not url:
        return False
    kind = (settings.burst_alert_kind or "generic").strip().lower()
    if kind == "feishu":
        payload = {"msg_type": "text", "content": {"text": text}}
    elif kind in ("serverchan", "server_chan"):
        payload = {"title": "公众号爆款发现", "desp": text}
    else:
        payload = {"text": text}
    try:
        r = requests.post(url, json=payload, timeout=8)
    except Exception as e:  # noqa: BLE001 - 提醒失败不能影响出稿
        _log(f"  ! 爆款 webhook 发送失败: {e}")
        return False
    if not (200 <= r.status_code < 300):
        _log(f"  ! 爆款 webhook HTTP {r.status_code}: {r.text[:160]}")
        return False
    # 飞书/ServerChan 失败时也可能返回 HTTP 200 + 非零 code, 必须看 body。
    try:
        js = r.json()
    except Exception:  # noqa: BLE001
        js = None
    if isinstance(js, dict):
        code = js.get("code", js.get("StatusCode"))
        if code is not None and int(code) != 0:
            _log(f"  ! 爆款 webhook 返回错误: code={code} msg={str(js.get('msg'))[:120]}")
            return False
    return True


def send_test(text: str = "gzhzdfw 爆款提醒测试") -> bool:
    """发一条测试消息，用来验证飞书/ServerChan webhook 是否配好。"""
    if not (settings.burst_alert_webhook or "").strip():
        _log("  ! 未配置 BURST_ALERT_WEBHOOK, 无法发送测试")
        return False
    ok = _post_webhook(text)
    _log(f"  {'✓ 测试提醒已发送' if ok else '✗ 测试提醒发送失败'}")
    return ok


def alert(sig: BurstSignal, kind: str = "found", message: str = "") -> None:
    """写提醒记录 + 日志 + 可选 webhook。同一篇同一天只提醒一次(found)。"""
    with _lock:
        st = _load_state()
        aid = str(sig.article_id)
        if kind == "found" and aid in st["alerted"]:
            return
        st["alerted"][aid] = time.time()
        _save_state(st)

    extra = f" · {message}" if message else ""
    text = (f"【爆款{'强' if sig.level == 'strong' else ''}】#{sig.article_id} "
            f"「{sig.title[:40]}」\n{sig.reason} · 决策分 {sig.score:.1f}"
            f"{extra}\n只建草稿，请尽快去公众号后台手动发布。")
    _log("🔴 " + text.replace("\n", " | "))

    rec = {
        "ts": time.time(),
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "article_id": sig.article_id,
        "title": sig.title,
        "level": sig.level,
        "max_read": sig.max_read,
        "own_read": sig.own_read,
        "peer_read": sig.peer_read,
        "score": sig.score,
        "reason": sig.reason,
        "kind": kind,
        "message": message,
    }
    try:
        p = _alerts_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 爆款提醒写入失败: {e}")
    _post_webhook(text)


# ---------------------------------------------------------------- 加急出稿
def _acct(account_id: int) -> int:
    try:
        from publishers import dispatch
        return int(dispatch._target_id(account_id) or account_id or 0)
    except Exception:  # noqa: BLE001
        return int(account_id or 0)


def _quota_full(account_id: int) -> bool:
    acct = account_id if settings.per_account_progress else None
    try:
        return db.advanced_today(acct) >= settings.quota_for(acct)
    except Exception:  # noqa: BLE001
        return False


def _paused(account_id: int) -> bool:
    """每日配额为 0 = 该号已停铺（人工决定），加急通道也必须尊重。

    ★ 2026-11-19：只用 `_quota_full` 挡不住 —— 配额 0 时它是 `0 >= 0` = True，
      但 `generate()` 里那句判定带 `and not burst_over_quota`，而
      `BURST_OVER_QUOTA=1`（默认）会把条件短路掉，于是停铺号照样被加急出稿
      （实测号 9 在 2026-11-19 00:11 仍被出了 2 篇）。
    停铺是「别碰这个号」的人工决定，和「今天名额用完了」不是一回事：
    后者允许超额加急，前者不允许。只有 `force=True`（人工显式放行）可以突破。
    """
    acct = account_id if settings.per_account_progress else None
    try:
        return int(settings.quota_for(acct)) <= 0
    except Exception:  # noqa: BLE001
        return False


def _daily_limit(level: str) -> int:
    """普通爆款 2 篇/天；强爆款额外 2 篇/天。"""
    base = max(0, int(settings.burst_daily_cap or 0))
    extra = max(0, int(getattr(settings, "burst_strong_extra", 0) or 0))
    return base + (extra if level == "strong" else 0)


def generate(sig: BurstSignal, account_id: int = 0, force: bool = False) -> str:
    """给爆款立即出稿(只出稿+选版, 不投递)。返回人话结果。

    force=True: 人工放行，忽略该号/全局加急名额与普通每日配额
    （用于"看到好爆款但加急已满"的场景，仍会写状态防重复）。

    名额口径:
    - 每号每天 `BURST_DAILY_CAP` 篇（强爆款 + `BURST_STRONG_EXTRA`）；
    - 全局每天 `BURST_GLOBAL_CAP` 篇（按"出稿次数"计，不是"文章篇数"）；
    - **同一篇文章当天可以交给多个号**（2026-11-17 起）：运营口径是
      "可以发重复的，只要是爆款文章就行"。每个号仍各出各的版本，
      跨号文字撞车由 runner 的跨号去重指令 + `CROSS_ACCOUNT_DEDUP` 管。
      同一"号+文章"当天仍只出一次（`generated[key]`）。
      总铺量另有 `DECIDE_MAX_ACCOUNTS_PER_RES` 兜底。
    """
    if not settings.burst_auto_gen and not force:
        return "仅提醒(未开启自动出稿)"
    if settings.burst_daily_cap <= 0 and not force:
        return "仅提醒(加急名额为 0)"

    acct = _acct(account_id)
    can, why = _write_ok(acct)
    if not can:
        return f"该号只读({why}), 跳过加急"
    if not force and _paused(acct):
        return (f"号{acct}已停铺(每日配额为 0), 跳过加急；"
                f"人工放行: python main.py burst --generate "
                f"--id {sig.article_id} --force --account {acct}")
    key = _acct_key(acct, sig.article_id)
    with _lock:
        st = _load_state()
        if key in st["generated"]:
            return f"号{acct}今天已为该篇加急出过稿"
        limit = _daily_limit(sig.level)
        used = _per_acct_count(st, acct)
        if not force and used >= limit:
            return (f"号{acct}今日加急名额已满({used}/{limit})；可手动放行: "
                    f"python main.py burst --generate --id {sig.article_id} "
                    f"--force --account {acct}")
        # ★ 全局名额按"出稿次数"计（每号一篇算一次），不是按文章篇数。
        #   旧口径用 len(articles) 会把"同一爆款铺 3 个号"只算 1 次，
        #   于是全局 cap 形同虚设；反过来也不能按文章数卡，否则一篇爆款就占满。
        gcap = int(getattr(settings, "burst_global_cap", 0) or 0)
        total_gen = len(st.get("generated") or {})
        if not force and gcap and total_gen >= gcap:
            return (f"今日全局加急名额已满({total_gen}/{gcap})；可手动放行: "
                    f"python main.py burst --generate --id {sig.article_id} "
                    f"--force --account {acct}")
        if not force and _quota_full(acct) and not settings.burst_over_quota:
            return (f"号{acct}今日配额已满, 仅提醒(未开超额加急)；可手动放行: "
                    f"python main.py burst --generate --id {sig.article_id} "
                    f"--force --account {acct}")
        # ★ 单资源铺号上限：加急通道也要守，否则一个爆款能把 13 个号全铺一遍。
        #   必须按**资源**（不是 article_id）统计 —— 同一资源常有多篇文章,
        #   按文章各数各的会让 8 的上限变成 8×N。
        max_res_acc = int(getattr(settings, "decide_max_accounts_per_res", 0) or 0)
        done_accs = _res_accounts(st, sig.cd)
        if (not force and max_res_acc
                and acct not in done_accs and len(done_accs) >= max_res_acc):
            return (f"该资源今天已铺 {len(done_accs)} 个号(上限 {max_res_acc})；"
                    f"可手动放行: python main.py burst --generate "
                    f"--id {sig.article_id} --force --account {acct}")

    # 该号已有这篇的成稿就不要重复出（跨号仍允许，所以必须带 account_id）
    try:
        if db.list_tasks(1, article_id=sig.article_id, account_id=acct):
            return f"号{acct}已有成稿记录, 跳过"
    except Exception:  # noqa: BLE001
        pass

    from pipeline import runner
    from pipeline.scheduler import auto_pick_best

    try:
        tasks = runner.process(sig.cd, variants=settings.default_variants,
                               account_id=acct, push=False)
    except Exception as e:  # noqa: BLE001
        return f"出稿失败: {e}"
    good = [t for t in tasks if t.status == "rewritten"]
    if not good:
        return "出稿无有效版本"
    try:
        pick = auto_pick_best(sig.article_id, bool(settings.burst_auto_push),
                              account_id=acct)
    except Exception as e:  # noqa: BLE001
        pick = f"选版/投放失败: {e}"
    with _lock:
        st = _load_state()
        st["generated"][key] = time.time()
        accs = st.setdefault("articles", {}).setdefault(str(sig.article_id), [])
        if acct not in accs:
            accs.append(acct)
        _save_state(st)
    return f"草稿已出 {len(good)} 版; {pick}" + ("（手动放行）" if force else "")


def tick(account_id: int = 0, days: int = 7, limit: int = 3) -> list[str]:
    """调度器每 N 分钟调用一次: 扫描 → 加急出稿 → 提醒。"""
    if not settings.burst_enabled:
        return []
    aid = _acct(account_id)
    out: list[str] = []
    for sig in scan(days=days, account_id=account_id, limit=limit):
        st = _load_state()
        # 只按"号+文章"去重：同一个爆款要能换号继续铺（运营口径）。
        if _acct_key(aid, sig.article_id) in st["generated"]:
            continue
        if str(sig.article_id) in st["alerted"] and not settings.burst_auto_gen:
            continue
        msg = generate(sig, account_id=account_id) if settings.burst_auto_gen else ""
        kind = ("draft" if (msg.startswith("草稿已出")
                            and ("已投草稿" in msg or "已有草稿" in msg
                                 or "已自动选定" in msg))
                else "found")
        label = f"号{aid}"
        alert(sig, kind=kind,
              message=(f"[{label}] {msg}" if msg else f"[{label}] 仅提醒"))
        out.append(f"[{label}] #{sig.article_id} {sig.title[:30]} → {msg or '仅提醒'}")
    return out
