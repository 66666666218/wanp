"""多号防关联体检：找出"平台可能认为是同一个人"的账号组合。

只看账号自身持久化的身份维度，不联网：
- 登录指纹（微信下发的 fingerprint）
- UA、浏览器档案（屏幕/DPR/CPU/内存/Canvas/WebGL/Audio/地理）
- 代理出口 URL、代理体检得到的 exit IP
- 是否走本机 IP、是否缺指纹

输出每个号的风险分与两两冲突明细，供运营决定"刷新身份/换代理/分开设备"。
这是**运营建议**，不是平台判定；分数高只代表关联特征重合多。
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from publishers import mp_store
from publishers.mp_session import MPAccount

#: 维度权重：越难伪造/越直接的关联证据权重越高
WEIGHTS = {
    "fingerprint": 40,
    "proxy": 30,
    "exit_ip": 25,
    "profile": 20,
    "ua": 10,
    "geolocation": 10,
    "no_proxy": 10,
    "no_fingerprint": 8,
}

LABELS = {
    "fingerprint": "登录指纹相同",
    "proxy": "代理出口相同",
    "exit_ip": "出口 IP 相同",
    "profile": "浏览器指纹档案相同",
    "ua": "UA 相同",
    "geolocation": "地理坐标相同",
    "no_proxy": "使用本机 IP",
    "no_fingerprint": "无登录指纹",
}


@dataclass
class Pair:
    a_id: int
    b_id: int
    a_label: str
    b_label: str
    score: int
    level: str
    issues: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "a_id": self.a_id,
            "b_id": self.b_id,
            "a_label": self.a_label,
            "b_label": self.b_label,
            "score": self.score,
            "level": self.level,
            "issues": self.issues,
        }


def _profile(acct: MPAccount) -> dict:
    try:
        data = json.loads(acct.browser_profile or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _profile_key(prof: dict) -> str:
    keys = (
        "viewport", "device_scale_factor", "hardware_concurrency", "device_memory",
        "canvas_noise", "audio_noise", "font_noise", "speech_noise",
        "webgl_vendor", "webgl_renderer", "vendor", "languages", "battery_level",
    )
    return json.dumps({k: prof.get(k) for k in keys}, sort_keys=True,
                      ensure_ascii=False, default=str)


def _geo_key(prof: dict) -> str:
    geo = prof.get("geolocation") or {}
    if not isinstance(geo, dict):
        return ""
    lat, lon = geo.get("latitude"), geo.get("longitude")
    return f"{lat},{lon}" if lat is not None and lon is not None else ""


def _mask_proxy(url: str) -> str:
    """隔离评分只需要知道"是否同出口"，不要把代理密码带出 API。"""
    text = (url or "").strip()
    if not text:
        return ""
    try:
        u = urlparse(text)
        host = u.hostname or ""
        port = f":{u.port}" if u.port else ""
        if host:
            return f"{u.scheme}://***@{host}{port}" if u.username else f"{u.scheme}://{host}{port}"
    except ValueError:
        pass
    return "***"


def level_of(score: int) -> str:
    if score >= 60:
        return "high"
    if score >= 30:
        return "medium"
    if score > 0:
        return "low"
    return "clear"


def _row_field(row: Any, name: str) -> str:
    if row is None:
        return ""
    try:
        return str(row[name] or "")
    except (KeyError, TypeError, IndexError):
        return str(getattr(row, name, "") or "")


def _pair_issues(a: MPAccount, b: MPAccount,
                 pa: dict, pb: dict,
                 proxies: dict[str, Any]) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    if a.fingerprint and a.fingerprint == b.fingerprint:
        found.append(("fingerprint", WEIGHTS["fingerprint"]))
    if a.proxy and a.proxy == b.proxy:
        found.append(("proxy", WEIGHTS["proxy"]))
    elif a.proxy and b.proxy:
        ia = _row_field(proxies.get(a.proxy), "exit_ip")
        ib = _row_field(proxies.get(b.proxy), "exit_ip")
        if ia and ia == ib:
            found.append(("exit_ip", WEIGHTS["exit_ip"]))
    if pa and pb and _profile_key(pa) == _profile_key(pb):
        found.append(("profile", WEIGHTS["profile"]))
    if a.ua and a.ua == b.ua:
        found.append(("ua", WEIGHTS["ua"]))
    ga, gb = _geo_key(pa), _geo_key(pb)
    if ga and ga == gb:
        found.append(("geolocation", WEIGHTS["geolocation"]))
    return found


def audit(accounts: Iterable[MPAccount] | None = None,
          proxies: Iterable[Any] | None = None,
          include_disabled: bool = False) -> dict[str, Any]:
    accts = list(accounts if accounts is not None else mp_store.list_all())
    if not include_disabled:
        accts = [a for a in accts if a.enabled]
    proxy_rows = list(proxies if proxies is not None else _db_proxies())
    proxy_map: dict[str, Any] = {}
    for row in proxy_rows:
        try:
            proxy_map[str(row["url"])] = row
        except (KeyError, TypeError):
            continue

    profiles = {a.id: _profile(a) for a in accts}
    per_account: dict[int, dict[str, Any]] = {}
    for a in accts:
        prof = profiles[a.id]
        own: list[str] = []
        if not a.fingerprint:
            own.append("no_fingerprint")
        if not a.proxy:
            own.append("no_proxy")
        per_account[a.id] = {
            "id": a.id,
            "label": a.label,
            "enabled": a.enabled,
            "proxy": _mask_proxy(a.proxy),
            "proxy_group": a.proxy_group,
            "fingerprint": bool(a.fingerprint),
            "ua": a.ua,
            "profile": {
                "viewport": prof.get("viewport"),
                "device_scale_factor": prof.get("device_scale_factor"),
                "hardware_concurrency": prof.get("hardware_concurrency"),
                "device_memory": prof.get("device_memory"),
                "webgl_renderer": prof.get("webgl_renderer"),
                "geolocation": prof.get("geolocation"),
            },
            "own_issues": [LABELS[k] for k in own],
            "_dims": set(own),
            "issues": [LABELS[k] for k in own],
            "conflicts_with": [],
        }

    pairs: list[Pair] = []
    for i, a in enumerate(accts):
        for b in accts[i + 1:]:
            dims = _pair_issues(a, b, profiles[a.id], profiles[b.id], proxy_map)
            if not dims:
                continue
            score = min(100, sum(w for _, w in dims))
            pair = Pair(
                a_id=a.id, b_id=b.id, a_label=a.label, b_label=b.label,
                score=score, level=level_of(score),
                issues=[LABELS[k] for k, _ in dims],
            )
            pairs.append(pair)
            for key, _ in dims:
                for aid in (a.id, b.id):
                    per_account[aid]["_dims"].add(key)
                    if aid == a.id and b.id not in per_account[aid]["conflicts_with"]:
                        per_account[aid]["conflicts_with"].append(b.id)
                    if aid == b.id and a.id not in per_account[aid]["conflicts_with"]:
                        per_account[aid]["conflicts_with"].append(a.id)

    items: list[dict[str, Any]] = []
    for a in accts:
        row = per_account[a.id]
        dims = row.pop("_dims")
        row["score"] = min(100, sum(WEIGHTS[k] for k in dims))
        row["level"] = level_of(row["score"])
        row["issues"] = [LABELS[k] for k in WEIGHTS if k in dims]
        items.append(row)

    items.sort(key=lambda x: (-x["score"], x["id"]))
    pairs.sort(key=lambda p: -p.score)
    summary = {"high": 0, "medium": 0, "low": 0, "clear": 0}
    for row in items:
        summary[row["level"]] += 1
    return {
        "items": items,
        "pairs": [p.as_dict() for p in pairs],
        "summary": {**summary, "accounts": len(items), "pairs": len(pairs)},
        "weights": WEIGHTS,
        "note": "分数是关联特征重合度，不是平台判定；≥60 建议换代理/刷新身份/分设备。",
    }


def _db_proxies() -> list[Any]:
    from core import db

    return db.list_proxies()
