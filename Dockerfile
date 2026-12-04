# syntax=docker/dockerfile:1
#
# gzhzdfw / wanp 单镜像：前端 Vite 构建产物 + FastAPI 后端 + Playwright Chromium。
#
#   docker build -t wanp:latest .
#   docker run -d --name wanp \
#     -e API_TOKEN=<换成随机串> \
#     -p 8787:8787 -v wanp-data:/data wanp:latest
#
# ★ API_HOST=0.0.0.0 对外监听时，没有 API_TOKEN 也没有团队账号会拒绝启动
#   （server/main.py 的 _assert_safe_binding）。镜像**故意不内置 token**，
#   必须在 docker run 时注入；否则就是把公众号后台写权限公开到互联网。
# ★ 运行时基底用微软官方 Playwright Python 镜像：已带 Chromium(1228)、
#   系统运行库和中文字体，避免构建时从 CDN 拉浏览器（本机网络拉不动）。
# ★ 容器无桌面，扫码登录只能走 headless 二维码截图（/api/mp 登录接口出图）。
# ★ redian 数据源（候选池）默认指向本机 D:\code\redian，容器里不存在；需要时
#   挂载数据库并设 REDIAN_DB=/redian/platform.db（缺库只刷候选池为空，不崩）。

# ---------- 阶段 1：构建前端（vite build → web/dist） ----------
FROM node:20-bookworm-slim AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
# 本机拉 npm 官方源会超时，走 npmmirror 镜像，保证构建可重复
RUN npm config set registry https://registry.npmmirror.com \
 && npm ci --no-audit --no-fund
COPY frontend/ ./
# vite.config.ts 的 outDir 是 ../web/dist
RUN npm run build

# ---------- 阶段 2：运行时 ----------
FROM mcr.microsoft.com/playwright/python:v1.61.0-noble AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# 依赖解析走阿里云 PyPI 镜像（容器内直连 files.pythonhosted.org 会超时）
COPY requirements.txt ./
RUN pip install -q -i https://mirrors.aliyun.com/pypi/simple/ \
        -r requirements.txt "playwright==1.61.0"

# ★ 先建 /data 空目录再 COPY：构建上下文经 .dockerignore 排除了 data/、outputs/，
#   若让 COPY 凭空创建 /data，Docker 会固定其属主，运行后挂不了具名卷。
RUN mkdir -p /data
COPY . .
# 用阶段 1 的构建产物覆盖（源码树里 web/dist 被 gitignore，未必存在/未必最新）
COPY --from=frontend /build/web/dist ./web/dist

# TZ 生效需要系统时区数据（noble 基础镜像已带 tzdata），实机验证用 date 核对
RUN ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime || true

ENV GZH_HOME=/data \
    API_HOST=0.0.0.0 \
    API_PORT=8787 \
    API_DOCS_ENABLED=0 \
    WX_ALLOW_FREEPUBLISH=0 \
    PUBLISH_ALLOW_MASS=0 \
    PUBLISH_AUTO_MERGE=0 \
    NURTURE_PUBLISH_ENABLED=0 \
    LICENSE_ENFORCE=0 \
    GZH_AUTO_RENEW=0 \
    GENERATION_AUTO=0

VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/api/health', timeout=3)" || exit 1

CMD ["python", "-m", "server.main"]
