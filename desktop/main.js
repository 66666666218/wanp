// 公众号二创工作台 · Electron 外壳
// 职责：启动/守护本地 FastAPI 后端，加载 web/dist，托盘/自启/更新。
const { app, BrowserWindow, Tray, Menu, nativeImage, shell, ipcMain, dialog, session } = require("electron");
const { spawn } = require("child_process");
const path = require("path");
const fs = require("fs");
const http = require("http");
const net = require("net");
const crypto = require("crypto");
const proxyBridge = require("./proxy-bridge");
const { createAutostart } = require("./autostart");

app.setName("gzhzdfw-desktop");

let HOME = "";
let LOG = "";
let win = null;
let tray = null;
let server = null;
let port = 8787;
let quitting = false;
let startHidden = false;   // 开机自启时只常驻托盘，不弹主窗口
let booted = false;        // boot() 走完（后端健康检查结束）才建窗，避免加载死地址
let pendingShow = false;   // 启动期间用户来唤窗口，等 boot 建窗后立刻显示

const isDev = !app.isPackaged || process.env.GZHZDFW_DEV === "1";
const iconPath = path.join(__dirname, "build", "icon.png");

// ---------------------------------------------------------------- 日志
// 安装版没有控制台：从终端启动后关掉终端，stdout 管道断开，
// 后端的 uvicorn access log 会继续打进来 → console.log 抛 EPIPE → 主进程崩溃弹框。
// 因此：①console 输出必须包 try/catch；②过滤轮询噪音；③按大小轮转。
const LOG_MAX_BYTES = 5 * 1024 * 1024;

// 前端 JobProvider 每 4 秒轮询一次 /api/jobs?limit=1，健康检查也高频，
// 这些成功响应进日志只会把文件撑大，没有排障价值（4xx/5xx 仍保留）。
const NOISE_RE = /"(GET|HEAD) \/api\/(jobs|health)[^"]*" [23]\d{2}/;

let logSize = -1; // 惰性初始化：避免每行都 statSync

function rotateLogIfNeeded(nextLen) {
  if (logSize < 0) {
    try { logSize = fs.statSync(LOG).size; } catch (_) { logSize = 0; }
  }
  if (logSize + nextLen < LOG_MAX_BYTES) return;
  try {
    fs.renameSync(LOG, `${LOG}.1`); // Windows 上 rename 会覆盖旧的 .1
    logSize = 0;
  } catch (_) { /* 文件不存在或占用中，下次再试 */ }
}

function log(msg) {
  const line = `[${new Date().toISOString()}] ${msg}\n`;
  // 噪音行只写内存（控制台），不落盘
  if (!NOISE_RE.test(msg)) {
    rotateLogIfNeeded(Buffer.byteLength(line));
    try {
      fs.appendFileSync(LOG, line);
      logSize += Buffer.byteLength(line);
    } catch (_) { /* ignore */ }
  }
  try { console.log(msg); } catch (_) { /* EPIPE: 控制台已关闭，忽略 */ }
}

function ensureHome() {
  fs.mkdirSync(HOME, { recursive: true });
  fs.mkdirSync(path.dirname(LOG), { recursive: true });
  // 数据根目录：开发时是项目目录，打包后是用户目录
  const home = dataHome();
  fs.mkdirSync(home, { recursive: true });
  const envFile = path.join(home, ".env");
  if (!fs.existsSync(envFile)) {
    // electron-builder 的 extraResources 会忽略点文件，所以打包时模板叫 env.example；
    // 开发目录里仍然用 .env.example。
    const candidates = isDev
      ? [path.join(__dirname, "..", ".env.example")]
      : [
          path.join(process.resourcesPath, "server", "env.example"),
          path.join(process.resourcesPath, "server", ".env.example"),
        ];
    const example = candidates.find((p) => fs.existsSync(p));
    if (example) {
      fs.copyFileSync(example, envFile);
      log("首次启动：已复制 " + example + " → " + envFile);
    }
  }
}

function dataHome() {
  // GZH_HOME 显式覆盖：本机自用安装版可指向仓库数据集，与 CLI/本机服务共用
  // 一个库（2026-11-30 起本机续期与出稿都在仓库库里跑）。发行给客户时该变量
  // 不设，仍回落到用户目录，互不影响。
  if (process.env.GZH_HOME) return process.env.GZH_HOME;
  // 开发时直接用项目目录（沿用现有 data/outputs）；打包后写用户目录
  return isDev ? path.join(__dirname, "..") : HOME;
}

