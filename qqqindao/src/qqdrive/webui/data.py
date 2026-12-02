"""看板数据聚合 —— 把散在库 / 日志 / 配置文件里的东西拼成前端要的形状。

设计纪律：
  · **只读**。除了 `set_source` / `unblock` 两个显式动作，本模块不写业务库。
  · **永远返回结构完整的 JSON**。库不存在、日志为空、服务没起 —— 都返回
    零值而不是抛异常：看板打不开比数字不好看严重得多。
  · **绝不外泄 token**。账号只给 `sha8` 指纹（前 8 位），够人对齐、
    不够拿去用。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from qqdrive.core.config import load_config
from qqdrive.store.repository import (
    JOIN_SOURCE_SELF, JOIN_SOURCE_SYNC, Store, midnight,
)

#: 轮次标题行：`===== run at 2026-10-17 12:00:06 =====`
_ROUND_RE = re.compile(r"^=====\s*run at\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*=====")
#: 阶段标题行：`=== [投放] ===`
_STAGE_RE = re.compile(r"^===\s*\[([^\]]+)\]\s*===$")
_ACCOUNT_OK_RE = re.compile(r"✅\s*\[([^\]]+)\]")     # ✅ [二号] 资源名 → feed_id

#: 读日志时最多回看的字节数（run.log 会长到几 MB，全读会卡）
_LOG_TAIL_BYTES = 4 * 1024 * 1024


# ---------- 路径 ----------

def app_root() -> Path:
    """数据根目录 = 程序所在目录（绿色版口径）。

    PyInstaller onefile 跑起来时 `__file__` 在临时解包目录，
    所以必须用 `sys.executable` 的目录，否则数据会写进 `%TEMP%` 里，
    关掉程序就没了 —— 那是这类打包最常见的翻车点。
    """
    import sys

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    # 源码运行：src/qqdrive/webui/data.py → 往上三层是项目根
    return Path(__file__).resolve().parents[3]


def static_dir() -> Path:
    """打包后静态资源在 `sys._MEIPASS` 里，源码运行时在同级 `static/`。"""
    import sys

    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "qqdrive" / "webui" / "static"
    return Path(__file__).resolve().parent / "static"


def _db_path() -> str:
    return load_config().store.db_path


def _open_store() -> Store:
    return Store(_db_path())


# ---------- 小工具 ----------

def _ts(v: Any) -> str:
    """unix 秒 → 本地时间字符串（拿不到就给空串，绝不让页面出现 null）。"""
    try:
        n = int(v or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    return datetime.fromtimestamp(n).strftime("%Y-%m-%d %H:%M:%S")


def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 文件不在/坏了都当空
        return {}


def log_path() -> Path:
    """每日轮次日志 `data/daily/run.log`。

    ⚠️ **写端和读端必须是同一个文件**（2026-10-17）：`--daily` 由 exe 自己往
    这里写（不再经 `daily.bat` 的 `>>` 重定向），而界面的轮次表从这里读。
    两处各写一遍路径，改了一处就会"跑了但面板不显示"，所以只留这一个出口。
    """
    return Path(load_config().daily.report_dir) / "run.log"


#: 首次运行要铺出去的配置模板。
#:
#: ⚠️ **只铺 `accounts.json`（网盘凭据）**：没有它网盘层一个凭据都没有，
#: 而用户不知道字段叫什么、cookie 从哪抄 —— 属于"必填但无从下手"。
#: `qq_accounts.json`（发帖号池）**故意不铺**：铺了会出现几个 token 文件
#: 不存在的"幽灵号"（界面上一排红的），而加号已经有「扫码登录」自动登记，
#: 手填那份文件是没人需要的路。
_BOOTSTRAP_TEMPLATES = ("accounts.example.json",)


def _config_templates() -> Path | None:
    """`config/*.example.json` 所在目录（打包后在 `_MEIPASS/config-tpl`）。

    只带 **example**，绝不带真配置 —— 真配置里有 cookie / token 路径。
    """
    import sys

    base = getattr(sys, "_MEIPASS", None)
    if base:
        p = Path(base) / "config-tpl"
    else:
        p = app_root() / "config"
    return p if p.is_dir() else None


def bootstrap() -> list[str]:
    """首次运行自举：把随包带的模板放到 exe 同级目录，返回提示语。

    为什么需要：绿色版 exe 丢在一个空文件夹里双击时，没有 `.env` 就没有
    数据库路径和发帖配置，界面上会一片零 —— 那不是"没数据"，是"没配置"，
    必须说清楚，否则用户只会觉得软件坏了。

    `config/*.example.json` 同样要铺出去：**没有 `accounts.json` 时网盘层根本
    没凭据可用**，而用户不知道字段叫什么、cookie 从哪儿抄 —— 那是最费口舌的
    一类"报错"（其实不是报错）。
    """
    notes: list[str] = []
    root = app_root()

    env = root / ".env"
    if not env.exists():
        tpl = root / ".env.example"
        if not tpl.exists():
            tpl = static_dir().parent.parent.parent / ".env.example"
        try:
            if tpl.exists():
                env.write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
                notes.append(f"已从模板生成 {env.name} —— 填好里面的网盘/发帖配置再跑")
            else:
                notes.append("没有找到 .env 也没有模板 —— 只能用默认值运行")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"生成 .env 失败：{exc}")

    for d in ("data", "data/daily", "config"):
        try:
            (root / d).mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass

    src = _config_templates()
    if src is not None:
        for name in _BOOTSTRAP_TEMPLATES:
            tpl = src / name
            target = root / "config" / name.replace(".example.json", ".json")
            if not tpl.is_file() or target.exists():
                continue
            try:
                target.write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
                notes.append(f"已生成配置模板 {target.name}（字段说明就在里面）")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"生成 {target.name} 失败：{exc}")
    return notes


# ---------- 概览 ----------

def overview() -> dict[str, Any]:
    """首屏那几个大数字。"""
    today0 = midnight()
    cfg = load_config()
    s = _open_store()
    try:
        joined = s.joined_guild_ids()
        pool = s.pool_channel_ids()
        allowed = set(cfg.publish.allowed_set) | s.allowed_guild_ids() | pool

        # 今日发帖（publish_record 用的是 unix 秒）
        today_rows = s._conn.execute(  # noqa: SLF001 —— 只读统计
            "SELECT COUNT(*) FROM publish_record WHERE published_at>=?",
            (today0,)).fetchone()
        today_ok = int(today_rows[0] or 0)

        # 存活率（全量 + 今日）
        sur = s._conn.execute(  # noqa: SLF001
            """SELECT SUM(CASE WHEN s.alive=1 THEN 1 ELSE 0 END), COUNT(*)
                 FROM publish_record p
                 LEFT JOIN publish_survival s ON s.feed_id=p.feed_id""").fetchone()
        alive_all, total_all = int(sur[0] or 0), int(sur[1] or 0)

        sur_today = s._conn.execute(  # noqa: SLF001
            """SELECT SUM(CASE WHEN s.alive=1 THEN 1 ELSE 0 END), COUNT(*)
                 FROM publish_record p
                 LEFT JOIN publish_survival s ON s.feed_id=p.feed_id
                WHERE p.published_at>=?""", (today0,)).fetchone()
        alive_today, total_today = int(sur_today[0] or 0), int(sur_today[1] or 0)

        blocked = len(s.list_blocked())
        blocked_today = len(s._conn.execute(  # noqa: SLF001
            "SELECT 1 FROM publish_blocklist WHERE blocked_at>=?", (today0,)
        ).fetchall())

        ok_targets = s._conn.execute(  # noqa: SLF001
            "SELECT COUNT(DISTINCT guild_id) FROM publish_target WHERE state='ok'"
        ).fetchone()[0]
        retired = s._conn.execute(  # noqa: SLF001
            "SELECT COUNT(*) FROM publish_target WHERE state='retired'"
        ).fetchone()[0]

        pool_rows = s._conn.execute(  # noqa: SLF001
            "SELECT join_source, COUNT(*) FROM channel WHERE joined=1 GROUP BY join_source"
        ).fetchall()
        by_source = {str(r[0] or ""): int(r[1]) for r in pool_rows}

        feeds = s._conn.execute("SELECT COUNT(*) FROM feed").fetchone()[0]
        links = s._conn.execute("SELECT COUNT(*) FROM resource_link").fetchone()[0]

        return {
            "today": {
                "ok": today_ok,
                "alive": alive_today,
                "total": total_today,
                "rate": round(alive_today / total_today * 100, 1) if total_today else 0.0,
            },
            "all": {
                "alive": alive_all,
                "total": total_all,
                "rate": round(alive_all / total_all * 100, 1) if total_all else 0.0,
            },
            "pool": {
                "joined": len(joined),
                "publishable": len(pool),
                "sync_excluded": len(joined) - len(pool),
                "allowed": len(allowed),
                "walled": len(cfg.publish.allowed_set),
                "by_source": by_source,
            },
            "blocklist": {"total": blocked, "today": blocked_today},
            "targets": {"ok": int(ok_targets or 0), "retired": int(retired or 0)},
            "corpus": {"feeds": int(feeds or 0), "links": int(links or 0)},
            "rounds_today": len([r for r in rounds(200) if r["date"] == _today_str()]),
            "generated_at": _ts(time.time()),
        }
    finally:
        s.close()


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# ---------- 轮次 ----------

def rounds(limit: int = 12) -> list[dict[str, Any]]:
    """从 `run.log` 切出最近 N 轮，逐轮统计。

    ⚠️ **必须按阶段切分**，不能光看 "✅"（2026-10-17 踩）：
    采集阶段每个频道都会打一行 `   ✅ 古诗词交流: 新帖 40`，
    按"含 ✅ 就算发帖"统计会把每轮的采集数当成发帖数（实测 9 → 18）。

    统计口径直接对应运维要看的四件事：
      ok / 限流 / 拉黑 / 没入群 —— 前两个是"平台状态"，
      后两个是"我方配置"，日志里一眼分得开。
    """
    p = log_path()
    try:
        raw = p.read_bytes()[-_LOG_TAIL_BYTES:]
    except Exception:  # noqa: BLE001
        return []
    text = raw.decode("utf-8", errors="replace")

    out: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    stage = ""
    for line in text.splitlines():
        s = line.strip()
        m = _ROUND_RE.match(s)
        if m:
            cur = {"started_at": m.group(1), "date": m.group(1)[:10],
                   "ok": 0, "rate_limited": 0, "blocked": 0, "not_joined": 0,
                   "retired": 0, "join_failed": 0, "by_account": {},
                   "stages_seen": []}
            out.append(cur)
            stage = ""
            continue
        if cur is None:
            continue
        sm = _STAGE_RE.match(s)
        if sm:
            stage = sm.group(1)
            cur["stages_seen"].append(stage)
            continue

        if stage == "退役" and s.startswith("[退役]"):
            cur["retired"] += 1
        elif stage == "入群" and "加入失败" in line:
            cur["join_failed"] += 1
        elif stage == "投放":
            if "✅" in line:
                cur["ok"] += 1
                for who in _ACCOUNT_OK_RE.findall(line):
                    cur["by_account"][who] = cur["by_account"].get(who, 0) + 1
            elif s.startswith("⛔"):
                cur["blocked"] += 1
            elif s.startswith("🔑"):
                cur["not_joined"] += 1
            elif "撞限流" in line:
                cur["rate_limited"] += 1

    out.reverse()
    return out[:limit]


# ---------- 账号 ----------

def accounts() -> dict[str, Any]:
    """三个号的状态。**只给指纹，不给 token。**"""
    from qqdrive.channels.qq_accounts import _read_token_file  # noqa: PLC2701

    cfg = load_config()
    raw = _read_json(Path(cfg.channel.qq_accounts_file))
    state = _read_json(Path(cfg.channel.qq_accounts_state))
    cool = state.get("cooldown") or {}
    cursor = int(state.get("cursor", 0) or 0)

    items: list[dict[str, Any]] = []
    for acc in (raw.get("accounts") or []):
        label = str(acc.get("label") or "")
        tf = str(acc.get("token_file") or "")
        token = ""
        if tf:
            try:
                token = _read_token_file(tf) or ""
            except Exception:  # noqa: BLE001
                token = ""
        left = 0
        cd = cool.get(label) or {}
        try:
            left = max(int(float(cd.get("until") or 0) - time.time()), 0)
        except (TypeError, ValueError):
            left = 0
        items.append({
            "label": label,
            "enabled": bool(acc.get("enabled", True)),
            "token_file": tf,
            "token_ok": bool(token),
            "fingerprint": _sha8(token) if token else "",
            "cooling": left > 0,
            "cooldown_left": left,
            "why": str(cd.get("why") or ""),
            "fails": int(cd.get("fails") or 0),
        })
    usable = [a for a in items if a["enabled"] and a["token_ok"]]
    return {
        "accounts": items,
        "total": len(items),
        "usable": len(usable),
        "phantom": [a["label"] for a in items if a["enabled"] and not a["token_ok"]],
        "cursor": cursor,
        "current": (items[cursor % len(usable)]["label"] if usable else ""),
    }


# ---------- 投放池 ----------

def pool() -> dict[str, Any]:
    """投放池明细（含存活率与来源）。前端自己排序/过滤。"""
    s = _open_store()
    try:
        cfg = load_config()
        walled = set(cfg.publish.allowed_set)
        publishable = s.pool_channel_ids()
        surv: dict[str, tuple[int, int]] = {}
        for gid, alive, total in s._conn.execute(  # noqa: SLF001
            """SELECT p.guild_id,
                      SUM(CASE WHEN s.alive=1 THEN 1 ELSE 0 END),
                      COUNT(*)
                 FROM publish_record p
                 LEFT JOIN publish_survival s ON s.feed_id=p.feed_id
                GROUP BY p.guild_id"""):
            surv[str(gid)] = (int(alive or 0), int(total or 0))

        rows = []
        for r in s._conn.execute(  # noqa: SLF001
            "SELECT guild_id,name,joined,join_source,member_count,joined_at,join_error "
            "FROM channel WHERE joined=1 ORDER BY member_count DESC"):
            gid = str(r[0])
            a, t = surv.get(gid, (0, 0))
            rows.append({
                "guild_id": gid,
                "name": str(r[1] or ""),
                "join_source": str(r[3] or ""),
                "member_count": int(r[4] or 0),
                "joined_at": _ts(r[5]),
                "join_error": str(r[6] or ""),
                "in_pool": gid in publishable,
                "walled": gid in walled,
                "alive": a,
                "total": t,
                "rate": round(a / t * 100, 1) if t else None,
            })
        return {"rows": rows, "total": len(rows),
                "publishable": sum(1 for x in rows if x["in_pool"]),
                "excluded": sum(1 for x in rows if not x["in_pool"])}
    finally:
        s.close()


def set_source(guild_id: str, source: str) -> bool:
    """改判来源（`sync` = 移出投放池；`self` = 放回来）。"""
    if source not in (JOIN_SOURCE_SELF, JOIN_SOURCE_SYNC):
        raise ValueError("source 只能是 self / sync")
    s = _open_store()
    try:
        return s.set_join_source(guild_id, source)
    finally:
        s.close()


# ---------- 黑名单 ----------

def blocklist() -> list[dict[str, Any]]:
    s = _open_store()
    try:
        out = []
        for r in s.list_blocked():
            out.append({
                "guild_id": str(r.get("guild_id") or ""),
                "channel_id": str(r.get("channel_id") or ""),
                "reason": str(r.get("reason") or ""),
                "blocked_at": _ts(r.get("blocked_at")),
                "ts": int(r.get("blocked_at") or 0),
            })
        out.sort(key=lambda x: x["ts"], reverse=True)
        return out
    finally:
        s.close()


def unblock(guild_id: str, channel_id: str) -> bool:
    s = _open_store()
    try:
        return s.unblock_target(guild_id, channel_id)
    finally:
        s.close()


# ---------- 台账 ----------

def targets() -> list[dict[str, Any]]:
    s = _open_store()
    try:
        out = []
        for t in s.list_targets():
            out.append({
                "guild_id": t["guild_id"],
                "channel_id": t["channel_id"],
                "name": t["name"],
                "state": t["state"],
                "ok_count": t["ok_count"],
                "fail_count": t["fail_count"],
                "note": t["note"],
                "last_ok_at": _ts(t["last_ok_at"]),
            })
        return out
    finally:
        s.close()


# ---------- 日志 / 日报 ----------

def tail_log(offset: int = -1) -> dict[str, Any]:
    """增量读 `run.log`。

    Args:
        offset: 上次读到的**字节位置**；-1 = 只看最后 64KB。

    前端按返回的 `next` 续读 —— 这样日志再长也不会每次全量传输。
    """
    p = log_path()
    if not p.exists():
        return {"text": "", "next": 0, "size": 0, "path": str(p)}
    size = p.stat().st_size
    if offset < 0 or offset > size:
        offset = max(size - 64 * 1024, 0)
    with p.open("rb") as f:
        f.seek(offset)
        chunk = f.read(256 * 1024)

    # ⚠️ 必须在**字节**层面切整行：先 decode 再按字符算长度，
    #    Windows 的 CRLF 会多出 \r，非 ASCII 又不等于字节数 —— 两种都会让
    #    `next` 偏移错位，表现是"日志隔几行掉一句"。
    cut = chunk.rfind(b"\n")
    used = chunk[:cut + 1] if cut >= 0 else b""
    text = used.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return {"text": text, "next": offset + len(used), "size": size, "path": str(p)}


def latest_report(name: str = "") -> dict[str, Any]:
    """日报。`name` 形如 `auto:2026-10-17` / `manual:2026-10-17_123000`。

    ⚠️ 自动轮与手动补跑分开放：
    `write_report()` 是**按天单文件**（`data/daily/YYYY-MM-DD.md`），
    手动跑要是也写那儿，就会把计划任务那一轮的日报覆盖掉 ——
    所以 `webui.runner` 把手动的写进 `manual/` 子目录。
    """
    base = Path(load_config().daily.report_dir)
    items: list[tuple[str, str, Path]] = []          # (kind, name, path)
    try:
        for f in base.glob("20*.md"):
            items.append(("auto", f.stem, f))
    except Exception:  # noqa: BLE001
        pass
    try:
        for f in (base / "manual").glob("*.md"):
            items.append(("manual", f.stem, f))
    except Exception:  # noqa: BLE001
        pass

    if not items:
        return {"name": "", "kind": "", "markdown": "", "files": []}

    items.sort(key=lambda x: (x[0] == "auto", x[1]), reverse=True)
    pick = None
    if name and ":" in name:
        k, n = name.split(":", 1)
        pick = next((x for x in items if x[0] == k and x[1] == n), None)
    if pick is None:
        pick = items[0]
    try:
        md = pick[2].read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        md = ""
    return {
        "name": f"{pick[0]}:{pick[1]}",
        "kind": pick[0],
        "markdown": md[:40000],
        "files": [{"name": f"{k}:{n}", "kind": k, "label": n} for k, n, _ in items[:30]],
    }
