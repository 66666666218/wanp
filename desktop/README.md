# 公众号二创工作台 · 桌面端

Electron 外壳 + 本地 FastAPI 后端 + React 前端，打包成 Windows 安装包。

## 开发运行

```bash
cd desktop
npm install
npm start          # 会用系统 python 启动 ../server/main.py
```

开发模式数据仍在项目目录（`../data`、`../outputs`），和生产安装版隔离。

## 构建安装包

前置：

- Node.js 20+
- Python 3.11+（项目已有依赖）
- `python -m PyInstaller`（已安装）
- `python -m playwright install chromium`（扫码登录/续期需要）

```powershell
cd desktop
powershell -ExecutionPolicy Bypass -File .\build-server.ps1
```

流程：

1. `frontend → web/dist`
2. `server/main.py → desktop/dist-server/gzhzdfw-server.exe`（PyInstaller onefile，内含 web/dist）
3. 复制 `%LOCALAPPDATA%\ms-playwright` 中**当前 playwright 版本**的 chromium/ffmpeg → `dist-server/ms-playwright`
4. electron-builder → `desktop/release/gzhzdfw-2.0.0-setup.exe`

> `electron-builder.yml` 设了 `win.signAndEditExecutable: false`：本机未开 Windows
> 开发者模式时，`winCodeSign` 包里的 dylib 符号链接解压会报权限错误。需要签名/写 exe
> 元数据时，在开启开发者模式或管理员机器上改回 `true`。

## 安装后的数据

- 程序：安装目录（默认 `%LOCALAPPDATA%\Programs\gzhzdfw-desktop`）
- 数据：`%APPDATA%\gzhzdfw-desktop\`
  - `data/gzhzdfw.db`、`data/memory.db`
  - `outputs/`
  - `.env`（首次启动从安装包里的 `server/env.example` 复制，需填 API Key/Token）
  - `logs/desktop.log`
- 托盘：打开主界面 / 重启后端 / 打开数据目录 / 打开日志 / 开机自启 / 退出
- 单实例：重复启动会唤起已有窗口
- 自动续期：安装版默认 `GZH_AUTO_RENEW=1`，后端进程内每 60 分钟逐号检查；
  可在「账号续期」页看下次执行时间并手动「立即检查」

## 自动更新（可选）

设置环境变量 `GZHZDFW_UPDATE_URL` 指向一个 generic 更新目录（含 `latest.yml` + 安装包），
启动时会 `electron-updater` 检查。未设置则完全离线。

## 安全/边界

- 只建草稿，永不群发/发布；
- Cookie/Token 加密落库，日志脱敏；
- 代理 URL 在 CLI/UI 中掩码显示；
- 安装包不包含开发机的 `.env`（只带 `env.example`）。

## 目录

```
desktop/
├── main.js               Electron 主进程（启动/守护后端、托盘、自启、更新）
├── preload.js            contextBridge 暴露桌面能力
├── build/icon.png|ico    托盘/安装包图标
├── electron-builder.yml  NSIS 配置
├── build-server.ps1      一键构建
└── dist-server/          构建产物（忽略）
```