// ---------------------------------------------------------------- 开机自启
// 具体实现见 autostart.js（按 exe 路径注册 Run 项 + --hidden 标志）。
const AUMID = isDev ? "com.gzhzdfw.desktop.dev" : "com.gzhzdfw.desktop";

const autostart = createAutostart({
  app,
  isDev,
  aumid: AUMID,
  log,
  // 都放 userData；开发用另一个文件名，避免调 dev 时把正式版的「已问过」置掉。
  // 不跟 dataHome() 走：开发时 dataHome() 是仓库根目录，不该往仓库里写状态文件。
  prefsFile: () => path.join(app.getPath("userData"),
    isDev ? "desktop-prefs.dev.json" : "desktop-prefs.json"),
});
const autoStartEnabled = () => autostart.enabled();
const setAutoStart = (on) => autostart.set(on);

function isPortFree(p) {
  return new Promise((resolve) => {
    const s = net.createServer();
    s.once("error", () => resolve(false));
    s.once("listening", () => s.close(() => resolve(true)));
    s.listen(p, "127.0.0.1");
  });
}

async function pickPort(start) {
  for (let p = start; p < start + 60; p += 1) {
    if (await isPortFree(p)) return p;
  }
  return start;
}

function serverSpec() {
  if (isDev) {
    return {
      cmd: process.env.GZHZDFW_PYTHON || "python",
      args: ["-m", "server.main"],
      cwd: path.join(__dirname, ".."),
    };
  }
  return {
    cmd: path.join(process.resourcesPath, "server", "gzhzdfw-server.exe"),
    args: [],
    cwd: dataHome(),
  };
}

// 读用户 .env(仅开发模式用于放行 LLM_VIA_LICENSE_SERVER; 发行版不读)。
// 收费统一云端后, 发行版一律强制走云端代理, 不再尊重 .env 里的 LLM_VIA_LICENSE_SERVER。
function readDotEnv(p) {
  const out = {};
  try {
    for (const line of fs.readFileSync(p, "utf8").split(/\r?\n/)) {
      const m = line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/);
      if (m) out[m[1]] = m[2].trim().replace(/^["']|["']$/g, "");
    }
  } catch (_) { /* 无 .env 或读不了 → 全部走默认 */ }
  return out;
}

function verifyServerIntegrity(exe) {
  // 安装版启动前校验后端 exe 的 SHA256（构建时写入 build/integrity.json）。
  // 这不是绝对防破解（主程序仍可被 patch），但能挡住"只替换 server.exe"
  // 这种最常见的二次打包方式，且不影响自动更新（新包 hash 随包更新）。
  try {
    const metaPath = path.join(__dirname, "build", "integrity.json");
    const meta = JSON.parse(
      fs.readFileSync(metaPath, "utf8").replace(/^﻿/, ""));
    const want = String(meta.server_sha256 || "").toLowerCase();
    if (!want) throw new Error("完整性清单缺少 server_sha256");
    const got = crypto.createHash("sha256").update(fs.readFileSync(exe)).digest("hex");
    if (got !== want) {
      log(`后端完整性校验失败: want=${want} got=${got}`);
      dialog.showErrorBox("程序完整性校验失败",
        "后端文件被修改或损坏，已停止启动。\n请从官网重新下载安装包。");
      quitting = true;
      app.quit();
      return false;
    }
    return true;
  } catch (e) {
    log("完整性校验异常: " + e);
    dialog.showErrorBox("程序完整性校验失败", String(e));
    quitting = true;
    app.quit();
    return false;
  }
}

// 启动后端前必须剥掉**继承来的**代理环境变量（2026-11-24 事故）。
// 本机装的是 Claude Code Haha，它会给自己的子进程注入
//   HTTP_PROXY/HTTPS_PROXY/ALL_PROXY=http://127.0.0.1:<临时端口>
// （asar 里 electron/services/systemProxyBridge.ts：桥用 listen(0) 随机端口，
//  客户端退出端口就关）。桌面端从这类终端启动 → `{...process.env}` 原样继承
// → requests 用环境代理覆盖 session.proxies → 13 个号续期全部
//   `ProxyError 127.0.0.1:22787 积极拒绝`（08:48 最后成功、19:48 首现）。
// 账号出口只能由 mp_accounts.proxy 决定（多号固定 IP 是硬需求），
// 用户若要给整个后端指定代理，请显式设 MP_PROXY（settings.mp_proxy），
// 而不是靠终端里的临时变量。
const PROXY_ENV_KEYS = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                        "http_proxy", "https_proxy", "all_proxy"];

