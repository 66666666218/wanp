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
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config.settings import settings
from core.log import setup as log_setup
from server.routers import (
    accounts,
    candidates,
    decisions,
    jobs as jobs_router,
    mp,
    nurture,
    rewrite,
    system,
    tasks,
)

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "web" / "dist"

# 放行的路径: 健康检查与接口文档不需要 token
_OPEN_PATHS = ("/api/health", "/api/docs", "/api/openapi.json", "/api/redoc")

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
    app = FastAPI(
        title="gzhzdfw API",
        version=system.VERSION,
        description="公众号选题二创流水线 —— 只投草稿, 永不群发",
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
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
        """可选 Bearer 鉴权。api_token 为空时完全放行(本机自用)。

        上线只要在 .env 里设 API_TOKEN 就生效, 不需要改代码。
        """
        path = request.url.path
        if settings.api_token and path.startswith("/api") and path not in _OPEN_PATHS:
            if request.headers.get("authorization", "") != f"Bearer {settings.api_token}":
                return JSONResponse({"detail": "未授权: 需要 Authorization: Bearer <API_TOKEN>"},
                                    status_code=401)
        return await call_next(request)

    for mod in (system, accounts, candidates, rewrite, decisions, nurture,
                tasks, jobs_router, mp):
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
    uvicorn.run("server.main:app", host=host, port=port, reload=dev, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
