"""服务端选题打分（权重与阈值是权威配置）。

客户端只上传候选的**因子分数**（demand/supply/bench/money/fresh/fit/memory/risk/heat）
与本地硬拦截；服务端用自己的权重、公式、过线阈值计算分数并给 action。
这样权重/阈值不再由客户端决定。

注意：特征提取（需求/供给/对标/记忆等）仍在客户端，这是分阶段上云的第一步；
后续可再把特征计算搬到服务端。
"""
from __future__ import annotations

import os

try:  # 仓库内
    from server import factor_rules as _fr
except ImportError:  # 部署到 license_server 时的扁平文件名
    import gzh_factors as _fr

# 与 pipeline/decider.py 的 W_* 一致；服务端是权威，改这里才生效
WEIGHTS: dict[str, float] = {
    "demand": 0.26,
    "supply": 0.14,
    "bench": 0.14,
    "money": 0.14,
    "fresh": 0.09,
    "fit": 0.04,
    "memory": 0.08,
    "risk": 0.04,
    "heat": 0.07,
}


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


PASS_LINE = _num("DECIDE_PASS", 62.0)
HOLD_LINE = _num("DECIDE_HOLD", 50.0)


def combined_score(factors: list[dict]) -> float:
    """Σ(score×weight×conf) / Σ(weight×conf)，未知因子忽略。"""
    num = 0.0
    den = 0.0
    for f in factors or []:
        key = str(f.get("key") or "")
        w = WEIGHTS.get(key)
        if not w:
            continue
        try:
            score = max(0.0, min(100.0, float(f.get("score") or 0)))
            conf = max(0.0, min(1.0, float(f.get("conf", 1.0))))
        except (TypeError, ValueError):
            continue
        num += score * w * conf
        den += w * conf
    return round(num / den, 1) if den else 0.0


def evaluate_candidate(cand: dict, policy_block=None, policy_eval=None) -> dict:
    """返回 {article_id, score, action, blocks, notes, factors}。

    2.1.3：候选带 `raw` 原始字段时，服务端重算 supply/bench/money/fresh/fit/risk，
    不再使用客户端上传的同名因子分数；demand/memory/heat 依赖本地数据，只能
    接收客户端信号（会在 note 里标注）。老客户端没有 raw 时回退旧行为。
    """
    blocks = [str(x) for x in (cand.get("blocks") or []) if str(x).strip()]
    title = str(cand.get("title") or "")
    if policy_block:
        reason = policy_block(title)
        if reason:
            blocks.append(reason)
    raw = cand.get("raw")
    factors = cand.get("factors") or []
    if isinstance(raw, dict) and str(raw.get("title") or title).strip():
        factors, hard = _fr.factors_from_raw(raw, policy_eval)
        for b in hard:
            if b not in blocks:
                blocks.append(b)
    out_factors = []
    for f in factors:
        key = str(f.get("key") or "")
        w = WEIGHTS.get(key)
        if not w:
            continue
        out_factors.append({**f, "key": key, "weight": w})
    score = combined_score(out_factors)
    if blocks:
        action = "skip"
    elif score >= PASS_LINE:
        action = "publish"
    elif score >= HOLD_LINE:
        action = "hold"
    else:
        action = "skip"
    return {
        "article_id": int(cand.get("article_id") or 0),
        "score": score,
        "action": action,
        "blocks": blocks,
        "notes": [f"服务端打分 {score:.1f}（过线 {PASS_LINE:g} / 存着 {HOLD_LINE:g}）"],
        "factors": out_factors,
    }
