"""抓取结果本地缓存

为什么需要: 同一篇文章在调参重跑、多版本迭代、批量补跑时会被反复抓取。
每次抓取都是一次风控暴露, 也没必要。缓存 7 天(正文和图片链接基本不变)。

存 data/fetch_cache/<url_md5>.json
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_CACHE = _ROOT / "data" / "fetch_cache"
TTL = 7 * 24 * 3600


def _key(url: str) -> Path:
    return _CACHE / f"{hashlib.md5(url.encode('utf-8')).hexdigest()}.json"


def get(url: str) -> dict | None:
    p = _key(url)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if time.time() - d.get("_ts", 0) > TTL:
        return None
    return d


def put(url: str, data: dict) -> None:
    _CACHE.mkdir(parents=True, exist_ok=True)
    payload = dict(data)
    payload["_ts"] = time.time()
    payload["_url"] = url
    try:
        _key(url).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def clear() -> int:
    if not _CACHE.exists():
        return 0
    n = 0
    for f in _CACHE.glob("*.json"):
        f.unlink(missing_ok=True)
        n += 1
    return n


def size() -> int:
    return len(list(_CACHE.glob("*.json"))) if _CACHE.exists() else 0
