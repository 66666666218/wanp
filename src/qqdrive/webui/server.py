"""本地 Web 控制台（服务端本身只用标准库）。

为什么用 `http.server` 而不是 FastAPI/uvicorn：
  打包成 exe 时，多一层 ASGI 栈就多一层隐藏导入和事件循环的坑。
  本看板只服务 `127.0.0.1`、并发个位数，标准库完全够用，
  而且 PyInstaller 对它零配置。

  ⚠️ 唯一破例的是「群二维码识别」：`services/group_invite.py` 要用
  zxing-cpp + Pillow 读像素。那两个只在**解码那一瞬间**才 import，
  缺了也只影响上传二维码（会明确提示"请直接粘链接"），不影响看板启动。

安全口径：
  · 只绑 `127.0.0.1`（不对外）；
  · 所有写动作要求 `X-QQ-Token` 头 = 启动时随机生成的令牌
    （页面里注入）—— 挡掉"随便一个网页往 localhost POST"的 CSRF；
  · 再校一次 `Origin`/`Referer` 必须是本机。
"""

from __future__ import annotations

import argparse
import io
import json
import mimetypes
import os
import secrets
import socket
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from qqdrive.webui import data as D
from qqdrive.webui import group as G
from qqdrive.webui import join as J
from qqdrive.webui import plan as P
from qqdrive.webui.login import AccountLogin
from qqdrive.webui.runner import RoundRunner

_TOKEN = secrets.token_urlsafe(18)
#: 静态资源版本号（每次启动重算）。前端 JS 靠 `__CSRF_TOKEN__` 注入拿令牌，
#: 一旦被浏览器缓存，用户改完配置/重启后页面还在跑旧脚本 —— 这类"改了没反应"
#: 极难查，所以 app.js / app.css 的 URL 都带这个版本号。
_ASSET_VER = secrets.token_hex(4)
_RUNNER = RoundRunner()
_LOGIN = AccountLogin()
_JOIN = J.JoinRunner()
_NOTES: list[str] = []          # 自举提示（首次运行时可能非空）
#: 卡密授权管理器：main() 里 load_dotenv 之后懒装配（LICENSE_ENFORCE=0 ⇒ None）
_LICENSE: Any = None
#: ⚠️ 懒装配必须加锁：看板轮询很密（前端 2s 一次），首屏同时发出
#: `/api/overview` + `/api/license` + `/api/rounds` 三个请求，都在
#: `_LICENSE is None` 上撞车 ⇒ 各建一个 LicenseManager。多出来的实例
#: 带着**各自的**内存状态写同一个 `data/license.json`，可能把
#: last_ok_server_ts 写回退（触发服务器的签名时间倒流判定 ⇒ 授权失效）。
_LICENSE_LOCK = threading.Lock()


def _license_mgr() -> Any:
    global _LICENSE
    if _LICENSE is not None:
        return _LICENSE
    with _LICENSE_LOCK:
        if _LICENSE is None:          # 双重检查：拿到锁后再确认一次
            from qqdrive.core.config import load_config
            from qqdrive.services.license import build_from_config

            mgr = build_from_config(load_config())
            if mgr is not None:
                mgr.start_background()   # daemon 心跳线程，重复调用有判重
            _LICENSE = mgr
    return _LICENSE


# ---------- 工具 ----------

def _say(msg: str) -> None:
    """安全地往控制台打一行。

    ⚠️ 打包后这是**必踩**的坑（2026-10-17 实测）：Windows 控制台默认 GBK，
    `print("⚠️ ...")` 直接抛 `UnicodeEncodeError: 'gbk' codec can't encode
    character '\\u26a0'`，而且异常发生在 `main()` 里 ⇒ 程序**还没开始服务就退出**，
    双击 exe 的人只会看到窗口一闪。
    两道保险：先把 stdio 强行切成 UTF-8（`_setup_stdio`），
    再在 print 外面兜一层 —— 任何编码问题都不许挡住服务启动。
    """
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:  # noqa: BLE001
            pass


