# -*- coding: utf-8 -*-
"""首次运行设置(面客,明文,不含业务逻辑)。

    runtime\\python.exe _setup.py

做三件事,都只做一次:
  1. .env 不存在 → 生成 SECRET_KEY + 随机控制台口令,写进 .env;
  2. 没激活 → 起一个本地向导页(浏览器打开),让客户填 20 位卡密,
     后台调 tools/license_activate.py,成功即关页面;
  3. 已就绪 → 直接退出 0,启动.bat 继续起服务。

★ 为什么用浏览器向导而不是 tkinter:嵌入式 Python 不带 tkinter,
  而客户机上一定有浏览器。向导只监听 127.0.0.1,不对外。
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"
LIC_CACHE = ROOT / "data" / "license.json"
PORT = 9019
TIMEOUT_S = 900          # 向导最多等 15 分钟,超时就退出让客户重来

_STYLE = """<style>
body{font-family:system-ui,'Microsoft YaHei',sans-serif;background:#f5f6f8;margin:0;
     color:#222;display:flex;min-height:100vh;align-items:center;justify-content:center}
.card{background:#fff;border-radius:14px;padding:34px 38px;max-width:520px;width:92%;
      box-shadow:0 4px 20px rgba(0,0,0,.08)}
h1{font-size:21px;margin:0 0 10px}p{font-size:14px;line-height:1.8;color:#555}
input{width:100%;box-sizing:border-box;padding:12px 14px;margin:10px 0 16px;
      border:1px solid #ccd;border-radius:9px;font-size:16px;letter-spacing:1px}
button{background:#2f6fed;color:#fff;border:0;border-radius:9px;padding:12px 24px;
       font-size:16px;cursor:pointer;width:100%}button:hover{background:#2557c4}
code{background:#f0f2f5;border-radius:6px;padding:2px 8px;font-size:15px}
.ok{background:#e8f6ee;color:#0a8f4e;border-radius:9px;padding:12px 14px;font-size:14px}
.bad{background:#fdecea;color:#c0392b;border-radius:9px;padding:12px 14px;font-size:14px}
.mut{color:#888;font-size:13px}</style>"""


def _page(body: str) -> str:
    return ("<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>首次设置 · 网盘资源矩阵系统</title>" + _STYLE +
            "</head><body><div class=card>" + body + "</div></body></html>")


def _init_env() -> str:
    """生成 .env,返回控制台口令(要给客户看)。"""
    tpl = ENV.with_name(".env.example")
    text = tpl.read_text(encoding="utf-8") if tpl.exists() else ""
    if not text:
        text = ("SECRET_KEY=\nWEB_PASSWORD=\n"
                "LICENSE_SERVER_URL=https://wanp.tian1she.xyz\n"
                "LLM_VIA_LICENSE_SERVER=1\n")
    try:
        from cryptography.fernet import Fernet
        secret = Fernet.generate_key().decode()
    except Exception:
        secret = secrets.token_urlsafe(32)
    pwd = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(8))
    out, seen = [], set()
    for ln in text.splitlines():
        if ln.startswith("SECRET_KEY="):
            out.append("SECRET_KEY=" + secret)
            seen.add("s")
        elif ln.startswith("WEB_PASSWORD="):
            out.append("WEB_PASSWORD=" + pwd)
            seen.add("p")
        else:
            out.append(ln)
    if "s" not in seen:
        out.insert(0, "SECRET_KEY=" + secret)
    if "p" not in seen:
        out.insert(1, "WEB_PASSWORD=" + pwd)
    ENV.write_text("\n".join(out) + "\n", encoding="utf-8")
    return pwd


def _activated() -> bool:
    """.env 有了、且激活缓存里有到期时间 —— 就认为已就绪。
    真校验留给主服务(guard 会逐项查,这里只做"要不要弹向导"。"""
    if not LIC_CACHE.exists():
        return False
    try:
        d = json.loads(LIC_CACHE.read_text(encoding="utf-8"))
        return bool(d.get("expires_at"))
    except Exception:
        return False


def _activate(card: str) -> tuple[bool, str]:
    card = "".join(card.split())
    if len(card) < 8:
        return False, "卡密格式不对(应该是购买时发的那一串,20 位左右)。"
    # ★ 不走 subprocess 跑 tools/license_activate.py:embeddable 是 isolated
    #   模式,脚本自己那句 `from pyarmor_runtime_000000 import` 在同目录
    #   找不到 runtime(脚本目录不进 sys.path),会直接 ModuleNotFoundError。
    #   这里手工把项目根插进 path,直接调授权模块。
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from app.infra.license import activate, check_local
    except Exception as exc:
        return False, f"包不完整(授权模块加载失败:{type(exc).__name__}),请重新解压。"
    try:
        state = activate(card)
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"激活请求失败:{exc}(检查网络后重试)"
    ok, why = check_local()
    if not ok:
        return False, f"服务器已受理但本地校验未通过:{why}"
    return True, f"激活成功,有效期至 {state.get('expires_at', '')}"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):        # 静默,别把客户吓着
        pass

    def _send(self, html: str, code: int = 200) -> None:
        data = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        pwd = os.environ.get("_FIRST_RUN_PWD", "")
        self._send(_page(f"""
<h1>1 分钟完成设置</h1>
<p>运行环境已经就绪,只差一步:填入购买时拿到的卡密。</p>
<p>激活完成后浏览器会自动打开控制台并<b>自动登录,不需要手抄口令</b>。</p>
<p>下面这串是备用口令(只有换浏览器或客服排障时才用得上,建议截图存一下):</p>
<p>控制台口令:<code style="font-size:19px">{pwd}</code></p>
<p>然后填入卡密:</p>
<form method=post action=/do>
  <input name=card placeholder="粘贴 20 位卡密" autocomplete=off autofocus
         oninput="this.value=this.value.replace(/\\s+/g,'')">
  <button type=submit>下一步:激活并启动</button>
</form>
<p class=mut>一卡绑一台电脑。换电脑请先到授权中心「查询卡密」自助换绑。<br>
激活失败就把页面上的提示截图发给客服。</p>"""))

    def do_POST(self):
        if self.path.split("?")[0] != "/do":
            self._send(_page("<p>未知请求</p>"), 404)
            return
        try:
            n = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(min(n, 4096)).decode("utf-8", "replace")
        except Exception:
            body = ""
        card = (urllib.parse.parse_qs(body).get("card") or [""])[0]
        ok, msg = _activate(card)
        if ok:
            self._send(_page("""
<h1>激活成功</h1>
<div class=ok>这台电脑已经绑定卡密,正在启动服务…</div>
<p>页面可以关掉了。回到黑色窗口,浏览器会自动打开控制台;
没自动打开就把下面这个地址复制到浏览器:</p>
<p><code>http://127.0.0.1:9006</code></p>
<p class=mut>浏览器会自动登录,不需要手填口令。备用口令记在程序目录的 .env 里。</p>"""))
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            pwd = os.environ.get("_FIRST_RUN_PWD", "")
            self._send(_page(f"""
<h1>还差一步</h1>
<div class=bad>{msg}</div>
<p>请核对卡密后重试(可以只贴卡密本身,不要带称呼)。</p>
<form method=post action=/do>
  <input name=card placeholder="粘贴 20 位卡密" autocomplete=off autofocus>
  <button type=submit>重新激活</button>
</form>
<p class=mut>控制台口令仍是 <code>{pwd}</code>。多次失败请联系客服。</p>"""), 400)


def main() -> int:
    pwd = ""
    if not ENV.exists():
        pwd = _init_env()
        print("[设置] 已生成配置文件 .env")
    else:
        for ln in ENV.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("WEB_PASSWORD="):
                pwd = ln.split("=", 1)[1].strip()
                break
        print("[设置] 配置文件已存在,跳过生成")
    if pwd:
        # ★ 每次启动都打一遍:客户第一次没记、黑窗口已经关了,重开也还能查到。
        #   浏览器会自动登录,这一行只是备用(以及给客服排障用)。
        print(f"[设置] 控制台口令:{pwd}    (正常情况浏览器会自动登录,无需手填)")
    os.environ["_FIRST_RUN_PWD"] = pwd

    if _activated():
        print("[设置] 已激活,直接启动")
        return 0

    print("[设置] 尚未激活 —— 正在打开设置页面,请在浏览器里填卡密…")
    srv = None
    for port in range(PORT, PORT + 10):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
            break
        except OSError:
            continue
    if srv is None:
        print("[设置] 本地端口被占用,关掉别的程序后重试")
        return 1

    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    print(f"[设置] 如果浏览器没自动打开,请手动访问:{url}")
    t = threading.Timer(TIMEOUT_S, srv.shutdown)
    t.daemon = True
    t.start()
    srv.serve_forever()
    t.cancel()

    if _activated():
        print("[设置] 激活完成,启动服务…")
        return 0
    print("[设置] 没有完成激活(超时或页面被关掉)。重新双击「启动.bat」即可再来一次。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
