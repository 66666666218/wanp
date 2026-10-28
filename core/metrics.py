"""外部请求计量 —— 把"会不会吃掉额度"变成看得见的数字

这个项目对外只发四类请求, 全部在这里计数:

| key      | 目标                     | 什么时候发生          | 消耗什么额度 |
|----------|--------------------------|-----------------------|--------------|
| `fetch`  | mp.weixin.qq.com 文章页  | 洗稿前抓原文(有 7 天缓存) | 无。匿名 GET, 不是接口 |
| `image`  | 图片 CDN / 本地素材      | 投草稿前下载/上传图片 | 无(上传走 wx_api 计数) |
| `wx_api` | api.weixin.qq.com        | **只有投草稿时**      | 公众号接口配额 |
| `llm`    | api.deepseek.com         | 洗稿/定点修复         | 按 token 计费 |

★ 关键事实: **采集阶段一次都不碰 `api.weixin.qq.com`**, 也不碰微信读书。
  抓原文是普通网页请求, 和你在浏览器里打开那篇文章是同一种东西。

计数按天落盘(`data/metrics.json`), 只保留 14 天。测试用 `GZH_METRICS=0` 关闭。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

# 关掉计量(测试用): GZH_METRICS=0 —— 见 tests/conftest.py
_ENABLED = os.getenv("GZH_METRICS", "1") != "0"

ROOT = Path(__file__).resolve().parent.parent
_PATH = ROOT / "data" / "metrics.json"
_KEEP_DAYS = 14

# key → 展示名 + 一句说明(前端直接用, 避免两边各写一份文案)
KINDS: dict[str, dict[str, str]] = {
    "fetch": {"label": "抓公众号原文", "note": "匿名 GET 文章页, 走 7 天缓存; 不消耗任何账号额度"},
    "image": {"label": "图片下载", "note": "投草稿前把非微信 CDN 的图落地上传; 不占永久素材名额"},
    "wx_api": {"label": "公众号接口", "note": "仅投草稿时产生: token / uploadimg / add_material / draft.add"},
    "llm": {"label": "洗稿模型", "note": "DeepSeek, 按 token 计费, 与公众号额度无关"},
}

_lock = threading.Lock()
# {"days": {"2026-10-17": {"fetch": {"call":1,"cache":0,"fail":0}}}}
_data: dict | None = None
_mtime_ns: int = -1


def configure(path: str | Path | None = None, enabled: bool | None = None) -> None:
    """测试用: 改落盘路径 / 关掉计量。"""
    global _PATH, _ENABLED, _data, _mtime_ns
    if path is not None:
        _PATH = Path(path)
    if enabled is not None:
        _ENABLED = enabled
    _data = None
    _mtime_ns = -1


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _load() -> dict:
    """读计数文件。

    ★ 必须按 mtime 失效: 同一份数据会被多个进程写(Web 服务 / CLI / cron),
      进程内缓存不失效的话, 网页上看到的就是"这个进程自己发出过几次",
      而不是"今天一共发出过几次"。
    """
    global _data, _mtime_ns
    try:
        m = _PATH.stat().st_mtime_ns
    except OSError:
        _data, _mtime_ns = {"days": {}}, -1
        return _data
    if _data is not None and m == _mtime_ns:
        return _data
    try:
        d = json.loads(_PATH.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not isinstance(d.get("days"), dict):
            d = {"days": {}}
    except Exception:  # noqa: BLE001
        d = {"days": {}}
    _data, _mtime_ns = d, m
    return d


def _flush(d: dict) -> None:
    global _mtime_ns
    try:
        _PATH.parent.mkdir(parents=True, exist_ok=True)
        _PATH.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        _mtime_ns = _PATH.stat().st_mtime_ns
    except Exception:  # noqa: BLE001
        pass


def _trim(d: dict) -> None:
    days = d.get("days", {})
    if len(days) <= _KEEP_DAYS:
        return
    for k in sorted(days)[:-_KEEP_DAYS]:
        days.pop(k, None)


def _cell(d: dict, day: str, kind: str) -> dict:
    return d.setdefault("days", {}).setdefault(day, {}).setdefault(
        kind, {"call": 0, "cache": 0, "fail": 0})


def bump(kind: str, n: int = 1, ok: bool = True) -> None:
    """记一次真实发出的外部请求。"""
    if not _ENABLED or n <= 0:
        return
    with _lock:
        d = _load()
        c = _cell(d, _today(), kind)
        c["call"] = c.get("call", 0) + n
        if not ok:
            c["fail"] = c.get("fail", 0) + n
        _trim(d)
        _flush(d)


def hit(kind: str, n: int = 1) -> None:
    """记一次"本可以发但被本地缓存挡住"的请求 —— 这才是省钱的地方。"""
    if not _ENABLED or n <= 0:
        return
    with _lock:
        d = _load()
        c = _cell(d, _today(), kind)
        c["cache"] = c.get("cache", 0) + n
        _trim(d)
        _flush(d)


def snapshot(days: int = 7) -> dict:
    """今日明细 + 近 N 天总量, 供 /api/quota 与前端卡片使用。"""
    with _lock:
        d = _load()
        days_map = dict(d.get("days", {}))
    today = _today()
    cur = days_map.get(today, {})
    items = []
    for key, meta in KINDS.items():
        c = cur.get(key) or {}
        items.append({
            "key": key,
            "label": meta["label"],
            "note": meta["note"],
            "call": int(c.get("call", 0)),
            "cache": int(c.get("cache", 0)),
            "fail": int(c.get("fail", 0)),
        })
    history = []
    for day in sorted(days_map)[-max(days, 1):]:
        row = days_map[day] or {}
        history.append({
            "date": day,
            "call": sum(int((v or {}).get("call", 0)) for v in row.values()),
            "cache": sum(int((v or {}).get("cache", 0)) for v in row.values()),
        })
    return {
        "date": today,
        "items": items,
        "totals": {
            "call": sum(i["call"] for i in items),
            "cache": sum(i["cache"] for i in items),
            "fail": sum(i["fail"] for i in items),
        },
        "history": history,
    }


def reset() -> None:
    """清空(测试用)。"""
    global _data
    with _lock:
        _data = {"days": {}}
        _flush(_data)