function stripInheritedProxy(env) {
  const out = { ...env };
  const dropped = [];
  // 只认本机的 loopback 代理才算"临时桥"：远端企业代理可能是用户真实需要，
  // 贸然剥掉会让本来能上网的机器直接断网。
  for (const k of PROXY_ENV_KEYS) {
    const v = String(out[k] || "").toLowerCase();
    if (!v) continue;
    if (/\/\/(127\.0\.0\.1|localhost|\[::1\]):\d+/.test(v)) {
      dropped.push(`${k}=${out[k]}`);
      delete out[k];
    }
  }
  if (dropped.length) log(`已剥离继承的本地代理环境变量: ${dropped.join(", ")}`);
  return out;
}

function startServer() {
  const { cmd, args, cwd } = serverSpec();
  if (!isDev && !verifyServerIntegrity(cmd)) return;
  const env = stripInheritedProxy({
    ...process.env,
    GZH_HOME: dataHome(),
    API_HOST: "127.0.0.1",
    API_PORT: String(port),
    PYTHONIOENCODING: "utf-8",
    // 安装版默认开启进程内自动续期；开发模式保持关闭，避免动开发库
    GZH_AUTO_RENEW: process.env.GZH_AUTO_RENEW || (isDev ? "0" : "1"),
    GZH_RENEW_INTERVAL_MIN: process.env.GZH_RENEW_INTERVAL_MIN || "60",
    // 安装版默认开启进程内每日出稿（06:00 按方案洗稿并投草稿），这样客户端
    // 不装 Windows 计划任务、不依赖 CLI 也能闭环；开发模式显式关掉，避免动仓库库。
    GENERATION_AUTO: process.env.GENERATION_AUTO || (isDev ? "0" : "1"),
    // 安装版强制云端卡密 + 走云端 LLM 代理；开发默认关闭，方便本机调试
    LICENSE_ENFORCE: process.env.LICENSE_ENFORCE || (isDev ? "0" : "1"),
    // 出稿引擎: 发行版一律云端代理(收费统一, 用户不持上游 Key)，不再读 .env
    // 里用户可能写入的 LLM_VIA_LICENSE_SERVER=0 —— 否则用户能绕开我们的 Key。
    // 开发模式仍可自配 Key 调试。授权/候选池/打分本来就是云端，不受影响。
    LLM_VIA_LICENSE_SERVER: isDev
      ? (process.env.LLM_VIA_LICENSE_SERVER
         || readDotEnv(path.join(dataHome(), ".env")).LLM_VIA_LICENSE_SERVER
         || "0")
      : "1",
    DECIDE_VIA_LICENSE_SERVER: process.env.DECIDE_VIA_LICENSE_SERVER || (isDev ? "0" : "1"),
    CLOUD_CANDIDATES: process.env.CLOUD_CANDIDATES || (isDev ? "0" : "1"),
    LICENSE_SERVER_URL: process.env.LICENSE_SERVER_URL || "https://wanp.tian1she.xyz",
    LICENSE_PRODUCT: process.env.LICENSE_PRODUCT || "gzhzdfw",
  });
  const pw = path.join(process.resourcesPath || "", "ms-playwright");
  if (!isDev && fs.existsSync(pw)) env.PLAYWRIGHT_BROWSERS_PATH = pw;

  log(`启动后端: ${cmd} ${args.join(" ")} (cwd=${cwd}, port=${port})`);
  server = spawn(cmd, args, {
    cwd,
    env,
    windowsHide: true,
    stdio: ["ignore", "pipe", "pipe"],
  });
  server.stdout.on("data", (d) => log("out: " + String(d).trim()));
  server.stderr.on("data", (d) => log("err: " + String(d).trim()));
  server.on("exit", (code, signal) => {
    log(`后端退出 code=${code} signal=${signal}`);
    server = null;
    if (!quitting) {
      setTimeout(() => {
        try {
          startServer();
          waitHealth().then(() => { if (win) win.reload(); }).catch((e) => log("重启等待失败: " + e));
        } catch (e) { log("重启失败: " + e); }
      }, 1500);
    }
  });
}

