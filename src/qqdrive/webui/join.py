"""运营台的「补入频道」：按投放池把某个发帖号补齐。

为什么需要（2026-10-16 实测）：**token 有效 ≠ 能发帖**。系统只验证了
「这个号拿不拿得到 token」，而「它在不在目标频道里」是 QQ 那边的另一回事 ——
没入群的话，轮换到它时整轮都是 `ChannelError: 当前暂无权限`（那天 21:00 轮
`ok=0` 就是这么来的，还顺带把 10 个好版块错记成了黑名单）。

与 `tools/join_pool.py` **同一套口径**，只是把进度/日志/停止搬到了页面上：

  · 补的是**投放池**，不是 config 那 30 个白名单：allowed = 白名单 ∪ 台账
    `state=ok` ∪ `pool_channel_ids()`（三源并集）。投放目标是全池，
    只补白名单等于剩下几十个频道照样发不出去。
  · 25 秒一个、逐个来。满员频道（`is_permanent_join_error`）跳过继续；
    其它原因**立刻停** —— 不做"重试到成功为止"，那正是把风控撞出来的方式。
  · 每次启动都重新问一遍"该号现在在哪些频道里"，所以天然幂等：
    中途停掉、第二天再点，都是从当前真实缺口接着补（不用存断点文件）。

安全边界：页面只看到别名和 sha8 指纹，token 始终留在服务端。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import traceback
from pathlib import Path
from typing import Any

#: 默认间隔（秒）。与 `tools/join_pool.py` 一致 —— 这个值是被风控教出来的。
GAP_DEFAULT = 25.0
#: 间隔的上下界：5s 以下太急，120s 以上一轮永远跑不完
GAP_MIN, GAP_MAX = 5.0, 120.0
#: 单次上限（页面传 0 = 全部缺口）。给个天花板，免得手滑填 99999。
MAX_PER_RUN = 300
#: 内存里留多少行日志
_MAX_LINES = 800

LIST_ACTION = "get-my-join-guild-info"
JOIN_ACTION = "join-guild"


class JoinError(RuntimeError):
    """能直接展示给用户的原因（号池/网络/权限），不是服务端 bug。"""


# ---------- 口径 ----------

def pool_of(cfg: Any) -> set[str]:
    """护栏真正放行的频道并集 —— 必须与 `app.build_app()` 逐字一致。

    ⚠️ 三处都要算上，少一处就会漏频道：白名单（`.env` 那 30 个）、
    台账里还有可发版块的（`state='ok'`）、以及已加入且来源不是 `sync` 的。
    最后那处必须用 `pool_channel_ids()` 而不是 `joined_guild_ids()`，
    否则会去补一批护栏根本不放行的频道（各账号的个人订阅）。
    """
    from qqdrive.store.repository import Store

    store = Store(cfg.store.db_path)
    try:
        pool = set(cfg.publish.allowed_set) | set(store.allowed_guild_ids())
        if cfg.publish.trust_joined:
            pool |= set(store.pool_channel_ids())
        return pool
    finally:
        store.close()


def account_token(label: str) -> str:
    """按别名从号池取 token。取不到抛 `JoinError`（带能看懂的原因）。"""
    from qqdrive.channels.qq_accounts import _read_token_file  # noqa: PLC2701
    from qqdrive.core.config import load_config

    cfg = load_config()
    p = Path(cfg.channel.qq_accounts_file)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise JoinError(f"找不到号池文件 {p.name} —— 先用「+ 扫码登录新号」加一个号") from exc
    except Exception as exc:  # noqa: BLE001
        raise JoinError(f"号池文件读不出来（{type(exc).__name__}: {exc}）") from exc

    items = [it for it in (raw.get("accounts") or []) if isinstance(it, dict)]
    hit = next((it for it in items if str(it.get("label") or "") == label), None)
    if hit is None:
        raise JoinError(f"号池里没有「{label}」这个号")
    if not bool(hit.get("enabled", True)):
        raise JoinError(f"「{label}」已停用，先启用它")
    tf = str(hit.get("token_file") or "")
    if not tf:
        raise JoinError(f"「{label}」在号池里没配 token_file")
    token = ""
    try:
        token = _read_token_file(tf) or ""
    except Exception:  # noqa: BLE001
        token = ""
    if not token:
        raise JoinError(
            f"「{label}」的 token 取不到（{tf}）—— 大概率是文件不在了，重新扫码登录一次")
    return token


async def _joined_of(client: Any, token: str) -> set[str]:
    """问这个号「你加入了哪些频道」。

    ⚠️ `msgRspSortGuilds: []` 是**可信答案**（这号一个频道都没加），
    只有**缺键**或抛异常才算"查不出来"。
    把"查不出来"当成"一个都没加"，会把整个池子当缺口重加一遍 ——
    那是比少加几个严重得多的事故。
    """
    d = await client.call_as(token, LIST_ACTION, {})
    rows = d.get("msgRspSortGuilds") if isinstance(d, dict) else None
    if rows is None:
        raise RuntimeError("返回里没有 msgRspSortGuilds，无法确认该号的频道列表")
    out: set[str] = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        gid = r.get("uint64GuildId")
        if gid:
            out.add(str(gid))
    return out


def _names_of(store: Any) -> dict[str, str]:
    """guild_id → 频道名（只为了日志好读，查不到就退回 id）。"""
    try:
        return {c.guild_id: c.name for c in store.list_channels() if c.name}
    except Exception:  # noqa: BLE001
        return {}


# ---------- 只查不动：缺口预览 ----------

async def _plan_async(cfg: Any, token: str) -> dict[str, Any]:
    from qqdrive.channels.mcp_client import MCPClient
    from qqdrive.channels.token import FileTokenProvider

    client = MCPClient(cfg.channel, FileTokenProvider(token))
    try:
        joined = await _joined_of(client, token)
    finally:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass

    from qqdrive.store.repository import Store

    store = Store(cfg.store.db_path)
    try:
        names = _names_of(store)
    finally:
        store.close()

    pool = pool_of(cfg)
    todo = sorted(pool - joined)
    return {
        "pool": len(pool),
        "joined": len(pool & joined),
        "todo": len(todo),
        "extra": len(joined - pool),      # 在里面但不在池里（sync 档 / 个人订阅）
        "sample": [names.get(g) or g for g in todo[:8]],
    }


def plan(label: str) -> dict[str, Any]:
    """只查不写：这个号在投放池里覆盖多少、还差多少。"""
    from qqdrive.core.config import load_config

    label = (label or "").strip()
    if not label:
        raise JoinError("先选一个发帖号")
    token = account_token(label)
    cfg = load_config()
    try:
        out = asyncio.run(_plan_async(cfg, token))
    except JoinError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise JoinError(f"查不到该号的频道列表：{type(exc).__name__}: {exc}") from exc
    out["label"] = label
    return out


# ---------- 跑起来 ----------

class JoinRunner:
    """同一时刻只允许补一个号（页面那边也是单选）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._cancel = threading.Event()
        self._lines: list[str] = []
        self._label = ""
        self._seq = 0
        self._started_at = 0.0
        self._finished_at = 0.0
        self._error = ""
        self._stopping = False
        self._counters: dict[str, int] = {"ok": 0, "skipped": 0, "failed": 0,
                                          "done": 0, "total": 0}
        self._plan: dict[str, int] = {"pool": 0, "joined": 0, "todo": 0}
        self._opts: dict[str, float] = {"gap": GAP_DEFAULT, "limit": 0}

    # ---------- 状态 ----------

    def status(self, since: int = 0) -> dict[str, Any]:
        """`since` = 上次读到的行号；-1 = 要全量。

        ⚠️ `next` 是**行数**而不是字节偏移：这里的日志在内存里、只增不改，
        不像 `run.log` 那样会被别的进程追加，所以按行续读就够了。
        """
        with self._lock:
            lines = self._lines[since:] if since >= 0 else list(self._lines)
            return {
                "running": self._running,
                "seq": self._seq,
                "label": self._label,
                "lines": lines,
                "next": len(self._lines),
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "elapsed": (int((self._finished_at or time.time()) - self._started_at)
                            if self._started_at else 0),
                "counters": dict(self._counters),
                "plan": dict(self._plan),
                "opts": dict(self._opts),
                "stopping": self._stopping,
                "error": self._error,
                "gap_default": GAP_DEFAULT,
            }

    def running(self) -> bool:
        with self._lock:
            return self._running

    # ---------- 内部 ----------

    def _emit(self, line: str) -> None:
        with self._lock:
            self._lines.append(str(line))
            if len(self._lines) > _MAX_LINES:
                del self._lines[:len(self._lines) - _MAX_LINES]
        # 顺手打到控制台；打包后 GBK 控制台会拒 emoji —— 绝不能让它把线程带走
        try:
            print(line, flush=True)
        except Exception:  # noqa: BLE001
            try:
                print(str(line).encode("ascii", "replace").decode("ascii"), flush=True)
            except Exception:  # noqa: BLE001
                pass

    def _update(self, **kw: Any) -> None:
        with self._lock:
            for k, v in kw.items():
                if k in ("ok", "skipped", "failed", "done", "total"):
                    self._counters[k] = int(v)
                elif k in ("pool", "joined", "todo"):
                    self._plan[k] = int(v)
                else:
                    setattr(self, f"_{k}", v)

    # ---------- 启动 / 停止 ----------

    def start(self, label: str, *, gap: float = GAP_DEFAULT,
              limit: int = 0) -> tuple[bool, str]:
        """返回 `(是否启动, 提示)`。已经在跑时**拒绝**而不是排队。"""
        label = (label or "").strip()
        if not label:
            return False, "先选一个发帖号"
        try:
            gap = float(gap or GAP_DEFAULT)
        except (TypeError, ValueError):
            gap = GAP_DEFAULT
        gap = min(max(gap, GAP_MIN), GAP_MAX)
        try:
            limit = max(0, min(int(limit or 0), MAX_PER_RUN))
        except (TypeError, ValueError):
            limit = 0

        # 先取 token（要读盘），再进锁判占用 —— 免得"取 token 的这几毫秒"
        # 让两个请求同时通过 `if self._running` 的检查。
        try:
            token = account_token(label)
        except JoinError as exc:
            return False, str(exc)

        with self._lock:
            if self._running:
                return False, f"正在给「{self._label}」补，等它结束（或点停止）"
            self._running = True
            self._stopping = False
            self._cancel.clear()
            self._lines = []
            self._error = ""
            self._label = label
            self._seq += 1
            self._started_at = time.time()
            self._finished_at = 0.0
            self._counters = {"ok": 0, "skipped": 0, "failed": 0, "done": 0, "total": 0}
            self._plan = {"pool": 0, "joined": 0, "todo": 0}
            self._opts = {"gap": gap, "limit": float(limit)}

        threading.Thread(target=self._thread, args=(label, token, gap, limit),
                         name="join-pool", daemon=True).start()
        return True, "已开始"

    def cancel(self) -> bool:
        """请求停止。正在加入的那一个会做完，之后不再开新的。"""
        with self._lock:
            if not self._running:
                return False
            self._stopping = True
        self._cancel.set()
        self._emit("⏹ 收到停止请求：正在加入的那个会做完，之后不再开新的")
        return True

    # ---------- 干活 ----------

    def _thread(self, label: str, token: str, gap: float, limit: int) -> None:
        try:
            asyncio.run(self._go(label, token, gap, limit))
        except Exception as exc:  # noqa: BLE001 —— 任何炸法都要落到页面上
            self._update(error=f"{type(exc).__name__}: {exc}")
            self._emit(f"⛔ 异常终止：{type(exc).__name__}: {exc}")
            try:
                self._emit(traceback.format_exc(limit=6))
            except Exception:  # noqa: BLE001
                pass
        finally:
            with self._lock:
                self._running = False
                self._stopping = False
                self._finished_at = time.time()

    async def _go(self, label: str, token: str, gap: float, limit: int) -> None:
        from qqdrive.channels.mcp_client import MCPClient
        from qqdrive.channels.token import FileTokenProvider
        from qqdrive.core.config import load_config
        from qqdrive.models.entities import Channel
        from qqdrive.services.prospector import is_permanent_join_error
        from qqdrive.store.repository import Store

        cfg = load_config()
        pool = pool_of(cfg)
        store = Store(cfg.store.db_path)
        client = MCPClient(cfg.channel, FileTokenProvider(token))
        try:
            try:
                chans = store.list_channels()
            except Exception:  # noqa: BLE001 —— 读不到名字不影响补，只是日志不好看
                chans = []
            names = {c.guild_id: c.name for c in chans if c.name}
            known = {c.guild_id for c in chans}
            self._emit(f"===== 补入频道 · {label} =====")
            self._emit(f"投放池 {len(pool)} 个（白名单 ∪ 台账 ∪ 已加入，与护栏同一口径）")
            self._emit("正在问 QQ：这个号现在在哪些频道里…")

            try:
                joined = await _joined_of(client, token)
            except Exception as exc:  # noqa: BLE001
                self._emit(f"⛔ 拿不到该号的频道列表：{type(exc).__name__}: {exc}")
                self._emit("   （拿不到就当「一个都没加」是危险的 —— 那样会把整个池子重加一遍，所以这里直接停）")
                return

            todo = sorted(pool - joined)
            self._update(pool=len(pool), joined=len(pool & joined), todo=len(todo))
            self._emit(f"该号已覆盖 {len(pool & joined)}/{len(pool)}，缺口 {len(todo)} 个")
            if not todo:
                self._emit("✅ 已全覆盖，无需操作")
                return

            n = min(limit or len(todo), len(todo))
            self._update(total=n)
            self._emit(f"本次补 {n} 个，间隔 {gap:.0f}s（预计约 {n * gap / 60:.0f} 分钟）"
                       f"—— 中途可以点「停止」")

            def ensure_row(gid: str) -> None:
                """保证 `channel` 表里有这一行。

                ⚠️ `mark_joined` 和 `record_join_error` 都是 **UPDATE，不建行**。
                某个频道只在 `.env` 白名单/台账里、从来没被采集到时，表里没有它 ——
                此时两次写入都是空转：加入动作白做一遍（下一轮 sync 看不到它，
                当"没加入"），失败原因也留不下痕。先补一个空壳行（只带 guild_id，
                不会覆盖已有频道的名字/人数）。
                """
                if gid in known:
                    return
                try:
                    store.upsert_channel(Channel(guild_id=gid))
                    known.add(gid)
                except Exception as exc:  # noqa: BLE001
                    self._emit(f"  ⚠️ 建 {gid} 的本地记录失败（不影响加入本身）：{exc}")

            ok = skipped = 0
            for i, gid in enumerate(todo[:n], 1):
                if self._cancel.is_set():
                    self._emit(f"⏹ 已停止（本次成功 {ok} 个）")
                    break
                name = names.get(gid) or gid
                try:
                    await client.call_as(token, JOIN_ACTION, {"guild_id": gid})
                    ok += 1
                    ensure_row(gid)
                    # ⚠️ 必须落 `join_source='self'`（本方法默认值）：这是一次
                    #    **真的加入动作**。不记的话下一轮 `sync_joined` 会把它判成
                    #    sync（"仅在某号列表里看到"），然后把它从投放池里踢出去 ——
                    #    白加一遍。`mark_joined` 同时会清掉旧的 join_error。
                    store.mark_joined(gid)
                    self._emit(f"  [{i}/{n}] ✅ {name}")
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)
                    if is_permanent_join_error(msg):
                        # 满员频道是所有号都进不去，不是这个号的问题 —— 跳过继续，
                        # 别让它卡住后面几十个。顺手留痕，下次别再烧额度。
                        skipped += 1
                        ensure_row(gid)
                        try:
                            store.record_join_error(gid, msg)
                        except Exception:  # noqa: BLE001
                            pass
                        self._emit(f"  [{i}/{n}] ⏭ {name} —— 永久（{msg[:40]}）")
                    else:
                        self._update(failed=1, done=i, ok=ok, skipped=skipped)
                        self._emit(f"  [{i}/{n}] ❌ {name} —— {type(exc).__name__}: {msg[:120]}")
                        self._emit("⛔ 非永久原因，立即停止"
                                   "（不做「重试到成功为止」—— 那正是撞风控的方式）")
                        break
                self._update(ok=ok, skipped=skipped, done=i)

                # ⚠️ 用 `to_thread(cancel.wait, gap)` 而不是 `asyncio.sleep(gap)`：
                #    25 秒的等待必须能被「停止」立刻打断，否则点了停止还要干等半分钟。
                if i < n and await asyncio.to_thread(self._cancel.wait, gap):
                    self._emit(f"⏹ 已停止（本次成功 {ok} 个）")
                    break

            self._emit("复核中：再问一次这个号的频道列表…")
            try:
                now = await _joined_of(client, token)
                hit = len(pool & now)
                self._emit(f"结果：本次成功 {ok} 个、永久跳过 {skipped} 个；"
                           f"该号共 {len(now)} 个频道，覆盖投放池 {hit}/{len(pool)}")
                if hit < len(pool):
                    self._emit(f"⚠️ 还差 {len(pool) - hit} 个 —— 若都是满员频道（永久），"
                               f"这些目标对非主号不可达，投放时的换号重试会兜住。"
                               f"再点一次「开始补」会重新算缺口接着补。")
                self._update(pool=len(pool), joined=hit, todo=len(pool) - hit)
            except Exception as exc:  # noqa: BLE001
                self._emit(f"⚠️ 复核失败（不影响已经加进去的）：{type(exc).__name__}: {exc}")
        finally:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass
