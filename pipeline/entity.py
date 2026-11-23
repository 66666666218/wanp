"""实体台账 —— 判断一个「资源名」在搜一搜里到底有没有人搜。

## 为什么需要它（2026-11-20 归因）

449 篇文章里 **91.1% 的阅读来自搜一搜（src7）**，而且不是"收录/不收录"的二元结果，
是**排名位次**：src7 的分布是 1(7.7%) → 2-5(17.1%) → 6-20(20.7%) → 21-50(17.1%)
→ 51-100(15.3%) → 101-300(14.9%) → 301-1000(5.4%) → 1001+(1.8%)，近似幂律长尾。
决定位次的是**标题里那个词有多少人搜**，不是账号权重（账号间只解释 11.6% 的方差）。

由此得到两条可执行的规律：

1. **词错了，铺多少号都是 0**。拼豆速拼图纸铺 9 篇 src7 最高 15、cati 小猫测试铺 5 篇最高 20、
   出生那天的月亮 7 篇最高 14 —— 这些词本身没有搜索需求。
2. **词对了，一个号就能吃满**。同实体同日多号 73 组里，赢家占该组 src7 的**中位 72.7%**；
   按实体全周期看，**最大号占比中位 100%**（102 个实体里 85 个 ≥80%）。
   刺绣打字机：号5=1272 / 号6=101 / 号2=75 / 其余=1-3；
   七宗罪VS七美德：号15=1249 / 号7=241 / 号16=112 / 其余=19-34。
   换号摊量不是"多一个机会"，是把同一份额度浪费 N-1 次。

所以这里回答两个问题：

    verdict(entity)  这个词我们历史上有没有跑出过流量？(dead / live / unknown)
    owner(entity)    如果有，是哪个号跑出来的？(一词一号，让它连续打)

## 数据来源

只读 `memory.db` 的 `read_snapshots`（`main.py stats` / cron 每轮写）。
识别不了的号/词一律按 unknown 处理 —— **"没数据"不等于"确认没人搜"**，
和 `_f_demand` 里 `conf=0.25` 是同一个原则，不能拿未知当负面证据。
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from core.log import log as _log
from pipeline import titlecraft

#: 搜一搜渠道号（见 publishers/mp_stats.CHANNELS）。归因只认这一个渠道。
SRC_SEARCH = 7

#: 通用/营销词：剥掉它们以后剩下的才是"用户真的会去搜的那个词"。
#: ★ 这张表的口径来自官方前端 `broadcastTags`（src7=搜一搜）和标题词 lift 实盘：
#:   安装包/问卷 4.2x、小游戏 1.7x，而入口 1.0x、免费 0.7x、测试 0.3x。
_HEAT_PREFIX = re.compile(
    r"^(最近很火的|最近超火的|最近爆火的|最近爆火|全网都在找的|大家都在找的|"
    r"爆火全网的|火爆全网的|超火的|很火的|爆火的|超火的|最近|近期)")

_GENERIC = re.compile(
    r"(入口直达|直达链接|附链接|一键安装|测试可用|绿色版|无水印|附教程|"
    r"入口|直达|链接|直链|连接|获取|自取|教程|安装|下载|领取|地址|"
    r"最新|免费|限时|速存|亲测|完整版|复活版|更新|口令|一键|高清|超清|"
    r"破解|无广|最近|近期|今日|今天|全网|爆火|爆款|超火|火爆|宝藏|小众)")
_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)
#: 实体名至少 2 个字才算一个"词"，否则（"版"/"pdf"）会把不同资源混成一个。
_MIN_KEY = 2


def entity_key(title: str) -> str:
    """从标题抽「用户会去搜的那个词」，作为实体台账的键。

    优先用 `titlecraft.resource_name()`（它认得《书名号》、"21.2k Star |" 前缀、
    括号里的补充说明），再剥营销词；剥完不够 2 字就退回 `memory.topic_key`。

    ★ 必须和台账建表时用**同一个函数**，否则候选查不到自己的历史。
    """
    core = titlecraft.resource_name(title or "")
    if not core:
        try:
            from pipeline.memory import topic_key

            core = topic_key(title or "")
        except Exception:  # noqa: BLE001 - 记忆库不可用时不影响主流程
            core = ""
    # ★ resource_name 会留着"最近很火的"这类热度前缀（它本身也是搜索词），
    #   但对台账来说那是噪声 —— 「最近很火的刺绣打字机」和「刺绣打字机」
    #   必须是同一个词，否则同一个词会被拆成多个实体，赢家号统计也会散掉。
    core = _HEAT_PREFIX.sub("", (core or "").strip())
    t = _GENERIC.sub(" ", core or "")
    t = _PUNCT.sub("", t).lower()
    return t if len(t) >= _MIN_KEY else ""


# ---------------------------------------------------------------- 台账
@dataclass
class EntityStat:
    """一个实体在我们**自己号**上的历史表现。"""
    key: str = ""
    posts: int = 0                     # 我们自己发过几篇
    src7_sum: int = 0                  # 这些篇的搜一搜阅读合计
    src7_max: int = 0                  # 单篇最高
    by_account: dict[int, int] = field(default_factory=dict)   # 号 → src7 合计
    last_by_account: dict[int, str] = field(default_factory=dict)  # 号 → 最后发布日期

    def accounts(self) -> set[int]:
        return {a for a, n in self.by_account.items() if n > 0}


@dataclass
class Ledger:
    """全量台账。一次读库算完，进程内按 TTL 缓存。"""
    stats: dict[str, EntityStat] = field(default_factory=dict)
    built_at: float = 0.0

    def stat(self, key: str) -> EntityStat | None:
        return self.stats.get(key) if key else None

    def owner(self, key: str,
              enabled: set[int] | None = None) -> tuple[int, int]:
        """这个实体历史上跑出最多搜一搜流量的号 → (account_id, src7)。

        只考虑 `enabled` 里的号（停用的号不能再"占坑"）。没有历史返回 (0, 0)。
        """
        st = self.stat(key)
        if not st:
            return 0, 0
        cand = [(a, n) for a, n in st.by_account.items() if n > 0]
        if enabled is not None:
            cand = [(a, n) for a, n in cand if a in enabled]
        if not cand:
            return 0, 0
        top = max(cand, key=lambda x: (x[1], -x[0]))
        return int(top[0]), int(top[1])

    def last_post(self, key: str, account_id: int) -> str:
        """某号最近一次发这个实体的日期（YYYY-MM-DD），没有返回空串。"""
        st = self.stat(key)
        if not st:
            return ""
        return str(st.last_by_account.get(int(account_id)) or "")


#: 台账缓存：每小时每号都会调 evaluate，不能每次都全表扫描 memory.db。
_CACHE: dict[str, object] = {}
_TTL = 300.0
#: 投放/决策后台线程与请求线程会同时建台账
_lock = threading.Lock()


def memory_db_path() -> Path:
    from config.settings import settings

    return Path(settings.db_path).parent / "memory.db"


def _rows(p: Path) -> list[tuple]:
    """每篇取最新快照：(account_id, title, ref_date, total_reads, channels)。

    ★ 用 `snap_date` 判新旧，**不能用 `ref_date`**：
      `ref_date` 是**文章发布日**，同一篇的每一行快照里它都一样（这就是它们的共同点），
      拿它比较时 `>=` 恒成立 → **最后读到的旧行总能覆盖新行**。
      实测：按 11-21/11-22/11-23 顺序写入没问题（碰巧读到的是最后一行），
      但逆序写入（补历史、重跑导入）就会取到 10 阅读而不是 300。
      直方图/搜一搜权重全靠这个数字，取错会让整个实体台账失真。
    """
    sql = ("SELECT account_id, msg_id, item_idx, title, ref_date, total_reads, channels, "
           "snap_date FROM read_snapshots")
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            rows = list(c.execute(sql))
        finally:
            c.close()
    except Exception as e:  # noqa: BLE001 - 台账不可用绝不能拖垮决策
        _log(f"实体台账: 读 memory.db 失败 {e}")
        return []
    best: dict[tuple, tuple] = {}
    for aid, mid, idx, title, ref_date, total, ch, snap_date in rows:
        k = (int(aid or 0), int(mid or 0), int(idx or 0))
        prev = best.get(k)
        if prev is None or str(snap_date or "") >= str(prev[4] or ""):
            best[k] = (title, ref_date, total, ch, snap_date)
    return [(k[0], *v[:4]) for k, v in best.items()]


def build(path: Path | None = None) -> Ledger:
    """扫描快照，建全量实体台账。"""
    p = path or memory_db_path()
    lg = Ledger(built_at=time.time())
    if not p.exists():
        return lg
    for aid, title, ref_date, _total, ch in _rows(p):
        key = entity_key(title or "")
        if not key:
            continue
        try:
            chd = json.loads(ch or "{}")
        except (TypeError, ValueError):
            chd = {}
        try:
            s7 = int(chd.get(str(SRC_SEARCH)) or 0)
        except (TypeError, ValueError):
            s7 = 0
        st = lg.stats.get(key) or EntityStat(key=key)
        st.posts += 1
        st.src7_sum += s7
        st.src7_max = max(st.src7_max, s7)
        st.by_account[aid] = st.by_account.get(aid, 0) + s7
        d = str(ref_date or "")[:10]
        if d and d > st.last_by_account.get(aid, ""):
            st.last_by_account[aid] = d
        lg.stats[key] = st
    return lg


def ledger(ttl: float = _TTL) -> Ledger:
    with _lock:
        hit = _CACHE.get("lg")
    if isinstance(hit, Ledger) and time.time() - hit.built_at < ttl:
        return hit
    lg = build()
    with _lock:
        _CACHE["lg"] = lg
    return lg


def clear_cache() -> None:
    with _lock:
        _CACHE.clear()


# ---------------------------------------------------------------- 判定
def verdict(key: str, enabled: set[int] | None = None,
            min_posts: int = 3, dead_src7: int = 20) -> str:
    """这个词的历史结论。

    dead    : 我们自己发过 ≥min_posts 篇，单篇 src7 最高都 < dead_src7 → 没人搜
    live    : 有任一篇 src7 ≥ dead_src7 → 这个词有真实搜索需求
    unknown : 发得还不够多，不下结论（**不能当负面证据**）
    """
    st = ledger().stat(key)
    if not st or st.posts < max(1, int(min_posts)):
        return "unknown"
    # ★ 看**单篇最高**而不是合计: 10 篇各 3 阅读（合计 30）和 1 篇 30 阅读是完全
    #   不同的两件事 —— 前者的词没人搜（每篇都排在十屏外），后者才叫有人搜。
    if enabled is not None:
        # 只按在用号的成绩判：停用号的量不能代表"这个词还能跑"
        best = max((v for a, v in st.by_account.items() if a in enabled), default=0)
    else:
        best = st.src7_max
    return "live" if best >= max(1, int(dead_src7)) else "dead"


def handoff_days(key: str, account_id: int, today: date | None = None) -> int | None:
    """赢家号已经多少天没碰这个词了（用于判断能不能换号接力）。

    没有任何记录返回 None（调用方按"可以接力"处理）。
    """
    last = ledger().last_post(key, account_id)
    if not last:
        return None
    try:
        d = datetime.strptime(last, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (today or date.today()).toordinal() - d.toordinal()


def enabled_account_ids() -> set[int] | None:
    """在用号集合。取不到返回 None（= 不按号过滤，按全部历史算）。"""
    try:
        from publishers import mp_store

        return {int(a.id) for a in mp_store.list_enabled()}
    except Exception:  # noqa: BLE001
        return None


def describe(key: str, enabled: set[int] | None = None) -> str:
    """一行说明这个词的台账，给 CLI/日志用。"""
    st = ledger().stat(key)
    if not st:
        return f"「{key}」无历史"
    owner, top = ledger().owner(key, enabled)
    who = f"赢家号{owner}(src7 合计 {top})" if owner else "无明确赢家"
    return (f"「{key}」{st.posts} 篇 / src7 最高 {st.src7_max} / "
            f"合计 {st.src7_sum} / {who}")


def horizon(days: int = 90) -> list[dict]:
    """按 src7 合计排序的实体清单（复盘/CLI 用）。"""
    cut = (date.today() - timedelta(days=max(1, int(days)))).isoformat()
    lg = ledger()
    out = []
    for key, st in lg.stats.items():
        last = max(st.last_by_account.values(), default="")
        if last and last < cut:
            continue
        owner, top = lg.owner(key)
        out.append({"entity": key, "posts": st.posts, "src7_sum": st.src7_sum,
                    "src7_max": st.src7_max, "owner": owner, "owner_src7": top,
                    "accounts": sorted(st.accounts()), "last": last})
    out.sort(key=lambda x: -x["src7_sum"])
    return out