class _BufFan:
    """`sys.stdout.buffer` 的多路版本（`_Tee` 的字节层）。

    ⚠️ 这不是洁癖（2026-10-17 踩）：`qqdrive.cli` 的 `_out()` / `_err()` 走的是
    **`sys.stdout.buffer.write(bytes)`** —— 为了绕开 Windows 控制台的 GBK。
    而 `_Tee.buffer` 原先只返回**第一个**有 buffer 的流，于是开发模式跑
    `--daily` 时，CLI 那些行只上了控制台、**一行都没进 run.log**。
    """

    def __init__(self, streams: Any) -> None:
        self._b: list[Any] = []
        for s in streams:
            try:
                b = getattr(s, "buffer", None)
            except Exception:  # noqa: BLE001 —— 半死的占位流
                b = None
            if b is not None:
                self._b.append(b)

    def write(self, data: Any) -> int:
        n = 0
        for b in self._b:
            try:
                n = b.write(data) or n
            except Exception:  # noqa: BLE001
                continue
        return n if n else len(data)

    def flush(self) -> None:
        for b in self._b:
            try:
                b.flush()
            except Exception:  # noqa: BLE001
                continue


class _Tee:
    """把输出同时写进多个流（控制台 + `data/ui.log`）。

    任何一个流写失败都不影响其它 —— 打包成窗口程序后，控制台流可能是个
    半死对象（`--windowed` 下 PyInstaller 给的 `sys.stdout` 不一定是 `None`），
    只要它抛一次就把整行日志丢了，很难查。
    """

    def __init__(self, *streams: Any) -> None:
        self._s = [s for s in streams if s is not None]

    def write(self, data: str) -> int:
        n = 0
        for s in self._s:
            try:
                n = s.write(data) or n
            except Exception:  # noqa: BLE001
                continue
        return n

    def writelines(self, lines: Any) -> None:
        for ln in lines:
            self.write(ln)

    def flush(self) -> None:
        for s in self._s:
            try:
                s.flush()
            except Exception:  # noqa: BLE001
                continue

    def reconfigure(self, **kw: Any) -> None:
        for s in self._s:
            try:
                s.reconfigure(**kw)
            except Exception:  # noqa: BLE001
                continue

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:
        return "utf-8"

    @property
    def buffer(self) -> Any:
        return _BufFan(self._s)


def _setup_stdio() -> None:
    """把 stdout/stderr 切成 UTF-8；打包后**再落一份到 `data/ui.log`**。

    ⚠️ 窗口模式打包（`--windowed`）后没有控制台：`sys.stdout` / `sys.stderr`
    可能是 `None`，也可能是个写不进去的占位对象。两种情况都会让
    `print()` 抛异常，而且是从采集/发帖线程里抛 —— 表现成"跑到一半突然停了"，
    比崩溃还难查。所以冻结后一律 `Tee`：能写控制台就写，同时必定写日志文件。
    """
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    if getattr(sys, "frozen", False) or sys.stdout is None or sys.stderr is None:
        stream = _log_stream()
        if stream is not None:
            sys.stdout = _Tee(sys.stdout, stream)
            sys.stderr = _Tee(sys.stderr, stream)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def _log_stream() -> Any:
    """无控制台时的日志去处（`data/ui.log`，超 8 MB 只轮转一份）。"""
    try:
        from pathlib import Path

        p = Path(D.app_root()) / "data" / "ui.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file() and p.stat().st_size > 8 * 1024 * 1024:
            p.replace(p.with_name("ui.1.log"))
        return open(p, "a", encoding="utf-8", errors="replace", buffering=1)  # noqa: SIM115 —— 活到进程结束
    except Exception:  # noqa: BLE001 —— 连日志都开不了也不能挡启动
        return None


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")


def _as_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _round_busy() -> bool:
    """「跑一轮」在跑吗。"""
    return _RUNNER.running()


def _join_busy() -> bool:
    """「补入频道」在跑吗。

    两者都会打 QQ、都会写库，**不能同时跑**（日志会串、还会抢同一个号的频率），
    所以互相拒绝。抽成函数是为了能单测这条策略本身。
    """
    return _JOIN.running()


def _static_path(name: str) -> "Path | None":
    """`/static/<name>` → 磁盘路径；不合法/不存在返回 None。

    ⚠️ 必须先 `basename`：否则 `GET /static/../../.env`
    就能把配置（含各盘 cookie/token）读走。也顺带挡掉子目录与隐藏文件。
    """
    from pathlib import Path

    safe = os.path.basename(name or "")
    if not safe or safe.startswith("."):
        return None
    p: Path = D.static_dir() / safe
    return p if p.is_file() else None


