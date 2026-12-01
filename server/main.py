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

import hmac
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config.settings import settings
from core.log import setup as log_setup
from server import cloud_license_scheduler
from server.generation_scheduler import scheduler as generation_scheduler
from server.merge_scheduler import scheduler as merge_scheduler
from server.nurture_publish_scheduler import scheduler as nurture_publish_scheduler
from server.publish_scheduler import scheduler as publish_scheduler
from server.renew_scheduler import scheduler as renew_scheduler
from server.routers import (
    accounts,
    alerts,
    backup,
    candidates,
    decisions,
    generation,
    llm,
    mp,
    nurture,
    publish,
    rewrite,
    switches,
    system,
    tasks,
    team,
)
from server.routers import (
    cloud_license as cloud_license_router,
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

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "testclient"}

#: 浏览器端安全头。预览页会在路由里覆盖成更严格的 sandbox CSP。
_CSP = (
    "default-src 'self'; script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https: http:; media-src 'self' data: https: http:; "
    "font-src 'self' data:; connect-src 'self'; "
    "frame-ancestors 'self'; object-src 'none'; base-uri 'self'; form-action 'self'"
)


def _is_local_host(host: str) -> bool:
    return (host or "").strip().lower() in _LOOPBACK_HOSTS


def _assert_safe_binding() -> None:
    """对外监听时禁止“零鉴权”裸奔。

    ★ 本机自用（127.0.0.1）没有 token 是设计允许的；
      一旦 API_HOST=0.0.0.0 又没有 API_TOKEN/团队账号，等于把公众号后台
      写权限公开到互联网。这里直接拒绝启动，避免部署时忘记配。
    """
    if _is_local_host(settings.api_host) or settings.allow_insecure_public:
        return
    try:
        from core import team

        has_users = team.count_users() > 0
    except Exception:  # noqa: BLE001 - 库还没迁移时按无账号处理
        has_users = False
    if not settings.api_token and not has_users:
        raise RuntimeError(
            "拒绝启动：API_HOST 对外监听，但没有 API_TOKEN，也没有团队账号。"
            "公网部署必须设置 API_TOKEN（或先创建管理员）；"
            "确需无鉴权调试请显式设置 ALLOW_INSECURE_PUBLIC=1。"
        )


