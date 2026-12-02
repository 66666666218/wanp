# -*- coding: utf-8 -*-
"""赛道管理(2026-11-06 用户需求:每个号固定一个赛道)。

## 为什么需要单开一个模块
领域词汇与兼容表在 `app/infra/domains.py`(纯分类,无状态);但"账号固定
赛道"是**运营决策**,要回答的是:

- 现在矩阵里每个赛道各挂了几个号?(账号分布)
- 哪些赛道有素材没号/有号没素材?(缺口 —— 缺口=死料或空转)
- 采集该按什么词采?(采集词跟着启用账号的赛道走,不再一锅端)
- 新号来了该分到哪个赛道?(按库存缺口自动建议)

## 设计纪律
1. **赛道词汇必须与 `domains.py` 同源** —— 这里的 TRACKS 键就是
   `AccountProfile.domain` 的合法值,strategist 的画像闸
   (`p.domain != m.domain → skip`)直接靠它生效。造新词必须两边同步。
2. **固定 = 不漂移**:一旦定了赛道,plan() 画像闸保证这个号只发本赛道
   素材;换赛道必须走本模块的 `assign()`(留痕 AccountEvent),不许
   直接 UPDATE 数据库 —— 静默换赛道=人设漂移=行为画像自曝。
3. **素材无领域不许进固定赛道号**(见 strategist.plan() 的收紧):
   固定赛道的全部意义就是行为画像垂直,无主素材混进来等于白固定。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (Account, AccountEvent, AccountProfile, Material,
                           PanLink, Target, TrackDef)
from app.infra import domains
from vendor._compat import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class TrackSpec:
    """一个赛道的完整定义。键名 = `AccountProfile.domain` 合法值。"""
    #: 采集搜索词(harvest 用,必带"网盘/资源"限定词 —— 裸词命中 0% 纪律)
    keywords: tuple[str, ...]
    #: 干货工坊选题种子(比通用 _TOPICS 更贴赛道,LLM 出稿不跑题)
    topics: tuple[str, ...] = field(default=())
    #: 一句话说明(看板/接口展示)
    desc: str = ""


#: ★ 赛道注册表。键必须与 `domains.py` 的词汇表一致(考研资料/影视/小说/
#:   设计/游戏/资源)。加新赛道:这里加一行 + domains.py 兼容表加一行。
TRACKS: dict[str, TrackSpec] = {
    "影视": TrackSpec(
        keywords=("影视资源 网盘", "电影资源 网盘", "电视剧全集 网盘",
                  "短剧合集 网盘", "动漫全集 网盘", "纪录片合集 网盘"),
        topics=("追剧避坑:哪些剧不值得花时间", "找高清片源的正确姿势科普",
                "各平台片库差异的实话", "冷门高分片盘点与观看顺序建议",
                "为什么你存的片源总是糊的:画质常识拆解"),
        desc="剧集/电影/动漫资源分享与观感干货"),
    "小说": TrackSpec(
        keywords=("小说资源 网盘", "完结小说 合集 网盘", "小说合集 网盘",
                  "txt小说 网盘", "网文打包 网盘"),
        topics=("网文新人避坑:找书防骗指南", "不同渠道找书的利弊实话",
                "书荒期的高分书单与入坑顺序", "txt/epub 格式常识科普",
                "为什么你下的小说总是缺章:文件常识拆解"),
        desc="网文/出版书资源分享与书荒干货"),
    "考研资料": TrackSpec(
        keywords=("考研资料 网盘", "考研网课 网盘", "考研真题 合集 网盘",
                  "考公资料 网盘", "四六级资料 网盘"),
        topics=("考研全年时间线的真实规划", "择校最常见的三个误区拆解",
                "公共课复习资料怎么选的实话", "为什么二战容易重蹈覆辙的复盘",
                "网课老师怎么选:各科主流选择对比"),
        desc="考研/考公/四六级等备考资料与经验干货"),
    "设计": TrackSpec(
        keywords=("设计素材 网盘", "ps笔刷 合集 网盘", "ppt模板 合集 网盘",
                  "procreate笔刷 网盘", "设计教程 网盘"),
        topics=("设计新人最容易踩的软件坑", "素材网站怎么选的实话盘点",
                "笔刷/模板的正确打开方式科普", "为什么你的排版总是不协调",
                "商用素材授权常识科普"),
        desc="PS/PPT/笔刷等设计素材与教程干货"),
}

#: 别名 → 标准名。用户输入"资料"落到"考研资料"(domains.py 词汇同源)。
_ALIASES: dict[str, str] = {
    "资料": "考研资料", "教育": "考研资料", "备考": "考研资料",
    "movie": "影视", "剧": "影视", "film": "影视",
    "novel": "小说", "书": "小说", "网文": "小说",
    "design": "设计", "ps": "设计",
}


# ==================== 自定义赛道(2026-11-17 可自行设置) ====================

def _json_list(raw: str) -> list[str]:
    import json
    try:
        v = json.loads(raw or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except Exception:
        return []


#: 自定义赛道的**进程内缓存**。给那些拿不到 db 的纯函数用
#: (`warmer.keyword_variants` 被单测当纯函数调,不能塞 Session 进去)。
#: 由 `load_tracks(db)` 填充;为空时自动退回内置 4 个,不会炸。
_CUSTOM: dict[str, TrackSpec] = {}


def load_tracks(db: Session) -> dict[str, TrackSpec]:
    """**内置 ∪ 自定义** 的赛道注册表(唯一读取入口)。

    ★ 顺带把自定义赛道的识别词注册进 `domains` —— 这是「加赛道」能真正
      生效的关键一步:不注册,新赛道的素材归不进域,层里的画像闸会把
      它当"无主素材"拒发,用户看到的是"加了赛道却一条都发不出去"。
      注册幂等,所以每次读取都刷一遍是安全的。
    """
    out: dict[str, TrackSpec] = dict(TRACKS)
    _CUSTOM.clear()
    rows = db.scalars(select(TrackDef).where(
        TrackDef.enabled.is_(True)).order_by(TrackDef.id)).all()
    for r in rows:
        name = (r.name or "").strip()
        if not name or name in out:
            continue
        spec = TrackSpec(
            keywords=tuple(_json_list(r.keywords)),
            topics=tuple(_json_list(r.topics)),
            desc=r.desc or "",
        )
        out[name] = spec
        _CUSTOM[name] = spec
        if _json_list(r.patterns):
            domains.register_domain(name, _json_list(r.patterns))
    return out


def registry() -> dict[str, TrackSpec]:
    """无 db 场景用的注册表(内置 ∪ 上次读到的自定义)。"""
    return {**TRACKS, **_CUSTOM}


def define_track(db: Session, *, name: str, desc: str = "",
                 keywords: list[str] | None = None,
                 topics: list[str] | None = None,
                 patterns: list[str] | None = None) -> dict:
    """新建/更新**自定义**赛道。内置赛道不许改(随代码演进)。

    ★ 识别词是硬要求:一条识别词都不给的自定义赛道,素材永远归不进域,
      等于造了个发不出东西的空赛道。宁可在这里报错,也不让人事后再猜
      "为什么这个号不动"。
    """
    import json

    from app.infra import domains

    name = (name or "").strip()
    if not name:
        raise ValueError("赛道名不能为空")
    if len(name) > 32:
        raise ValueError("赛道名最长 32 字")
    if name in TRACKS:
        raise ValueError(f"「{name}」是内置赛道,不能改(可用别名分派,或换个名字)")
    kw = [k.strip() for k in (keywords or []) if k and k.strip()]
    tp = [t.strip() for t in (topics or []) if t and t.strip()]
    pt = [p.strip() for p in (patterns or []) if p and p.strip()]
    if not pt:
        raise ValueError("至少要给 1 条识别词 —— 否则素材归不进这个赛道,"
                         "发了也是无主素材(发不出)")

    row = db.scalars(select(TrackDef).where(TrackDef.name == name)).first()
    created = row is None
    if row is None:
        row = TrackDef(name=name)
        db.add(row)
    row.desc = (desc or "")[:200]
    row.keywords = json.dumps(kw, ensure_ascii=False)
    row.topics = json.dumps(tp, ensure_ascii=False)
    row.patterns = json.dumps(pt, ensure_ascii=False)
    row.enabled = True
    domains.register_domain(name, pt)       # 立即生效,不等重启
    db.commit()
    logger.info("赛道%s:%s(%s)", "新建" if created else "更新", name,
                f"识别词{'/'.join(pt)[:60]}")
    return {"name": name, "created": created, "desc": row.desc,
            "keywords": kw, "topics": tp, "patterns": pt}


def delete_track(db: Session, name: str) -> dict:
    """删除**自定义**赛道。有账号占着就拒绝 —— 静默把号的赛道删了,
    那些号会变成 `domain` 指向不存在赛道的孤儿(画像闸照旧拦,但看板
    上会显示成"注册表外旧领域"),人根本不知道为什么不动。
    """
    from app.infra import domains

    name = (name or "").strip()
    if name in TRACKS:
        raise ValueError(f"「{name}」是内置赛道,不能删")
    row = db.scalars(select(TrackDef).where(TrackDef.name == name)).first()
    if row is None:
        raise ValueError(f"没有自定义赛道「{name}」")
    holders = db.scalars(select(Account).where(
        Account.enabled.is_(True)).join(AccountProfile).where(
        AccountProfile.domain == name)).all()
    if holders:
        who = "、".join((a.nickname or a.label or str(a.id)) for a in holders)
        raise ValueError(f"还有 {len(holders)} 个号在这个赛道上({who}),"
                         f"先把它们换到别的赛道再删")
    # 禁用号占着也照删(它们不在生产里,拦着反而删不掉),但必须留痕 ——
    # 这些号的 domain 会指向已不存在的赛道,看板上显示成"注册表外旧领域"。
    idle = db.scalars(select(Account).where(
        Account.enabled.is_(False)).join(AccountProfile).where(
        AccountProfile.domain == name)).all()
    if idle:
        logger.warning("赛道 %s 被删除,但 %s 个已停用号仍挂在它上面(%s),"
                       "重新启用前务必先改赛道", name, len(idle),
                       "、".join((a.nickname or a.label or str(a.id)) for a in idle))
    db.delete(row)
    domains.unregister_domain(name)
    db.commit()
    logger.info("赛道删除:%s", name)
    return {"name": name, "deleted": True}


def normalize(name: str, db: Session | None = None) -> str | None:
    """用户输入 → 标准赛道名。认不得返回 None(不许静默落到错赛道)。

    传 `db` 时把自定义赛道也算进来 —— 否则用户在页面上建了「考公」,
    再想把号分过去,这里会回 "不认识的赛道"。
    """
    s = (name or "").strip()
    if not s:
        return None
    if s in TRACKS:
        return s
    if db is not None:
        hit = db.scalars(select(TrackDef).where(
            TrackDef.name == s, TrackDef.enabled.is_(True))).first()
        if hit is not None:
            return s
    return _ALIASES.get(s) or _ALIASES.get(s.lower())


def track_of(acc: Account) -> str:
    """账号的固定赛道(空串 = 未定赛道)。"""
    return acc.profile.domain if acc.profile else ""


def assign(db: Session, acc: Account, track: str, note: str = "") -> str:
    """把账号固定到赛道。**唯一合法的换赛道入口**(留痕纪律见模块头)。

    返回标准赛道名。换赛道与首次分派都走这里;与旧赛道相同则幂等跳过。
    """
    dom = normalize(track, db)
    if not dom:
        names = list(TRACKS) + [n for n in load_tracks(db) if n not in TRACKS]
        raise ValueError(f"不认识的赛道:{track!r}(可用:{'/'.join(names)})")
    old = track_of(acc)
    if old == dom:
        return dom
    if acc.profile is None:
        from app.db.models import AccountProfile
        acc.profile = AccountProfile(account_id=acc.id, domain=dom)
    acc.profile.domain = dom
    # ★ consistency 基线重置(2026-11-06):consistency_score 算的是"近 30 天
    #   行为里属于主领域的占比"(warmer._refresh_consistency),换赛道后旧
    #   行为全算"不属于" → 下次刷新直接打到 ≈0 → publisher 门禁拉黑 30 天。
    #   换赛道是显式决策,基线跟着决策走;行为占比的判定窗口改为"分派之后"
    #   (见 _refresh_consistency 的时间基线),旧账不翻。
    acc.profile.consistency_score = 1.0
    db.add(acc.profile)
    db.add(AccountEvent(
        account_id=acc.id, kind="track_assign",
        note=(note or f"赛道 {old or '(未定)'} → {dom}")[:200]))
    db.commit()
    logger.info("赛道分派:账号#%s(%s/%s)%s",
                acc.id, acc.platform, acc.label,
                (note or f"{old or '(未定)'} → {dom}"))
    return dom


# ============================ 库存盘点 ============================

def _usable_pending(db: Session) -> dict[str, int]:
    """各赛道可发 pending 素材数(链可用或无链干货)。"""
    from app.services.pan_status import is_usable

    out: dict[str, int] = {}
    for m in db.scalars(select(Material).where(
            Material.state == "pending")).all():
        if m.pan_link_id is not None and not is_usable(db.get(PanLink, m.pan_link_id)):
            continue
        out[m.domain or "(未识别)"] = out.get(m.domain or "(未识别)", 0) + 1
    return out


def overview(db: Session) -> dict:
    """赛道总览:账号分布 × 素材库存 × 目标位库存,并标出缺口。

    缺口判据(给人和 plan 前的体检用):
    - `dead_materials`:有 pending 素材但该赛道 0 个启用账号 → 死料
    - `starving_accounts`:有账号但可发库存 0 → 即将空转
    - `no_targets`:有账号但全平台 0 个该领域目标位 → 有料投不进
    """
    accts = db.scalars(select(Account).where(
        Account.enabled.is_(True))).all()
    pending = _usable_pending(db)
    # 目标位按(平台,领域)计数 —— 未打标的(domain="")算通配,单列
    tgt_rows = db.execute(select(Target.platform, Target.domain)
                          .where(Target.banned.is_(False))).all()
    tgt_count: dict[tuple[str, str], int] = {}
    for plat, dom in tgt_rows:
        tgt_count[(plat, dom or "")] = tgt_count.get((plat, dom or ""), 0) + 1

    tracks_out: list[dict] = []
    seen_domains: set[str] = set()
    registry = load_tracks(db)      # ★ 内置 ∪ 自定义:自定义赛道也要出现在看板上
    for name, spec in registry.items():
        seen_domains.add(name)
        mine = [a for a in accts if track_of(a) == name]
        n_tgt = sum(v for (p, d), v in tgt_count.items() if d == name)
        tracks_out.append({
            "track": name, "desc": spec.desc,
            "keywords": list(spec.keywords),
            "accounts": [{"id": a.id, "platform": a.platform,
                          "label": a.nickname or a.label, "state": a.state}
                         for a in mine],
            "pending_materials": pending.get(name, 0),
            "targets": n_tgt,
            "dead_materials": bool(pending.get(name, 0)) and not mine,
            "starving_accounts": bool(mine) and not pending.get(name, 0),
            "no_targets": bool(mine) and not n_tgt,
        })
    # 账号上的"野生"领域(注册表之外的旧数据)也照实展示,别藏
    extra = sorted({track_of(a) for a in accts
                    if track_of(a) and track_of(a) not in seen_domains})
    for name in extra:
        seen_domains.add(name)
        mine = [a for a in accts if track_of(a) == name]
        tracks_out.append({
            "track": name, "desc": "(注册表外旧领域,建议归入标准赛道)",
            "keywords": [], "accounts": [{"id": a.id, "platform": a.platform,
                                          "label": a.nickname or a.label, "state": a.state}
                                         for a in mine],
            "pending_materials": pending.get(name, 0),
            "targets": sum(v for (p, d), v in tgt_count.items() if d == name),
            "dead_materials": bool(pending.get(name, 0)) and not mine,
            "starving_accounts": bool(mine) and not pending.get(name, 0),
            "no_targets": bool(mine) and not sum(
                v for (p, d), v in tgt_count.items() if d == name),
        })
    return {
        "tracks": tracks_out,
        "unassigned": [{"id": a.id, "platform": a.platform,
                        "label": a.nickname or a.label} for a in accts if not track_of(a)],
        "pending_unknown_domain": pending.get("(未识别)", 0),
    }


def suggest(db: Session) -> list[dict]:
    """自动分派建议:按「素材库存 + 目标位存量」给未定赛道/全体账号排座次。

    口径:赛道得分 = 可发素材数 × 2 + 目标位数(素材是即时产能,
    目标位是持续产能)。只**建议**不落库 —— 真正固定必须人确认
    (`POST /api/tracks/assign`),这是 L1 级决策。
    """
    ov = overview(db)
    scored = sorted(ov["tracks"],
                    key=lambda t: -(t["pending_materials"] * 2 + t["targets"]))
    out = []
    for t in scored:
        if not t["keywords"] and not t["pending_materials"]:
            continue          # 注册表外旧领域不参与推荐
        out.append({"track": t["track"],
                    "score": t["pending_materials"] * 2 + t["targets"],
                    "pending_materials": t["pending_materials"],
                    "targets": t["targets"],
                    "reason": (f"可发素材 {t['pending_materials']} 条,"
                               f"目标位 {t['targets']} 个")})
    return out


# ============================ 采集联动 ============================

#: 每轮采集词上限。★ 为什么要限(2026-11-06):赛道化后并集能到 14 词,
#: 知乎/微博是**带登录态**采集,请求量一夜翻 4 倍本身就是行为特征。
#: 做法:按时段轮转(整点为相位) —— 每轮只带一批,轮次覆盖全量词,
#: 请求节奏不变、词却在换(对平台看是"这个人隔几小时搜点别的",更像真人)。
_COLLECT_CAP = 8


def collect_keywords(db: Session, st, *, rotate: bool = True) -> list[str]:
    """采集词 = 启用账号赛道的关键词并集(+ 全局兜底词),按时段轮转。

    ★ 这是"采集跟着赛道走"的接线点:以前 `_run_collect` 只用一份
    `default_keywords`,采回来的素材域与账号赛道各玩各的,死料就是这么
    堆出来的。没有启用账号(或全都没定赛道)时退回全局兜底词 —— 不许
    因为没分赛道就把采集停了。

    ★ `rotate`(2026-11-24 加):定时采集默认 True —— 带登录态的采集量
      一夜翻 4 倍本身就是行为特征,所以按时段轮转、每轮只带一批。但
      **手动点"采集一轮"必须传 False**:低频人工触发没有请求量风险,
      而轮转可能把用户刚设的自定义赛道词切掉,造成"设了赛道却采不到"
      的假象。全量返回才能让"按设置的赛道采集"真正落地。
    """
    base = [k.strip() for k in (st.default_keywords or "").split(",")
            if k.strip()]
    doms = {track_of(a) for a in db.scalars(select(Account).where(
        Account.enabled.is_(True))).all()}
    out = list(base)
    registry = load_tracks(db)      # ★ 自定义赛道的采集词也要跟着走
    for d in sorted(doms & set(registry)):
        for k in registry[d].keywords:
            if k not in out:
                out.append(k)
    if not rotate or len(out) <= _COLLECT_CAP:
        return out
    # 轮转:相位 = 当天小时序号,每轮向后滑一批,轮次覆盖全量
    import datetime as _dt

    phase = int((_dt.datetime.now().timestamp() // 3600) % len(out))
    rotated = out[phase:] + out[:phase]
    return rotated[:_COLLECT_CAP]
