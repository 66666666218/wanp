# -*- coding: utf-8 -*-
"""FastAPI 装配工厂。

★ Web 默认只监听 `127.0.0.1` —— 目的是防账号凭据外泄,不是内容限制。
  同理,`web_password` 一旦设了就要真鉴权:控制台里有账号、凭据、代理这些
  一旦泄露就是"整片号码一起死"的东西。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import (accounts, base, buy, capture, pan, pipeline, proxies,
                     system, tracks, views)
from config.settings import get_settings

#: 免鉴权路径(健康检查要能被监控探活)。
#: ★ 以前这里写的是 `/api/system/health` —— 但 system 路由的前缀是 `/api`,
#:   实际路径是 `/api/health`。设了 web_password 之后,监控探活每 30 秒
#:   吃一个 401,"进程活着但探活说死了",比没有探活更误导人。
#:   (这种"配置对不上真实路径"的错,静态读代码看不出来,必须实跑一次。)
_PUBLIC = {"/api/health", "/"}


def _auth_middleware(pwd: str):
    """口令鉴权。`Authorization: Bearer <pwd>` / `X-Token` / `?token=`。"""

    async def _mw(request, call_next):
        if request.url.path in _PUBLIC or request.method == "OPTIONS":
            return await call_next(request)
        token = ""
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        token = token or request.headers.get("x-token", "") \
            or request.query_params.get("token", "")
        if not _eq(token, pwd):
            return JSONResponse({"detail": "未授权"}, status_code=401)
        return await call_next(request)

    return _mw


def _eq(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a or "", b or "")


def create_app() -> FastAPI:
    st = get_settings()
    from app.version import APP_VERSION

    app = FastAPI(title=st.app_name, debug=st.debug, version=APP_VERSION)

    if st.web_password:
        app.add_middleware(BaseHTTPMiddleware,
                           dispatch=_auth_middleware(st.web_password))

    #: ★ 续费模式(2026-11-20):授权到期/未激活时,`guard()` 不再一退了之,
    #:   进程照样起来,但**只挂 base + buy** —— 发布/采集/养号的路由根本
    #:   不存在(不是"挂了再返 403",那还能被参数绕过)。调度器同理
    #:   (`main.run_all` 看 mode 决定不启动)。这样客户才能自己进来买卡。
    from app.infra import license as _lic

    app.include_router(base.router)      # 探活 + 授权状态:两种模式都要
    app.include_router(buy.router)       # 购买/续费:两种模式都要
    if _lic.current_mode() != "renewal":
        app.include_router(system.router)
        app.include_router(accounts.router)
        app.include_router(capture.router)
        app.include_router(proxies.router)
        app.include_router(pan.router)
        app.include_router(pipeline.router)
        app.include_router(tracks.router)
        app.include_router(views.router)

    # ★ 控制台单页(2026-10-18 补):以前只有 JSON API,浏览器打开 `/` 是
    #   404 —— 交付物说"本地 Web 控制台",人却只能 curl。
    #   单文件内联(无额外静态资源请求),所以鉴权只需放行 `/` 这一个路径。
    @app.get("/", include_in_schema=False)
    def console():
        from fastapi.responses import HTMLResponse

        p = Path(__file__).resolve().parent.parent / "web" / "console.html"
        if not p.exists():
            return HTMLResponse("<h1>控制台文件缺失:web/console.html</h1>",
                                status_code=500)
        return HTMLResponse(p.read_text(encoding="utf-8"))

    @app.on_event("startup")
    def _startup() -> None:
        from app.db.database import init_db

        init_db()
        if _lic.current_mode() == "renewal":
            # 续费模式不碰业务模块:赛道预热要读 materials/domains,而这些
            # 在本模式下没有路由能用到。少一层依赖,少一处能报错的地方。
            print("[授权] 续费模式:业务路由未挂载,控制台只提供授权与购买。",
                  flush=True)
            return
        # ★ 预热自定义赛道的领域识别规则(2026-11-17):自定义赛道把识别词
        #   注册在 `domains` 的进程内表里,重启就没了。不预热的话,第一个
        #   访问页面的请求之前跑起来的采集/物料生成会认不出自定义赛道的词,
        #   素材被打成"未识别" → 那个赛道静默空转。
        from app.db.database import get_session_factory
        from app.services.tracks import load_tracks

        _db = get_session_factory()()
        try:
            load_tracks(_db)
        except Exception as exc:      # noqa: BLE001 - 预热失败不许挡住启动
            print(f"[warn] 赛道注册预热失败:{exc}", flush=True)
        finally:
            _db.close()
        if not st.web_password and st.web_host not in ("127.0.0.1", "localhost"):
            print("[warn] 控制台监听在非回环地址且未设 web_password —— "
                  "账号凭据可被同网段任意访问。", flush=True)

    return app


app = create_app()
