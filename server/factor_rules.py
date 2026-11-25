"""服务端因子提取（只依赖标准库）。

2.1.3 起 `/decide` 不再信任客户端上传的因子分数：客户端只发候选的**原始字段**
（标题/正文/引用数/阅读数/盘链/时间/本号历史标题），由服务端重新计算
supply/bench/money/fresh/fit/risk 六项。

demand/memory/heat 依赖客户端本地的 redian 数据与记忆库，云端没有这些数据，
只能接收客户端提炼后的信号（score/conf/note），并在结果里标明来源。这是
"特征上云"的边界：能重算的必须重算，不能重算的至少不参与权重/阈值决策。
"""
from __future__ import annotations

import math
import os
import time
from datetime import datetime

try:  # 仓库内
    from server import cloud_data as _cd
except ImportError:  # 部署到 license_server 时
    try:
        import gzh_cloud as _cd
    except ImportError:  # 没有数据快照也不影响确定性因子
        _cd = None


READ_REF = 9000.0

HIGH_VALUE = ("课程", "教程", "网课", "训练营", "全套", "合集", "真题", "模拟卷",
              "模板", "素材", "插件", "源码", "软件", "工具", "字体", "笔刷",
              "预设", "lut", "资料", "讲义", "笔记", "岗位表", "报名表", "课件",
              "电子书", "pdf", "epub", "kindle", "有声书", "字帖", "题库")
LOW_VALUE = ("壁纸", "头像", "表情包", "背景图", "图片", "高清图", "朋友圈背景")

CATEGORIES = [
    ("考试资料", ("真题", "考试", "公务员", "考研", "教资", "四六级", "岗位表", "资格证",
                  "事业单位", "面试题", "模拟卷", "题库", "国考", "省考", "选调")),
    ("设计制图", ("ps", "ai教程", "cdr", "3d", "建模", "渲染", "cad", "图纸", "procreate",
                  "blender", "c4d", "笔刷", "lut", "预设", "调色")),
    ("课程教程", ("课程", "教程", "网课", "训练营", "讲解", "从入门到", "入门到精通",
                  "系统课", "系列课", "大模型", "python", "java", "剪辑课")),
    ("软件工具", ("软件", "插件", "工具", "破解", "安装包", "绿色版", "客户端", "脚本",
                  "小程序", "app", "导航站", "去水印", "下载器")),
    ("模板素材", ("模板", "素材", "字体", "简历", "合同", "ppt", "表格", "excel",
                  "word", "海报", "排版", "文案库", "图标", "计划表", "清单",
                  "打卡表", "日程表", "手账")),
    ("电子书", ("电子书", "pdf", "epub", "书籍", "txt", "小说", "全集", "书单", "kindle")),
    ("影视音乐", ("电影", "剧集", "动漫", "电视剧", "音乐", "无损", "专辑", "纪录片",
                  "综艺", "字幕")),
    ("壁纸头像", ("壁纸", "头像", "背景图", "表情包", "图片", "高清图", "朋友圈背景")),
]
CAT_OTHER = "其它"

LABELS = {
    "demand": "需求强度", "supply": "供给热度", "bench": "对标验证",
    "money": "变现力", "fresh": "时效", "fit": "账号匹配",
    "memory": "数据记忆", "risk": "风险", "heat": "热度窗口",
}


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _score(v) -> float:
    return max(0.0, min(100.0, _f(v)))


def _conf(v, default: float = 1.0) -> float:
    return max(0.0, min(1.0, _f(v, default)))


def _ts(s: str) -> float | None:
    s = (s or "").strip().replace("/", "-")
    if not s:
        return None
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:len(fmt) + 2].strip(), fmt).timestamp()
        except ValueError:
            continue
    return None


def category(title: str) -> str:
    t = (title or "").lower()
    if not t:
        return CAT_OTHER
    best, best_s = CAT_OTHER, 0
    for name, kws in CATEGORIES:
        s = sum(len(k) for k in kws if k in t)
        if s > best_s:
            best, best_s = name, s
    return best