def create_app() -> FastAPI:
    _assert_safe_binding()

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        # 桌面版通过 GZH_AUTO_RENEW=1 开启；CLI/测试默认关闭
        renew_scheduler.start()
        cloud_license_scheduler.scheduler.start()
        # 定时发表：WX_ALLOW_FREEPUBLISH=0 时 start() 直接返回，线程不存在
        publish_scheduler.start()
        # 每日合并：PUBLISH_AUTO_MERGE=0（默认）或 WX_ALLOW_FREEPUBLISH=0 时不启动
        merge_scheduler.start()
        # 养号稿每日单发：NURTURE_PUBLISH_ENABLED=0 或 WX_ALLOW_FREEPUBLISH=0 时不启动
        nurture_publish_scheduler.start()
        # 每日出稿：GENERATION_AUTO=0 时不启动（安装版由 Electron 设 1）
        generation_scheduler.start()
        try:
            yield
        finally:
            generation_scheduler.stop()
            nurture_publish_scheduler.stop()
            merge_scheduler.stop()
            publish_scheduler.stop()
            cloud_license_scheduler.scheduler.stop()
            renew_scheduler.stop()

    docs_on = bool(settings.api_docs_enabled)
    if docs_on and not _is_local_host(settings.api_host):
        print("  ! 公网监听且 API_DOCS_ENABLED=1：接口文档对公网可见，"
              "生产建议设 0", file=sys.stderr)
    app = FastAPI(
        title="gzhzdfw API",
        version=system.VERSION,
        description=("公众号选题二创流水线 —— 默认只投草稿; "
                     "定时发表需显式开启 WX_ALLOW_FREEPUBLISH=1"),
        docs_url="/api/docs" if docs_on else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if docs_on else None,
        lifespan=_lifespan,
    )

    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    # ★ credentials=True 时不能让 "*" 混进来（浏览器会直接拒绝，且语义上等于开放）。
    if "*" in origins:
        origins = [o for o in origins if o != "*"]
        print("  ! CORS_ORIGINS 里的 * 已忽略：带凭证的跨域必须写具体来源", file=sys.stderr)
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    def _license_block(path: str, method: str):
        """强制卡密模式下，拦住真正值钱的动作（生成/发布/扫码接入）。

        客户端 gate 只是体验层；服务端 LLM 代理与 action_token 才是硬边界。
        """
        if not settings.license_enforce:
            return None
        if path.startswith(("/api/cloud/license", "/api/health",
                            "/api/auth/", "/api/team/bootstrap")):
            return None
        sensitive = (
            path.startswith("/api/rewrite")
            or path.startswith("/api/decisions/apply")
            or path.startswith("/api/mp/login")
            or path.startswith("/api/mp/import")
            or path.startswith("/api/mp/renew/switch")
            # ★ 用 startswith 而不是 == : 新增的 /api/nurture/push-backlog
            #   也会真的建草稿, 精确匹配会把它漏在卡密闸门外。
            or (path.startswith("/api/nurture") and method not in ("GET", "HEAD"))
            or (path.startswith("/api/tasks/")
                and (path.endswith("/push") or path.endswith("/push-all")))
            # ★ 出稿会真的调云端 LLM 烧 token（安装版每天 06:00 自动跑），
            #   POST /api/generation/run 必须和 rewrite 同级别卡密校验。
            or (path.startswith("/api/generation") and method not in ("GET", "HEAD"))
            # ★ 打开总闸/合并/群发 = 授权本机到点真的把内容发出去，
            #   安装版同样要有有效卡密才能改。
            or (path.startswith("/api/switches") and method not in ("GET", "HEAD"))
            # ★ 定时发表会真的把内容发出去，安装版必须和投放同级别卡密校验
            or path.startswith("/api/publish")
        )
        if not sensitive:
            return None
        try:
            from core import cloud_license

            st = cloud_license.status(refresh=False)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"detail": f"卡密检查失败: {exc}"}, status_code=403)
        if st.valid:
            return None
        return JSONResponse(
            {"detail": f"卡密未激活或已失效：{st.reason}"}, status_code=403)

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

        if settings.api_token and token and hmac.compare_digest(token, settings.api_token):
            blocked = _license_block(path, request.method)
            return blocked or await call_next(request)

        user = team.user_by_token(token) if token else None
        if user:
            request.state.user = user
            if user.role == "viewer" and request.method not in ("GET", "HEAD") \
                    and path != "/api/auth/logout":
                return JSONResponse({"detail": "只读账号不能修改数据"}, status_code=403)
            blocked = _license_block(path, request.method)
            return blocked or await call_next(request)

        if settings.api_token or team.count_users() > 0:
            detail = ("未授权：需要 Authorization: Bearer <API_TOKEN>"
                      if settings.api_token else "请先登录")
            return JSONResponse({"detail": detail}, status_code=401)
        blocked = _license_block(path, request.method)
        return blocked or await call_next(request)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        """统一安全头：防 MIME 嗅探、点击劫持、Referrer 泄露与内联脚本 XSS。"""
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.url.scheme == "https":
            resp.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        ctype = (resp.headers.get("content-type") or "").lower()
        if ctype.startswith("text/html"):
            # 预览接口会设置自己的 sandbox CSP，setdefault 不会覆盖它
            resp.headers.setdefault("Content-Security-Policy", _CSP)
        return resp

    for mod in (system, accounts, candidates, rewrite, decisions, nurture,
                tasks, jobs_router, mp, license_router, cloud_license_router,
                team, backup, alerts, llm, publish, generation, switches):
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
            # 防目录穿越: 只允许读 dist 里面的文件（用 relative_to 而不是
            # startswith，避免 dist2/ 这类同前缀兄弟目录绕过）。
            try:
                target.relative_to(DIST.resolve())
            except ValueError:
                return FileResponse(DIST / "index.html")
            if target.is_file():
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