function waitHealth(timeoutMs = 90000) {
  return new Promise((resolve, reject) => {
    const started = Date.now();
    const tick = () => {
      const req = http.get(`http://127.0.0.1:${port}/api/health`, (res) => {
        res.resume();
        if (res.statusCode === 200) resolve();
        else retry();
      });
      req.on("error", retry);
    };
    const retry = () => {
      if (Date.now() - started > timeoutMs) reject(new Error("后端启动超时"));
      else setTimeout(tick, 500);
    };
    tick();
  });
}

function showWin() {
  if (!booted) {
    // 后端还没起来：别在这时建窗（会 load 一个还连不上的 127.0.0.1），
    // 记下来，boot() 建窗时直接显示。
    pendingShow = true;
    if (tray && !tray.isDestroyed()) {
      try {
        tray.displayBalloon({
          title: "正在启动",
          content: "后端正在启动，稍后会自动打开主界面。",
        });
      } catch (_) { /* 气泡失败不影响 */ }
    }
    return;
  }
  if (!win || win.isDestroyed()) {
    // 隐藏自启期间用户双击图标 / 第二实例唤出：这里必须无条件显示
    createWindow(true);
  } else {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
    maybeAskAutoStart();
  }
}

// 首次启动时问一次是否开机自启。只在窗口真正显示时问：
// --hidden 的无人值守启动不打扰用户，等他下次自己打开时再问。
function maybeAskAutoStart() {
  if (!autostart.shouldAsk()) return;
  const r = dialog.showMessageBoxSync(win || undefined, {
    type: "question",
    title: "开机自动启动",
    message: "是否让「公众号二创工作台」开机自动启动？",
    detail:
      "开启后会在后台托盘运行（不弹窗口），自动为公众号续期，避免忘记启动导致掉线。\n"
      + "随时可在托盘菜单「开机自动启动」里关闭。",
    buttons: ["保持开启（推荐）", "暂不开启"],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  });
  // 先落选择再记「已问过」：万一中途进程被杀，最多再问一次，不会永远不问
  setAutoStart(r === 0);
  autostart.markAsked();
  rebuildTrayMenu();
}

function isLocalUrl(u) {
  try {
    const x = new URL(u);
    return x.protocol === "http:" && x.hostname === "127.0.0.1" && String(x.port) === String(port);
  } catch (_) {
    return false;
  }
}

function openExternalSafe(u) {
  try {
    const x = new URL(u);
    // 只允许交给系统浏览器打开 http/https，阻止 file://、自定义协议等
    if (x.protocol === "http:" || x.protocol === "https:") shell.openExternal(u);
  } catch (_) { /* ignore */ }
}

// ---------------------------------------------------------------- 公众号后台窗口
// 「进后台发帖」：主进程从本地后端取解码后的 cookie，注入独立 partition，
// 打开 mp.weixin.qq.com。cookie 只经过主进程，不暴露给渲染层。
const MP_WINDOWS = new Map();       // accountId -> BrowserWindow
const PROXY_AUTH = new Map();       // host:port -> { username, password }

function parseProxyUrl(raw) {
  const text = String(raw || "").trim();
  if (!text) return null;
  try {
    const u = new URL(text);
    const scheme = u.protocol.replace(":", "").toLowerCase().replace("socks5h", "socks5");
    if (!["socks5", "socks4", "http", "https"].includes(scheme)) return null;
    return {
      scheme,
      host: u.hostname,
      port: u.port || (scheme.startsWith("socks") ? "1080" : "8080"),
      username: decodeURIComponent(u.username || ""),
      password: decodeURIComponent(u.password || ""),
    };
  } catch (_) {
    return null;
  }
}

function fetchWebSession(accountId) {
  const apiToken = process.env.API_TOKEN
    || readDotEnv(path.join(dataHome(), ".env")).API_TOKEN || "";
  const headers = apiToken ? { Authorization: `Bearer ${apiToken}` } : {};
  return new Promise((resolve, reject) => {
    const req = http.get(
      `http://127.0.0.1:${port}/api/mp/accounts/${accountId}/web-session`,
      { headers },
      (res) => {
        let data = "";
        res.on("data", (c) => { data += c; });
        res.on("end", () => {
          if (res.statusCode !== 200) {
            return reject(new Error(`获取登录态失败 HTTP ${res.statusCode}: ${data.slice(0, 200)}`));
          }
          try { resolve(JSON.parse(data)); } catch (e) { reject(e); }
        });
      });
    req.on("error", reject);
    req.setTimeout(15000, () => req.destroy(new Error("获取登录态超时")));
  });
}