def _factor(key: str, score: float, note: str, conf: float = 1.0) -> dict:
    return {"key": key, "label": LABELS[key], "score": round(_score(score), 1),
            "conf": round(_conf(conf), 2), "note": note}


def supply(raw: dict) -> dict:
    n = max(int(_f(raw.get("res_repost"))), int(_f(raw.get("repost"))))
    if n <= 0:
        return _factor("supply", 0, "无其他文章引用该资源(孤例, 未经市场验证)")
    if n == 1:
        return _factor("supply", 8, "只有本篇引用 → 孤例, 尚未形成复发现象")
    s = min(100.0, 100 * math.log1p(n) / math.log1p(20))
    parts = []
    if int(_f(raw.get("res_repost"))) > 1:
        parts.append(f"同盘链 {int(_f(raw.get('res_repost')))} 篇")
    if int(_f(raw.get("repost"))) > 1:
        parts.append(f"同标题 {int(_f(raw.get('repost')))} 个号")
    return _factor("supply", s, " + ".join(parts) + " → 已被反复验证")


def bench(raw: dict) -> dict:
    read = int(_f(raw.get("read_num")))
    if read > 0:
        s = 25 + 75 * math.log1p(read) / math.log1p(READ_REF)
        return _factor("bench", min(100.0, s), f"原文阅读 {read}", 1.0)
    peer = int(_f(raw.get("peer_read")))
    if peer > 0:
        s = 25 + 75 * math.log1p(peer) / math.log1p(READ_REF)
        return _factor("bench", min(100.0, s), f"同题/同资源最高阅读 {peer}", 0.6)
    n = max(int(_f(raw.get("res_repost"))), int(_f(raw.get("repost"))))
    if n >= 8:
        return _factor("bench", 55, f"无阅读数; 但同资源被 {n} 篇引用 → 覆盖面强", 0.5)
    if n >= 3:
        return _factor("bench", 50, f"无阅读数; 同资源 {n} 篇引用 → 覆盖面一般", 0.4)
    return _factor("bench", 45,
                   "无阅读数(近期候选 100% 缺失) → 无法对标，本因子已按低置信度降权",
                   0.3)


def money(raw: dict, dem: dict | None = None) -> dict:
    urls = raw.get("my_pan_urls") or []
    if not urls:
        return _factor("money", 0, "无我方网盘链接 → 发出去等于替别人引流")
    s = 58.0 + min(24.0, (len(urls) - 1) * 12)
    t = str(raw.get("title") or "").lower()
    if any(k in t for k in HIGH_VALUE):
        s += 18
        note = "高价值资源(课程/模板/软件), 转存意愿强"
    elif any(k in t for k in LOW_VALUE):
        s += 5
        note = "图集类资源, 量大但单用户价值低"
    else:
        note = "一般资源"
    if dem is None:
        dem = (raw.get("signals") or {}).get("demand") or {}
    # 云端需求结果用 paid_n，客户端本地信号用 paid —— 两种来源都要认。
    if dem.get("paid") or int(_f(dem.get("paid_n"))) > 0:
        s += 8
        note += f"; 闲鱼有人在卖 ¥{_f(dem.get('price_p50')):.2f}(已验证有人付费)"
    return _factor("money", min(100.0, s),
                   f"我方 {len(urls)} 条盘链 / {note}")


def fresh(raw: dict) -> dict:
    t = _ts(str(raw.get("publish_at") or "")) or _ts(str(raw.get("created_at") or ""))
    if not t:
        return _factor("fresh", 50, "无发布时间, 按中性计")
    d = max(0.0, (time.time() - t) / 86400)
    if d <= 1:
        s = 100.0
    elif d <= 3:
        s = 92.0
    elif d <= 7:
        s = 82.0
    elif d <= 14:
        s = 68.0
    elif d <= 30:
        s = 52.0
    elif d <= 60:
        s = 34.0
    else:
        s = 18.0
    return _factor("fresh", s, f"原文发布于 {d:.0f} 天前")


