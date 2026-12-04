# -*- coding: utf-8 -*-
"""用户业务库(redu)的**只读**连接器 —— SSH 隧道 + MySQL。

## 为什么是隧道,不是直连
`redu-mysql` 跑在 VPS 的 docker 内网(`172.22.0.2:3306`),**3306 没有映射到
宿主机公网**。这是对的:那个库里存着公众号采集 cookie 和用户密码哈希,
为了一次数据同步去开公网端口是拿安全换方便。所以这里用
`~/.ssh/lic_vps_key`(与发布包上传同一把钥匙)建隧道,只在本机
`127.0.0.1:<随机端口>` 上暴露,进程退出即消失。

## 两个必须做对的点
1. **隧道会死,而且不会自己说**。SSH 连接被回收后 `is_active` 仍可能为
   True,下一次 `connect()` 才在 `pymysql` 里报一个看起来像"数据库挂了"的
   错。所以:每次取连接前先探一次,失败就**重建隧道并重试一次**;
   重建也要失败才抛 `ReduUnavailable` —— 不能把"隧道断了"记成"库坏了"。
2. **只读要主动挡**。这个库是用户的生产库,我们只该读。除了给账号只读权限,
   代码层再挡一道:非 `SELECT/SHOW/DESC/EXPLAIN/WITH` 开头的语句直接拒。
   两道闸都要有 —— 权限是配置,配置会被改;代码是契约。

## 为什么每条 query 新建连接
隧道是长的,MySQL 连接不是:`wait_timeout`(默认 8h,但被 kill 的更多)
会让复用连接在空闲后突然失效。同步是低频任务(一天一次、几百行),
建连成本约 50ms,复用省下的那点时间不值得换来"偶发 2013 lost connection"。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from config.settings import Settings, get_settings

__all__ = ["ReduUnavailable", "query", "one", "ping", "close", "is_open"]


class ReduUnavailable(RuntimeError):
    """连不上 redu 库(隧道或 MySQL)。**与"查询结果为空"严格区分**。"""


#: 允许的语句前缀。`WITH` 是 CTE,读语句,放行。
_READONLY_PREFIXES = ("select", "show", "desc", "describe", "explain", "with")

_lock = threading.RLock()
_server: Any = None          # SSHTunnelForwarder
_fails: int = 0              # 连续失败次数(仅用于日志/诊断,不做熔断 —— 见下)


def _key_path(st: Settings) -> str:
    if st.redu_ssh_key:
        return str(Path(st.redu_ssh_key).expanduser())
    return str(Path.home() / ".ssh" / "lic_vps_key")


def _stop_locked() -> None:
    """关掉现存隧道。**不抛** —— 关不掉也要能继续往下跑重建。"""
    global _server
    srv, _server = _server, None
    if srv is None:
        return
    try:
        srv.stop()
    except Exception:  # noqa: BLE001 - 隧道已经半死时 stop 会抛,忽略
        pass


def _start_locked(st: Settings) -> Any:
    """建一条新隧道。失败抛 `ReduUnavailable`。"""
    key = Path(_key_path(st))
    if not key.exists():
        raise ReduUnavailable(f"SSH 私钥不存在:{key}")
    try:
        from sshtunnel import SSHTunnelForwarder
    except ImportError as exc:  # pragma: no cover - 部署漏装时才有意义
        raise ReduUnavailable("缺少依赖 sshtunnel(需在服务解释器里安装)") from exc

    try:
        srv = SSHTunnelForwarder(
            (st.redu_ssh_host, st.redu_ssh_port),
            ssh_username=st.redu_ssh_user,
            ssh_pkey=str(key),
            remote_bind_address=(st.redu_db_host, st.redu_db_port),
            # 端口 0 = 让系统挑一个空闲口。**不写死 13306**:写死会跟本机
            # 别的项目抢端口,而且抢输了报的错是"端口占用",很容易被当成
            # "库连不上"查半天。
            local_bind_address=("127.0.0.1", 0),
            # 隧道自己别打印到 stdout,日志统一走 logger
            mute_exceptions=True,
        )
        srv.start()
    except Exception as exc:  # noqa: BLE001 - paramiko 的异常族很杂
        raise ReduUnavailable(f"SSH 隧道建立失败:{str(exc)[:160]}") from exc

    if not srv.is_active:
        try:
            srv.stop()
        except Exception:  # noqa: BLE001
            pass
        raise ReduUnavailable("SSH 隧道建立后未激活")
    return srv


def _ensure_locked(st: Settings) -> Any:
    global _server
    if _server is not None and getattr(_server, "is_active", False):
        return _server
    if _server is not None:
        _stop_locked()          # 有残骸先清理,别叠着开
    _server = _start_locked(st)
    return _server


def _connect(st: Settings):
    """取一条 MySQL 连接。隧道断了会自动重建一次。"""
    global _fails
    try:
        import pymysql
    except ImportError as exc:  # pragma: no cover
        raise ReduUnavailable("缺少依赖 pymysql(需在服务解释器里安装)") from exc

    last: Exception | None = None
    for attempt in (1, 2):
        with _lock:
            srv = _ensure_locked(st)
            port = srv.local_bind_port
        try:
            conn = pymysql.connect(
                host="127.0.0.1", port=port,
                user=st.redu_db_user, password=st.redu_db_pass,
                database=st.redu_db_name, charset="utf8mb4",
                connect_timeout=8, read_timeout=st.redu_timeout,
                cursorclass=pymysql.cursors.DictCursor,
            )
            _fails = 0
            return conn
        except Exception as exc:  # noqa: BLE001 - 第一次失败很可能是隧道半死
            last = exc
            _fails += 1
            if attempt == 1:
                # ★ 关键:先拆隧道再重来。只重试不拆,第二次还是撞同一个
                #   半死端口 —— 那等于没重试。
                with _lock:
                    _stop_locked()
                continue
    raise ReduUnavailable(f"MySQL 连接失败:{str(last)[:160]}")


def _assert_readonly(sql: str) -> None:
    head = " ".join(sql.strip().split())[:12].lower()
    if not head.startswith(_READONLY_PREFIXES):
        raise PermissionError("redu 库只允许只读查询(SELECT/SHOW/DESC/EXPLAIN)")
    # 多语句防护:pymysql 不开启 MULTI_STATEMENTS 时本身会拒,这里再显式挡
    # 一次";后跟非空内容"的形态,免得将来有人开了 flag 就失守。
    body = sql.rstrip().rstrip(";")
    if ";" in body:
        raise PermissionError("不允许一次提交多条语句")


def query(sql: str, args: Any = None, st: Settings | None = None) -> list[dict]:
    """执行只读查询,返回 `list[dict]`。连不上抛 `ReduUnavailable`。"""
    st = st or get_settings()
    if not st.redu_enabled:
        raise ReduUnavailable("redu 对接未启用(redu_enabled=False)")
    _assert_readonly(sql)
    conn = _connect(st)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return list(cur.fetchall() or [])
    except ReduUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ReduUnavailable(f"查询失败:{str(exc)[:160]}") from exc
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def one(sql: str, args: Any = None, st: Settings | None = None) -> dict | None:
    rows = query(sql, args, st)
    return rows[0] if rows else None


def ping(st: Settings | None = None) -> tuple[bool, str]:
    """健康检查。**返回 (ok, 说明)**,不抛 —— 给面板/doctor 用。"""
    st = st or get_settings()
    if not st.redu_enabled:
        return False, "未启用"
    try:
        row = one("select 1 as ok, @@version as v", st=st)
    except ReduUnavailable as exc:
        return False, str(exc)[:200]
    except PermissionError as exc:  # 不该发生,但别让面板整块崩
        return False, str(exc)[:200]
    if not row:
        return False, "查询无返回"
    return True, f"MySQL {row.get('v', '?')} 已连通"


def is_open() -> bool:
    """隧道当前是否活着(不发起查询)。"""
    with _lock:
        return bool(_server is not None and getattr(_server, "is_active", False))


def close() -> None:
    """主动关隧道(测试/退出用)。"""
    with _lock:
        _stop_locked()
