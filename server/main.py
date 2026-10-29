"""gzhzdfw 后端服务 (FastAPI)

    python -m server.main          # 启动, 默认 http://127.0.0.1:8787
    python -m server.main --dev    # 带热重载(开发后端时用)

前后端分离:
    - 所有业务接口在 /api/*, 返回 JSON
    - 前端构建产物在 web/dist, 由本服务托管(同源, 不需要处理跨域)
    - 开发前端时用 `npm run dev`(5173), Vite 会把 /api 代理到这里

上线的三个开关(都在 .env):
    API_HOST=0.0.0.0       对外监听
    API_PORT=8787
    API_TOKEN=<随机串>     设了之后所有 /api 请求都要 Authorization: Bearer ...
                          ★ 本机自用留空; 部署到公网**必须**设置, 否则等于把
                            公众号后台的写权限公开在互联网上。
"""
from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config.settings import settings
from core.log import setup as log_setup
from server.renew_scheduler import scheduler as renew_scheduler
from server.routers import (
    accounts,
    alerts,
    backup,
    candidates,
    decisions,
    mp,
    nurture,
    rewrite,
    system,
    tasks,
    team,
)
from server.routers import (
    jobs as jobs_router,
)
from server.routers import (
    license as license_router,
)

if getattr(sys, "frozen", False):
    # onefile 解包目录：web/dist 通过 --add-data 放在这里
    ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
else:
    ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "web" / "dist"

# 放行的路径: 健康检查与接口文档不需要 token
_OPEN_PATHS = ("/api/health", "/api/docs", "/api/openapi.json", "/api/redoc",
               "/api/auth/login", "/api/auth/status", "/api/team/bootstrap")

_NOT_BUILT = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>前端还没构建</title><style>
body{font:14px/1.7 -apple-system,'Microsoft YaHei',sans-serif;max-width:640px;margin:60px auto;
padding:0 24px;color:#1f2328}h1{font-size:18px;font-weight:500}
code{background:#f0f1f3;padding:2px 6px;border-radius:4px}p{color:#57606a}
</style></head><body>
<h1>后端已启动，前端还没构建</h1>
<p>在项目根目录执行：</p>
<p><code>cd frontend &amp;&amp; npm install &amp;&amp; npm run build</code></p>
<p>或者直接双击 <code>启动网站.bat</code>，它会自动装依赖并构建。</p>
<p>构建完成后刷新本页即可。接口文档在 <a href="/api/docs">/api/docs</a>。</p>
</body></html>"""


def create_app() -> FastAPI:
    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        # 桌面版通过 GZH_AUTO_RENEW=1 开启；CLI/测试默认关闭
        renew_scheduler.start()
        try:
            yield
        finally:
            renew_scheduler.stop()

    app = FastAPI(
        title="gzhzdfw API",
        version=system.VERSION,
        description="公众号选题二创流水线 —— 只投草稿, 永不群发",
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=_lifespan,
    )

    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        """鉴权：API_TOKEN 或团队会话令牌，二者满足其一即可。

        - 没设 API_TOKEN 且还没有团队账号 = 本机自用，全部放行；
        - 设了 API_TOKEN = 只认这个固定令牌（适合服务器部署）；
        - 有团队账号 = 必须登录，viewer 只读；
        - 登录/状态/健康检查/文档永远放行。
        """
        path = request.url.path
        if not path.startswith("/api") or path in _OPEN_PATHS:
            return await call_next(request)
        if request.method == "OPTIONS":
            return await call_next(request)

        from core import team

        token = ""
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()

        if settings.api_token and token and token == settings.api_token:
            return await call_next(request)

        user = team.user_by_token(token) if token else None
        if user:
            request.state.user = user
            if user.role == "viewer" and request.method not in ("GET", "HEAD") \
                    and path != "/api/auth/logout":
                return JSONResponse({"detail": "只读账号不能修改数据"}, status_code=403)
            return await call_next(request)

        if settings.api_token or team.count_users() > 0:
            detail = ("未授权：需要 Authorization: Bearer <API_TOKEN>"
                      if settings.api_token else "请先登录")
            return JSONResponse({"detail": detail}, status_code=401)
        return await call_next(request)

    for mod in (system, accounts, candidates, rewrite, decisions, nurture,
                tasks, jobs_router, mp, license_router, team, backup, alerts):
        app.include_router(mod.router, prefix="/api")

    _mount_frontend(app)
    return app


def _mount_frontend(app: FastAPI) -> None:
    assets = DIST / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str):
        if full_path.startswith("api/") or full_path in ("api",):
            return JSONResponse({"detail": "接口不存在"}, status_code=404)
        if not (DIST / "index.html").exists():
            return HTMLResponse(_NOT_BUILT)
        if full_path:
            target = (DIST / full_path).resolve()
            # 防目录穿越: 只允许读 dist 里面的文件
            if str(target).startswith(str(DIST.resolve())) and target.is_file():
                return FileResponse(target)
        return FileResponse(DIST / "index.html")


app = create_app()


def main() -> int:
    import uvicorn

    log_setup()
    dev = "--dev" in sys.argv
    host = "127.0.0.1" if dev else settings.api_host
    port = settings.api_port
    print(f"\n  后端: http://{host}:{port}   接口文档: /api/docs")
    print(f"  鉴权: {'已开启(Bearer)' if settings.api_token else '关闭(本机自用)'}")
    print(f"  前端: {'已构建 web/dist' if (DIST / 'index.html').exists() else '未构建, 先跑 npm run build'}\n")
    if getattr(sys, "frozen", False):
        # PyInstaller onefile 里入口脚本是 __main__，用字符串导入会找不到 server.main
        uvicorn.run(app, host=host, port=port, log_level="info")
    else:
        uvicorn.run("server.main:app", host=host, port=port, reload=dev, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