def fit(raw: dict) -> dict:
    cat = category(str(raw.get("title") or ""))
    hist = [str(x) for x in (raw.get("history_titles") or []) if str(x).strip()]
    if cat == CAT_OTHER:
        return _factor("fit", 50, "标题无法归类到具体类目 → 按中性计")
    if len(hist) < 5:
        return _factor("fit", 50, f"本号历史仅 {len(hist)} 篇, 样本不足 → 按中性计")
    cats: dict[str, int] = {}
    for t in hist:
        c = category(t)
        if c != CAT_OTHER:
            cats[c] = cats.get(c, 0) + 1
    if not cats:
        return _factor("fit", 50, "本号历史也无明确类目 → 按中性计")
    if cat in cats:
        return _factor("fit", 100, f"「{cat}」是本号已发类目({cats[cat]} 篇), 受众画像一致")
    top, n = max(cats.items(), key=lambda kv: kv[1])
    return _factor("fit", 55, f"「{cat}」是新类目(本号以「{top}」为主 {n} 篇), 会拉低垂直度")


def risk(raw: dict, policy_eval=None) -> tuple[dict, list[str]]:
    """返回 (risk 因子, 硬红线)。policy_eval(title, content)->(verdict, reasons)。"""
    title = str(raw.get("title") or "")
    content = str(raw.get("content") or "")[:2000]
    hard: list[str] = []
    if policy_eval:
        verdict, reasons = policy_eval(title, content)
        if verdict == "deny":
            hard = [str(x) for x in reasons if str(x).strip()]
            return _factor("risk", 0, "、".join(hard) or "内容命中红线"), hard
        if verdict == "hold":
            return (_factor("risk", 62, "、".join(str(x) for x in reasons) or
                            "广告法极限词(发布前需人工确认)"), hard)
    s = 100.0
    notes: list[str] = []
    if len(content) < 200:
        s -= 8
        notes.append("无正文缓存, 完全依赖实时抓取")
    return _factor("risk", s, "、".join(notes) or "无合规风险"), hard


def _cloud_demand(raw: dict) -> tuple[dict, dict] | None:
    """返回 (demand 因子, 原始需求结果)。

    ★ 必须把原始 dict 一起带出来：heat 要用 paid_n、money 要用 paid/price_p50。
      只返回因子会把这两个字段丢掉，而且丢得无声 —— 评分照样跑，证据却没了。
    """
    if _cd is None or os.environ.get("CLOUD_DATA", "1") == "0":
        return None
    try:
        days = int(os.environ.get("DEMAND_DAYS", "14"))
        d = _cd.demand_score(str(raw.get("title") or ""), days=days,
                             xianyu=raw.get("demand_xianyu"))
    except Exception:  # noqa: BLE001
        return None
    if not d.get("corpus_size"):
        return None
    top = "、".join(f"{e['term']}×{e['count']}" for e in d.get("evidences", [])[:3])
    if d["level"] == "none":
        note = "云端需求侧无信号(redian 池未命中特征词)"
    else:
        note = f"云端需求 {d['level']} 命中 {top}"
        if d.get("paid_n"):
            note += (f" / 闲鱼 {d['paid_n']} 条在卖, "
                     f"中位 ¥{float(d.get('price_p50') or 0):.2f}")
    return _factor("demand", d["score"], note), d


def _cloud_memory(raw: dict) -> dict | None:
    if _cd is None or os.environ.get("CLOUD_DATA", "1") == "0":
        return None
    try:
        sc, note, conf = _cd.memory_score(
            str(raw.get("title") or ""),
            [str(x) for x in (raw.get("my_pan_urls") or [])],
            str(raw.get("res_key") or ""))
    except Exception:  # noqa: BLE001
        return None
    if not conf:
        return None
    return _factor("memory", sc, f"云端记忆: {note}", conf)