async function openMpEditor(accountId) {
  const id = Number(accountId);
  if (!Number.isFinite(id) || id <= 0) throw new Error("账号 id 无效");
  const s = await fetchWebSession(id);

  const ses = session.fromPartition(`persist:mp-${id}`);
  if (s.ua) ses.setUserAgent(s.ua);
  const proxy = parseProxyUrl(s.proxy);
  if (proxy) {
    // 🔴 Chromium 不支持 SOCKS5 用户名密码认证：直接 setProxy 一个带认证的
    //    socks5 上游必然 ERR_SOCKS_CONNECTION_FAILED（app.on("login") 对 socks 不触发）。
    //    所以走本地免认证桥接，由桥去补认证。
    let rules = `${proxy.scheme}://${proxy.host}:${proxy.port}`;
    if (proxy.scheme === "socks5" && (proxy.username || proxy.password)) {
      try {
        const localPort = await proxyBridge.ensureBridge(proxy);
        rules = `socks5://127.0.0.1:${localPort}`;
        log(`号 ${id} 代理走本地桥 127.0.0.1:${localPort} → ${proxy.host}:${proxy.port}`);
      } catch (e) {
        log(`号 ${id} 本地代理桥启动失败, 回退直连: ${e.message || e}`);
        rules = "";
      }
    }
    if (rules) {
      // HTTP/HTTPS 代理的认证仍走 app.on("login")
      PROXY_AUTH.set(`${proxy.host}:${proxy.port}`, {
        username: proxy.username, password: proxy.password,
      });
      await ses.setProxy({ proxyRules: rules, proxyBypassRules: "<-loopback>" });
    } else {
      await ses.setProxy({ mode: "direct" });
    }
  } else {
    await ses.setProxy({ mode: "direct" });
  }

  // 先清掉该号上次残留的 cookie，避免旧会话顶掉新凭证
  try { await ses.clearStorageData({ storages: ["cookies"] }); } catch (_) { /* ignore */ }
  await Promise.all(Object.entries(s.cookies || {}).map(([name, value]) =>
    ses.cookies.set({
      url: "https://mp.weixin.qq.com/",
      name, value,
      domain: ".mp.weixin.qq.com",
      path: "/",
      secure: true,
    }).catch(() => { /* 个别 cookie 服务端拒收不影响整体 */ })
  ));

  const url = s.home_url || "https://mp.weixin.qq.com/";
  const old = MP_WINDOWS.get(id);
  if (old && !old.isDestroyed()) {
    old.show();
    old.focus();
    await old.loadURL(url);
    return { ok: true, reused: true };
  }

  const w = new BrowserWindow({
    width: 1280,
    height: 900,
    parent: win || undefined,
    title: `${s.label || "公众号"} · 后台发帖`,
    backgroundColor: "#ffffff",
    webPreferences: {
      session: ses,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webviewTag: false,
    },
  });
  w.setMenuBarVisibility(false);
  MP_WINDOWS.set(id, w);
  w.on("closed", () => MP_WINDOWS.delete(id));
  w.webContents.setWindowOpenHandler(({ url: target }) => {
    if (/^https:\/\/mp\.weixin\.qq\.com\//.test(target)) return { action: "allow" };
    openExternalSafe(target);
    return { action: "deny" };
  });
  w.webContents.on("will-navigate", (e, target) => {
    if (!/^https:\/\/mp\.weixin\.qq\.com\//.test(target)) {
      e.preventDefault();
      openExternalSafe(target);
    }
  });
  try {
    await w.loadURL(url);
  } catch (e) {
    log(`公众号后台加载失败: ${e}`);
    return { ok: false, error: `后台页面加载失败：${e.message || e}` };
  }
  return { ok: true };
}

// 代理需要认证时由 Chromium 触发 login 事件（号续代理都带用户名/密码）
app.on("login", (event, _wc, _details, authInfo, callback) => {
  if (!authInfo || !authInfo.isProxy) return;
  const cred = PROXY_AUTH.get(`${authInfo.host}:${authInfo.port}`)
    || PROXY_AUTH.get(authInfo.host);
  if (cred) {
    event.preventDefault();
    callback(cred.username, cred.password);
  }
});


function createWindow(showOnReady = true) {
  // 幂等：启动早期（waitHealth 的 90 秒窗口内）用户双击图标会走 showWin()，
  // boot() 之后也会调一次，两边都不能把窗口建两遍。
  if (win && !win.isDestroyed()) {
    if (showOnReady) {
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
    }
    return win;
  }
  win = new BrowserWindow({
    width: 1360,
    height: 900,
    minWidth: 1080,
    minHeight: 680,
    show: false,
    backgroundColor: "#f6f7f9",
    icon: iconPath,
    title: "公众号二创工作台",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      allowRunningInsecureContent: false,
      nodeIntegrationInWorker: false,
      nodeIntegrationInSubFrames: false,
      webviewTag: false,
      navigateOnDragDrop: false,
      spellcheck: false,
      devTools: isDev,
      // 自启后窗口一直隐藏，节流会让前端 4 秒轮询/健康检查降频
      backgroundThrottling: false,
    },
  });
  win.loadURL(`http://127.0.0.1:${port}/`);
  win.once("ready-to-show", () => {
    // 隐藏启动时 ready-to-show 仍会触发（paintWhenInitiallyHidden 默认 true），
    // 只是不 show —— 前端照常加载，后端照常跑续期。
    if (showOnReady) {
      win.show();
      maybeAskAutoStart();
    }
  });
  win.on("close", (e) => {
    if (!quitting) {
      e.preventDefault();
      win.hide();
    }
  });
  win.webContents.setWindowOpenHandler(({ url }) => {
    openExternalSafe(url);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (e, url) => {
    if (!isLocalUrl(url)) {
      e.preventDefault();
      openExternalSafe(url);
    }
  });
  win.webContents.on("will-attach-webview", (e) => e.preventDefault());
  win.webContents.session.setPermissionRequestHandler((_wc, _permission, cb) => cb(false));
}

function stopServer() {
  if (!server) return;
  const pid = server.pid;
  server = null;
  try {
    if (process.platform === "win32") {
      spawn("taskkill", ["/pid", String(pid), "/T", "/F"], { windowsHide: true });
    } else {
      process.kill(pid);
    }
  } catch (e) { log("停止后端失败: " + e); }
}

async function restartServer() {
  stopServer();
  await new Promise((r) => setTimeout(r, 800));
  startServer();
  try {
    await waitHealth();
    if (win) win.reload();
  } catch (e) {
    log("重启后端超时: " + e);
  }
}

function rebuildTrayMenu() {
  if (!tray || tray.isDestroyed()) return;
  const menu = Menu.buildFromTemplate([
    { label: "打开主界面", click: showWin },
    { type: "separator" },
    { label: "重启后端", click: () => restartServer() },
    { label: "打开数据目录", click: () => shell.openPath(dataHome()) },
    { label: "打开日志", click: () => shell.openPath(path.dirname(LOG)) },
    { type: "separator" },
    {
      label: "开机自动启动（后台续期）",
      type: "checkbox",
      checked: autoStartEnabled(),
      click: (item) => {
        setAutoStart(item.checked);
        rebuildTrayMenu(); // 注册表被拒/被任务管理器禁用时勾选态要回读纠正
      },
    },
    { type: "separator" },
    {
      label: "退出",
      click: () => { quitting = true; app.quit(); },
    },
  ]);
  tray.setToolTip("公众号二创工作台 · 默认只投草稿");
  tray.setContextMenu(menu);
}

function createTray() {
  if (tray && !tray.isDestroyed()) {
    rebuildTrayMenu();
    return;
  }
  try {
    tray = new Tray(nativeImage.createFromPath(iconPath));
  } catch (e) {
    log("托盘图标失败: " + e);
    return;
  }
  // 监听器只在创建托盘时注册一次（之前写在 rebuild 里，每重建一次叠加一个）
  tray.on("double-click", showWin);
  rebuildTrayMenu();
}

function setupUpdater() {
  if (!app.isPackaged) return;
  const url = process.env.GZHZDFW_UPDATE_URL || "https://wanp.tian1she.xyz/updates";
  try {
    const { autoUpdater } = require("electron-updater");
    autoUpdater.setFeedURL({ provider: "generic", url });
    autoUpdater.on("error", (e) => log("更新失败: " + e));
    autoUpdater.checkForUpdatesAndNotify().catch((e) => log("检查更新失败: " + e));
  } catch (e) {
    log("更新模块不可用: " + e);
  }
}

// 后端起不来时不能弹阻塞式原生框：开机自启是无人值守场景，没人点它，
// 而 showErrorBox 是同步的，会把 server.on("exit") 的重启定时器一起卡死。
function reportServerFailure(msg) {
  log("后端启动失败: " + msg);
  const text = `${msg}\n\n日志：${LOG}\n可尝试托盘菜单「重启后端」。`;
  try {
    if (tray && !tray.isDestroyed()) {
      tray.displayBalloon({ iconType: "error", title: "后端启动失败", content: text });
      return;
    }
  } catch (e) {
    log("托盘气泡失败: " + e);
  }
  dialog.showErrorBox("后端启动失败", text);
}

async function boot() {
  startHidden = process.argv.includes("--hidden");
  HOME = app.getPath("userData");
  LOG = path.join(HOME, "logs", "desktop.log");
  ensureHome();
  log(`桌面端启动 dev=${isDev} home=${HOME} hidden=${startHidden}`);
  port = await pickPort(Number(process.env.GZHZDFW_PORT || 8787));
  startServer();
  // 托盘先就位：后端慢/挂掉时能弹气泡，waitHealth 的等待期内也能响应双击。
  // 托盘菜单第一次显示前先迁移旧版自启项，勾选态才准确。
  autostart.migrateLegacy();
  createTray();
  try {
    await waitHealth();
  } catch (e) {
    reportServerFailure(String(e));
  }
  booted = true;
  const showWinNow = !startHidden || pendingShow;
  pendingShow = false;
  createWindow(showWinNow);
  setupUpdater();
}

ipcMain.handle("open-data-dir", () => shell.openPath(dataHome()));
ipcMain.handle("open-logs", () => shell.openPath(path.dirname(LOG)));
ipcMain.handle("open-mp-editor", async (_e, accountId) => {
  try {
    return await openMpEditor(accountId);
  } catch (e) {
    log(`打开公众号后台失败: ${e}`);
    return { ok: false, error: String(e.message || e) };
  }
});

// 显式 AUMID：开机自启项名（我们另外显式传了 name）、托盘气泡、任务栏分组都靠它。
// signAndEditExecutable:false 让 exe 资源仍是 Electron 默认信息，不显式设置会
// 回落到 electron.app.Electron，和别的 Electron 应用撞名。
try {
  app.setAppUserModelId(AUMID);
} catch (e) {
  log("设置 AUMID 失败: " + e);
}

const got = app.requestSingleInstanceLock();
if (!got) {
  app.quit();
} else {
  // 回调签名是 (event, argv, workingDirectory)：显式包一层，避免把 argv 传给 showWin
  app.on("second-instance", () => showWin());
  app.whenReady().then(boot).catch((e) => {
    dialog.showErrorBox("启动失败", String(e));
    app.quit();
  });
}

app.on("window-all-closed", () => {
  // 托盘应用：不退出
});

app.on("web-contents-created", (_e, contents) => {
  // 任何子页面也不允许开新窗口/挂 webview
  contents.setWindowOpenHandler(({ url }) => {
    openExternalSafe(url);
    return { action: "deny" };
  });
  contents.on("will-attach-webview", (e) => e.preventDefault());
});

app.on("before-quit", () => {
  quitting = true;
  stopServer();
  try { proxyBridge.closeAll(); } catch (_) { /* ignore */ }
});

// ---------------------------------------------------------------- 进程级兜底
// stdout/stderr 管道断开（关掉启动终端）时 Node 会异步 emit EPIPE；
// 不监听的话同样会弹「A JavaScript error occurred in the main process」。
process.stdout.on("error", (e) => { if (e && e.code !== "EPIPE") log("stdout 错误: " + e); });
process.stderr.on("error", (e) => { if (e && e.code !== "EPIPE") log("stderr 错误: " + e); });

// 最后一道兜底：托盘应用不该因为未捕获异常整个崩掉。
process.on("uncaughtException", (e) => {
  if (e && e.code === "EPIPE") return;
  log("未捕获异常: " + (e && e.stack ? e.stack : e));
});
process.on("unhandledRejection", (e) => {
  log("未处理的 Promise 拒绝: " + (e && e.stack ? e.stack : e));
});