class Handler(BaseHTTPRequestHandler):
    server_version = "qqdrive-console"
    protocol_version = "HTTP/1.1"

    # --- 基础 ---

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        """默认实现会把每条请求打到 stderr；打包后没人看，还会拖慢轮询。"""

    def _send(self, body: bytes, status: int = 200, ctype: str = "application/json; charset=utf-8",
              extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: Any, status: int = 200) -> None:
        self._send(_json_bytes(obj), status)

    def _err(self, msg: str, status: int = 400) -> None:
        self._json({"ok": False, "error": msg}, status)

    def _body(self) -> dict:
        n = _as_int(self.headers.get("Content-Length"), 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _raw_body(self, limit: int) -> bytes:
        """读原始字节（上传二维码图片用）。

        超限时**要先把请求体读完再拒绝**：HTTP/1.1 长连接下没读完的字节会被
        当成下一个请求的开头，表现是"上传一张大图之后整个页面 404"。
        """
        n = _as_int(self.headers.get("Content-Length"), 0)
        if n <= 0:
            return b""
        if n > limit:
            left = n
            while left > 0:
                chunk = self.rfile.read(min(left, 256 * 1024))
                if not chunk:
                    break
                left -= len(chunk)
            raise ValueError(f"图片太大（{n // 1024 // 1024} MB），请裁到只留二维码")
        return self.rfile.read(n)

    # --- CSRF ---

    def _local_origin(self) -> bool:
        """Origin/Referer 必须是本机（浏览器跨站请求会带上别的站点）。"""
        for h in ("Origin", "Referer"):
            v = self.headers.get(h)
            if not v:
                continue
            try:
                host = urlparse(v).hostname or ""
            except Exception:  # noqa: BLE001
                return False
            return host in ("127.0.0.1", "localhost", "::1")
        return True          # 两个头都没有（curl / 自带页面）交给 token 把关

    def _write_ok(self) -> bool:
        if not self._local_origin():
            self._err("拒绝：来源不是本机", 403)
            return False
        if self.headers.get("X-QQ-Token") != _TOKEN:
            self._err("拒绝：缺少或错误的令牌（刷新页面重试）", 403)
            return False
        return True

    # --- 路由 ---

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                return self._index()
            if u.path == "/favicon.ico":
                return self._send(b"", 204, "image/x-icon")
            if u.path.startswith("/static/"):
                return self._static_file(u.path[len("/static/"):])
            if u.path == "/api/health":
                return self._json({"ok": True, "token_required": True,
                                   "root": str(D.app_root()), "notes": _NOTES})
            if u.path == "/api/overview":
                return self._json({"ok": True, "data": D.overview()})
            if u.path == "/api/rounds":
                return self._json({"ok": True, "data": D.rounds(_as_int(q.get("n"), 12))})
            if u.path == "/api/plan":
                return self._json({"ok": True, "data": P.summary()})
            if u.path == "/api/accounts":
                return self._json({"ok": True, "data": D.accounts()})
            if u.path == "/api/pool":
                return self._json({"ok": True, "data": D.pool()})
            if u.path == "/api/blocklist":
                return self._json({"ok": True, "data": D.blocklist()})
            if u.path == "/api/targets":
                return self._json({"ok": True, "data": D.targets()})
            if u.path == "/api/log":
                return self._json({"ok": True,
                                   "data": D.tail_log(_as_int(q.get("offset"), -1))})
            if u.path == "/api/report":
                return self._json({"ok": True,
                                   "data": D.latest_report(q.get("name", ""))})
            if u.path == "/api/run/status":
                return self._json({"ok": True,
                                   "data": _RUNNER.status(_as_int(q.get("since"), 0))})
            if u.path == "/api/account/login":
                st = _LOGIN.status()
                if not st["running"]:
                    # ⚠️ 不能只在 phase=="idle" 时给建议：扫完/取消后 phase 停在
                    # cancelled/success，再打开弹层就没建议值，输入框空着。
                    from qqdrive.services.account_registry import suggested_label
                    st["suggest"] = suggested_label()
                return self._json({"ok": True, "data": st})
            if u.path == "/api/group":
                return self._json({"ok": True, "data": G.settings()})
            if u.path == "/api/join":
                return self._json({"ok": True,
                                   "data": _JOIN.status(_as_int(q.get("since"), -1))})
            if u.path == "/api/license":
                lm = _license_mgr()
                data = lm.status() if lm is not None else {
                    "state": "off", "machine": "", "note": "LICENSE_ENFORCE=0，未启用授权"}
                return self._json({"ok": True, "data": data})
            return self._err("未知路径", 404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._err(f"{type(exc).__name__}: {exc}", 500)

    def do_POST(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        if not self._write_ok():
            return
        body = self._body()
        try:
            if u.path == "/api/run":
                # 补入频道和跑一轮都会打 QQ、都会写库（mark_joined / 投放记录），
                # 同时跑等于两个进程抢同一个号，日志还会串在一起。
                if _join_busy():
                    return self._json({"ok": False,
                                       "message": "正在补入频道，等它结束再跑"}, 409)
                stages = {s.strip() for s in str(body.get("stages") or "").split(",")
                          if s.strip()} or None
                ok, msg = _RUNNER.start(
                    dry_run=bool(body.get("dry_run")),
                    targets=_as_int(body.get("targets"), 0),
                    stages=stages,
                )
                return self._json({"ok": ok, "message": msg}, 200 if ok else 409)
            if u.path == "/api/pool/source":
                changed = D.set_source(str(body.get("guild_id") or ""),
                                       str(body.get("source") or ""))
                return self._json({"ok": changed,
                                   "message": "已更新" if changed else "没有这个频道"})
            if u.path == "/api/plan/params":
                try:
                    return self._json({"ok": True, "data": P.set_params(body)})
                except P.PlanError as exc:
                    return self._json({"ok": False, "message": str(exc)}, 400)
            if u.path == "/api/account/login":
                ok, msg = _LOGIN.start(str(body.get("label") or ""))
                return self._json({"ok": ok, "message": msg}, 200 if ok else 409)
            if u.path == "/api/account/login/cancel":
                changed = _LOGIN.cancel()
                return self._json({"ok": changed,
                                   "message": "已取消" if changed else "没有进行中的扫码"})
            if u.path == "/api/unblock":
                changed = D.unblock(str(body.get("guild_id") or ""),
                                    str(body.get("channel_id") or ""))
                return self._json({"ok": changed,
                                   "message": "已撤销" if changed else "黑名单里没这条"})
            if u.path == "/api/group":
                # 群引流：文案 + 链接（链接留空 = 关掉链接，回到只用文案/二维码）
                data = G.save(str(body.get("caption") or ""),
                              str(body.get("url") or ""),
                              drop_qr=bool(body.get("drop_qr")))
                return self._json({"ok": True, "message": "已保存", "data": data})
            if u.path == "/api/join/plan":
                # 只查不写：先让人看清楚"还差多少、大概要多久"，再决定要不要动
                try:
                    data = J.plan(str(body.get("label") or ""))
                except J.JoinError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
                return self._json({"ok": True, "data": data})
            if u.path == "/api/join/start":
                if _round_busy():
                    return self._json({"ok": False,
                                       "message": "有一轮在跑，等它结束再补"}, 409)
                ok, msg = _JOIN.start(str(body.get("label") or ""),
                                      gap=body.get("gap") or J.GAP_DEFAULT,
                                      limit=_as_int(body.get("limit"), 0))
                return self._json({"ok": ok, "message": msg}, 200 if ok else 409)
            if u.path == "/api/join/cancel":
                changed = _JOIN.cancel()
                return self._json({"ok": changed,
                                   "message": "已请求停止" if changed else "没有在跑的补入群"})
            if u.path == "/api/license/activate":
                lm = _license_mgr()
                if lm is None:
                    return self._json({"ok": False,
                                       "error": "LICENSE_ENFORCE=0，授权未启用"})
                ok, msg = lm.activate(str(body.get("card") or ""))
                return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
            if u.path == "/api/license/heartbeat":
                lm = _license_mgr()
                if lm is None:
                    return self._json({"ok": False,
                                       "error": "LICENSE_ENFORCE=0，授权未启用"})
                ok, msg = lm.heartbeat(force=True)
                return self._json({"ok": ok, "message": msg})
            return self._err("未知路径", 404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._err(f"{type(exc).__name__}: {exc}", 500)

    def do_PUT(self) -> None:  # noqa: N802
        """图片上传走**原始字节**（不是 JSON 里的 base64）。

        base64 会把 8 MB 的图撑到 11 MB 再进内存两次，而这张图本来就是本地
        文件 —— 直接 `Content-Type: image/png` + 二进制体最省事。
        """
        u = urlparse(self.path)
        if not self._write_ok():
            return
        if u.path != "/api/group/qr":
            return self._err("未知路径", 404)
        try:
            raw = self._raw_body(G.MAX_QR_BYTES)
            from qqdrive.services.group_invite import QrError

            try:
                data = G.save_qr(raw, self.headers.get("X-File-Name") or "")
            except QrError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            ok = not data.get("error")
            return self._json({"ok": ok, "message": "已识别" if ok else data["error"],
                               "data": data}, 200 if ok else 400)
        except ValueError as exc:
            return self._err(str(exc), 413)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._err(f"{type(exc).__name__}: {exc}", 500)

    # --- 页面 ---

    def _index(self) -> None:
        p = D.static_dir() / "index.html"
        try:
            html = p.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            return self._send(f"找不到前端页面：{p}（{exc}）".encode("utf-8"),
                              500, "text/plain; charset=utf-8")
        # 资源版本号（app.css / app.js 的 ?v=）—— 只替换这一处，令牌不再进 HTML
        html = html.replace("__ASSET_VER__", _ASSET_VER)
        return self._send(html.encode("utf-8"), 200, "text/html; charset=utf-8")

    def _static_file(self, name: str) -> None:
        """静态资源：app.css / app.js / 打赏码图。

        ⚠️ `app.js` 里的 `__CSRF_TOKEN__` 必须**在这里**替换成真令牌 ——
        它就是原来内联脚本里那一行 `const TOKEN = "..."`。替换后带
        `no-store`（`_send` 默认就带），避免浏览器把带令牌的脚本落盘缓存。
        """
        p = _static_path(name)
        if p is None:
            return self._err("没有这个文件", 404)
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if p.suffix in (".js", ".css"):
            ctype += "; charset=utf-8"
        try:
            raw = p.read_bytes()
        except Exception:  # noqa: BLE001
            return self._err("读不到这个文件", 500)
        if p.suffix == ".js" and b"__CSRF_TOKEN__" in raw:
            raw = raw.replace(b"__CSRF_TOKEN__", _TOKEN.encode())
        return self._send(raw, 200, ctype)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _pick_port(host: str, start: int) -> int:
    """从 start 往上找第一个能绑的端口。"""
    for port in range(start, start + 40):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind((host, port))
                return port
            finally:
                s.close()
        except OSError:
            continue
    raise SystemExit(f"端口 {start}~{start + 39} 全被占用")


def _busy() -> bool:
    """现在有没有正在跑的长任务（用来决定关窗口前要不要确认）。"""
    return _round_busy() or _join_busy()


def serve(*, host: str = "127.0.0.1", port: int = 8765,
          ui: str = "window") -> None:
    """起服务。

    `ui` 三档：
      · `window`（默认）—— 起一个**真窗口**（pywebview + WebView2），关窗口即退出；
      · `browser` —— 老行为，调系统浏览器打开；
      · `none` —— 只起服务，不开任何界面（脚本 / UI 测试用）。
    """
    port = _pick_port(host, port)
    url = f"http://{host}:{port}/"
    srv = _Server((host, port), Handler)

    _say("=" * 56)
    _say("  QQ频道网盘运营台")
    _say(f"  数据目录：{D.app_root()}")
    if ui == "window":
        _say("  正在打开窗口…（关掉窗口 = 退出）")
    elif ui == "browser":
        _say(f"  打开这个地址：{url}")
        _say("  关掉这个窗口 = 停止服务")
    else:
        _say(f"  服务地址：{url}（无界面模式）")
    _say("")
    _say("  作者：zhou031208n（微信 / QQ 同号）")
    _say("  装不上、跑不通、想加功能，直接找作者。")
    _say("  用得顺手可以打赏一杯咖啡（页面最下方有码）—— 纯自愿，不影响功能。")
    _say("=" * 56)

    # 预热二维码解码器：首次 import（Pillow + zxing-cpp 编译扩展）要几百毫秒到几秒，
    # 等到用户第一次上传二维码时才在请求线程里 import，界面会卡在「识别中…」。
    threading.Thread(target=G.warmup, name="qr-warmup", daemon=True).start()

    if ui != "window":
        if ui == "browser":
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            _say("\n已停止")
        finally:
            srv.server_close()
        return

    # 窗口模式：服务跑在后台线程，主线程交给窗口（`webview.start` 会阻塞到窗口关闭）
    threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
    try:
        from qqdrive.webui import window as W

        root = D.app_root()
        W.run(url, busy=_busy,
              icon=Path(root) / "app.ico",
              storage=Path(root) / "data" / "webview")
    except KeyboardInterrupt:
        _say("\n已停止")
    finally:
        srv.shutdown()
        srv.server_close()


def _alert(msg: str, title: str = "QQ频道运营台") -> None:
    """没有控制台时也能让人看到的一句话（窗口化的 exe 里 `input()` 根本没用）。

    直接用 `MessageBoxW`：不依赖 tkinter（打包时被排掉了），也不会因为
    没有 stdin 抛二次异常 —— 启动失败的提示比什么都重要。
    """
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, str(msg), title, 0x40)  # MB_ICONINFORMATION
    except Exception:  # noqa: BLE001
        pass


def _run_daily(extra: list[str]) -> int:
    """`--daily`：计划任务用的无界面入口（等价于 `tools/daily.bat`）。

    为什么要把「跑一轮」做进程序本体（2026-10-17，A 方案）：
      · 原来计划任务跑的是**仓库里**的 `tools/daily.bat`，而界面装在
        `D:\\qq频道\\QQ频道运营台` —— 于是同一台机器上慢慢长出**两套数据**：
        仓库的 `data/` 在长（每轮都在写），安装目录的 `data/` 冻在安装那一刻。
        结果就是"窗口里的记录永远停在装软件的时候"，越用越偏。
      · 现在程序自己就是执行入口：数据根 = 程序所在目录，装完只有一套。
        `tools/daily.bat` 保留给开发时用（跑仓库那份），两条路互不干扰。

    与 `daily.bat` 等价的三件事，一件都不能少：
      1. 工作目录切到程序目录 —— `DB_PATH` / `DAILY_REPORT_DIR` 都是**相对路径**
         （`data/...`），不切就会在"任务计划程序的工作目录"里另起一套空库；
      2. `===== run at ... =====` 和 `exit=N` 写进 `data/daily/run.log`
         —— 界面的轮次表就是按这两行切轮、判"跑完/中断"的；
      3. 这一轮的所有输出都落进同一个 run.log（窗口化的 exe 没有控制台）。

    ⚠️ **绝不弹窗**：这里跑在任务计划程序里，没人会来点"确定" ——
    一个 `MessageBoxW` 就能把一轮挂到 2 小时超时。
    """
    try:
        os.chdir(D.app_root())
    except Exception:  # noqa: BLE001
        pass
    try:
        from qqdrive.core.config import load_dotenv

        load_dotenv(".env")
    except Exception:  # noqa: BLE001
        pass

    try:
        log = P.log_path()
        log.parent.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001 —— 连日志都开不了，只能退回默认位置
        log = Path("data") / "daily" / "run.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(f"⛔ 取日志路径失败：{type(exc).__name__}: {exc}\n",
                           encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return 1

    try:
        # 三个细节都不能省（2026-10-17 实测）：
        #   · `ab` + `buffering=0`：`qqdrive.cli` 的 `_out/_err` 走的是
        #     `sys.stdout.buffer.write(bytes)`（为绕开控制台 GBK），完全绕过文本层。
        #     留默认 8 KB 缓冲的话，界面上的"实时日志"要攒够 8 KB 才动一下，
        #     25 分钟的一轮看起来就像卡死 —— `daily.bat` 当年用 `python -u`
        #     解决的正是这件事。
        #   · `newline="\n"`：CLI 那半边本来就是 LF，这里跟着统一，
        #     免得同一份日志里 CRLF/LF 混着（`data.tail_log` 两种都能读，但没必要混）。
        #   · `write_through` + `line_buffering`：自己写的 `===== run at =====`
        #     和 `exit=N` 立刻落盘。
        raw = open(log, "ab", buffering=0)
        fh = io.TextIOWrapper(raw, encoding="utf-8", errors="replace",
                              newline="\n", write_through=True, line_buffering=True)
        with fh:
            return _daily_round(fh, extra)
    except OSError:
        # 连日志都开不了（目录只读 / 盘满）：只能靠任务计划程序里的结果码，
        # 这里也不弹窗 —— 弹了没人点，一轮会一直挂到 2 小时超时。
        return 1


def _daily_round(fh: Any, extra: list[str]) -> int:
    """跑一轮，并保证结尾那行 `exit=N` 一定写上（`fh` 已按 append 打开）。"""
    code = 1
    fh.write(P.round_header())
    old = (sys.stdout, sys.stderr)
    if getattr(sys, "frozen", False):
        sys.stdout = sys.stderr = fh          # 窗口化：没有控制台可写
    else:
        sys.stdout = _Tee(old[0], fh)         # 开发时控制台也看得见
        sys.stderr = _Tee(old[1], fh)
    try:
        from qqdrive.cli import main as cli_main

        code = int(cli_main(["daily", *extra]) or 0)
    except SystemExit as exc:                 # argparse 出错走这里
        code = exc.code if isinstance(exc.code, int) else 1
    except BaseException:  # noqa: BLE001 —— 崩了也要留 exit= 和栈
        traceback.print_exc()
        code = 1
    finally:
        sys.stdout, sys.stderr = old
        fh.write(P.round_footer(code))
        try:
            fh.flush()
        except Exception:  # noqa: BLE001
            pass
    return code


def main(argv: list[str] | None = None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    # `--daily` 走另一条完全不同的路（没有界面、没有 HTTP），必须在
    # `_setup_stdio` / argparse 之前分出去：后面那套会把 stdout 重定向到
    # `ui.log`，而这一轮的日志必须进 `data/daily/run.log`。
    if "--daily" in args_in:
        args_in.remove("--daily")
        return _run_daily(args_in)

    _setup_stdio()
    ap = argparse.ArgumentParser(
        prog="qqdrive-gui", add_help=True,
        epilog="另有 `--daily [daily 的参数]`：不开界面，直接跑一轮每日运营"
               "（计划任务用的入口，等价于 tools/daily.bat，日志进 data/daily/run.log）。")
    ap.add_argument("--port", type=int, default=int(os.environ.get("QQDRIVE_UI_PORT", 8765)))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--browser", action="store_true", help="用系统浏览器打开（默认开窗口）")
    ap.add_argument("--no-browser", "--headless", dest="headless", action="store_true",
                    help="只起服务，不开任何界面（脚本 / UI 测试用）")
    args = ap.parse_args(args_in)

    ui = "none" if args.headless else ("browser" if args.browser else "window")

    # ⚠️ 必须在 load_config 之前切到程序所在目录：
    #    DB_PATH / DAILY_REPORT_DIR 默认都是**相对路径**（data/…），
    #    打包后 cwd 可能是系统的任意位置，切晚了数据就写到别处去。
    try:
        os.chdir(D.app_root())
    except Exception:  # noqa: BLE001
        pass
    try:
        from qqdrive.core.config import load_dotenv
        load_dotenv(".env")
    except Exception:  # noqa: BLE001
        pass

    if ui == "window":
        from qqdrive.webui import window as W

        ok, why = W.available()
        if not ok:
            _say(f"⚠️ 开不了窗口：{why}")
            _say("   这次改用系统浏览器打开。")
            ui = "browser"

    # 自举放在 load_dotenv 之后：先让已有的 .env 生效，缺了才生成模板
    global _NOTES
    try:
        _NOTES = D.bootstrap()
    except Exception as exc:  # noqa: BLE001
        _NOTES = [f"自举失败：{exc}"]
    for n in _NOTES:
        _say(f"⚠️ {n}")

    try:
        serve(host=args.host, port=args.port, ui=ui)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001
        _say(f"⛔ 启动失败：{type(exc).__name__}: {exc}")
        traceback.print_exc()
        # 双击 exe 的人看不到崩溃后的窗口（会一闪而过），停一下让人读错误
        if getattr(sys, "frozen", False):
            _alert(f"启动失败：\n\n{type(exc).__name__}: {exc}\n\n"
                   f"详细日志：{os.path.join(D.app_root(), 'data', 'ui.log')}")
            try:
                input("按回车退出…")
            except Exception:  # noqa: BLE001 —— 窗口模式下没有 stdin
                pass
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