def _cloud_heat(raw: dict, dem_raw: dict | None) -> tuple[dict, str] | None:
    """dem_raw 是 `_cloud_demand` 的原始结果（含 paid_n），不是 demand 因子。

    返回 `(heat 因子, 题材过气拦截原因)`；拦截原因为空串表示不该拦。

    ★ 优先按**题材**算（2026-11-24）：一个热点被 15 个号各用自己的盘链追发时，
      盘链层 authors=1、拥挤度惩罚失效。麦穗实测盘链层判"加速期"39.4 分，
      题材层 15 号/101 篇/加速比 0.59 判"衰退期"1.1 分。
      题材归不到或扩散没到多号规模时，退回盘链口径。
    ★ 过气必须回**硬拦截**而不是只降分：heat 权重只有 0.07，39.4→1.1 只降
      2.7 分，被 supply/bench 一顶照样 publish（实测麦穗仍 72.1 分放行）。
      安装版客户端本地没有 redian 库，题材拦截只能靠云端。
    """
    if _cd is None or os.environ.get("CLOUD_DATA", "1") == "0":
        return None
    key = str(raw.get("res_key") or "")
    title = str(raw.get("title") or "")
    if not key and not title:
        return None
    xy_on = raw.get("demand_xianyu")
    if xy_on is None:
        xy_on = os.environ.get("DEMAND_XIANYU", "1").lower() not in (
            "0", "false", "no")
    xianyu = int((dem_raw or {}).get("paid_n") or 0) if xy_on else 0
    # 需求源关闭时传 0.5 中性，避免把"没这个信号"当成"没人要"。
    neutral = None if xy_on else 0.5
    h = None
    try:
        h = (_cd.heat_topic(title, xianyu=xianyu, demand_n=neutral) if title
             else None)
        if not h or h.authors < _cd.TOPIC_FACTOR_MIN_AUTHORS:
            h = _cd.heat_measure(key, xianyu=xianyu, demand_n=neutral) if key else h
    except Exception:  # noqa: BLE001
        return None
    if not h:
        return None
    if not h.conf:
        return None
    over = ""
    if title:
        try:
            over = _cd.heat_topic_over(title, h)
        except Exception:  # noqa: BLE001 - 拦截判不出来不能拖垮打分
            over = ""
    return _factor("heat", h.score, h.note, h.conf), over


def _signal(raw: dict, key: str) -> dict | None:
    """客户端本地数据信号（demand/memory/heat）；云端无法重算，只能校验范围。"""
    sig = (raw.get("signals") or {}).get(key)
    if not isinstance(sig, dict):
        return None
    if key == "heat" and not sig.get("score"):
        return None
    return _factor(key, sig.get("score"), str(sig.get("note") or ""),
                   sig.get("conf", 1.0))


def factors_from_raw(raw: dict, policy_eval=None) -> tuple[list[dict], list[str]]:
    """从原始字段重算因子，返回 (factors, hard_blocks)。

    2.1.4 起优先用云端 redian/memory 快照计算 demand/memory/heat；快照不可用时
    才回退到客户端 `signals`，保证云端数据故障不会让整轮决策失败。
    """
    out: list[dict] = []
    cloud_dem = _cloud_demand(raw)
    dem_raw = cloud_dem[1] if cloud_dem else None
    dem = cloud_dem[0] if cloud_dem else (
        _signal(raw, "demand") or _factor("demand", 0, "无本地需求信号", 0))
    out.append(dem)

    out.append(supply(raw))
    out.append(bench(raw))
    # ★ money/heat 要的是**原始需求结果**（paid_n/price_p50），不是 demand 因子。
    #   传因子进去时这两个字段不存在，闲鱼付费证据会被静默丢掉。
    out.append(money(raw, dem_raw))
    out.append(fresh(raw))
    out.append(fit(raw))

    mem = _cloud_memory(raw) or _signal(raw, "memory")
    out.append(mem or _factor("memory", 50, "无本地记忆信号", 0))

    rk, hard = risk(raw, policy_eval)
    out.append(rk)

    # ★ 题材过气走**硬拦截**而不是只降 heat 分：heat 权重 0.07，1.1 分对
    #   72.1 的总分只影响 2.7 分，被 supply/bench 一顶照样过线（实测麦穗）。
    cloud_heat = _cloud_heat(raw, dem_raw)
    over = ""
    if cloud_heat:
        heat, over = cloud_heat
        out.append(heat)
    else:
        sig = _signal(raw, "heat")
        if sig:
            out.append(sig)
    if over and over not in hard:
        hard.append(over)
    return out, hard
