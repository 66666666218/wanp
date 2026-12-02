# 运营台 / 安装包 / 打包（细节层）

> MEMORY.md 的延伸。只在改界面、改打包、换机器时才需要读这一份。
> 日常排障、发帖、计划任务看 MEMORY.md。

## 本地运营台

- 形态：**桌面窗口程序**（pywebview + 系统 Edge WebView2），底层只绑 `127.0.0.1`。
  `python -m qqdrive.webui`（默认开窗）/`--browser`/`--no-browser`；`tools/build_app.py` → `dist/QQ频道运营台.exe`
  （onefile `--windowed`，**关窗口=退出**，3.2 秒退干净、端口释放）。
- 🚨 `--windowed` 没控制台：`sys.stdout`/`stderr` 可能是 `None`，也可能是**写不进去的占位对象**，两者都让 `print()` 抛异常，
  且从采集/发帖线程里抛 ⇒ 表现为"跑到一半突然停了"，比崩溃难查。`_setup_stdio()` 冻结后一律 `Tee`：
  能写控制台就写，**必定**落 `data/ui.log`（>8 MB 轮转 `ui1.log`）。
- 🚨 `target="_blank"` 在 WebView2 里**不会弹**（打赏码、QQ 授权链接点了没反应）⇒ 前端接住 → `pywebview.api.open_external`
  → 系统默认浏览器；**只放行 http/https**（这接口页面能直接调）。
- 打包必带：`--windowed`、`--icon assets/app.ico`、`--hidden-import webview.platforms.winforms`、
  `--collect-all clr_loader`（.NET 运行时动态找 `ClrLoader.dll`，静态分析抓不到；漏了症状是开窗那一瞬间报错）
  + 网盘那五个 `--collect-all` ⇒ **34 MB**。
- 降级不崩：没 pywebview / 没 WebView2 → 说清原因 → 退回系统浏览器。启动失败改弹 `MessageBoxW`（窗口模式 `input()` 没人看得见）。
- 窗口用户数据在 `data/webview/EBWebView`（存在即证明 WebView2 真跑起来了）；删了会重建。
- ⚠️ 验证"窗口真的渲染了"不能靠肉眼：让页面里的 JS 回打 `/__alive` 再断言。验证"关窗口退出"用
  `(Get-Process).CloseMainWindow()`（真实 WM_CLOSE），别用 taskkill。
- **数据根 = exe 所在目录**（`sys.executable` 父目录），`main()` 先 `os.chdir` 再 `load_config()`（`DB_PATH`/`DAILY_REPORT_DIR` 是相对路径）。onefile 的 `__file__` 在 `%TEMP%` 解包目录，拿它当根会丢数据。
- ⚠️ 打包后不许裸 `print` 带 emoji（GBK `UnicodeEncodeError` 在 `main()` 里 ⇒ **服务没起就退出**，双击只见窗口一闪）。统一 `server._say()`。
- ⚠️ `write_report()` 按天单文件 ⇒ 手动补跑**必须**写 `data/daily/manual/`（已踩，09:00 被冲掉）。`latest_report()` 支持 `auto:`/`manual:` 前缀。
- ⚠️ 日志增量读要在**字节**层 `rfind(b"\n")` 切整行（按字符算在 CRLF/UTF-8 下错位，"隔几行掉一句"）。
- ⚠️ `rounds()` 必须按 `=== [阶段] ===` 切：采集阶段 `✅ 频道名: 新帖 N` 与发帖成功同形，只看 ✅ 会把 9 数成 18。
- CSRF：只绑 `127.0.0.1`；写接口要 `X-QQ-Token` + Origin/Referer 校验；token 对外只出 sha8。
  静态资源用 `os.path.basename` 压掉 `../`，穿越返 404（放跑一个就是 `.env` 被读走）。
- 页脚「作者 zhou031208n（微信/QQ 同号）+ 打赏码」`static/reward.jpg`：原图整屏截图缩到 124px 时码只剩 ~50px **手机扫不动**，
  已裁 677×739、显示 155px 才可扫。
- **加号**：CLI 契约 `login --json` 已登录会拒绝（**必须带 `--yes`**）；`data.qr_code` 是**裸 base64**、`expires_in_s=599`；
  `poll-token` 阻塞最长 10 分钟；stdout 夹日志行 ⇒ 解析要**从最后一行能解析的 JSON 取**。
  ⚠️ 实现必须放 `src/`（**exe 里没有 `tools/`**）；号池坏了抛 `AccountsFileError`（不是 `SystemExit`，那会弄死服务端线程）；
  取消/成功后**要把二维码撤掉**。
- 回归：`tools/ui_test.py <url>`（49 项）、`ui_test2.py <url>`（11 项）。"无令牌写请求"那条的 403 是**故意**的。
  ⚠️ 只能跑一次的断言真踩过三次：残留扫码会话（先 `#loginCancel` 再等 `#loginGo`）、拿"跑前就成立"的条件当同步点、
  `ok = wait_for(...)` 遮蔽全局计数。
  ⚠️ 端口被上一次的旧实例占着时服务会**自动退到下一个端口**，测试却还打老端口 ⇒ 先看启动日志里打印的 URL。

## 帖子里的「加群」引流

- 词序：指路语 / 分享链 / `👥 引流行` / 简介。三处都接（`rollout()` / `cli publish` / `daily`），不配时正文**逐字不变**（有测试钉住）。
  与 `PUBLISH_INTRO` 拆开是刻意的。
- 三键：`PUBLISH_GROUP_URL`（链接）· `PUBLISH_GROUP_QR`（图路径）· `PUBLISH_GROUP_INVITE`（文案）。优先级 URL > QR > 文案，全空 = 不加。
  合成在 `services/group_invite.resolve()`（**永不抛异常**）。
- 🚨 **二维码不贴进帖子，解成链接再发**：① 帖子里的码要读者存图再扫，掉一半人；② 贴图走 CLI 的**分片上传协议**
  （`apply_media_upload`/`sliceupload`，Go 自实现），**MCP 直连没这能力**，而多号轮换全建立在 MCP 上。
- 解码用 **zxing-cpp**（OpenCV 对带 logo/圆点/彩色的码基本解不出）⇒ **Pillow 必须留**（`build_app.py` 原先排掉 PIL，别再加回去）。
  启动时 `group.warmup()` 预热，否则首传卡在「识别中…」。
- 面板 `webui/group.py`：GET/POST `/api/group` + **PUT** `/api/group/qr`（原始字节，不走 base64）。解不出/不是群链接 ⇒ 删刚落的图、**配置一个字节不改**。
- 🚨 **改完 `.env` 必须同时写 `os.environ`**：`load_dotenv()` 不覆盖已存在的变量，服务启动已读过一遍 ⇒ 否则「界面显示已保存、发出去还是旧链接」。有回归测试。
- `.env` 就地改写走 `services/envfile.update_values()`：逐行替换、**保留注释与 CRLF**、`.tmp`→`os.replace` 原子写、首次备份 `.env.bak`、值内换行压平。
  **别用 dotenv 库重写整个文件**（会吃掉注释，注释是唯一的使用说明）。
- ⚠️ 网盘链**仍留在帖子里**（直接能转存转化最好，也避免"只给群不给链"被判纯广告）。要"先加群才给链"得换分享链来源。
- ⚠️ `Content-Length > limit` 必须**先读完请求体再拒绝**，否则残留字节被当成下一个请求（症状：传一张大图后整个页面 404）。

## 补入频道（界面版）

- 界面版 = `webui/join.py`（`JoinRunner`）+ `GET /api/join?since=`、`POST /api/join/{plan,start,cancel}`；
  面板「补入频道」占整行（`grid2` 之后、「手动跑一轮」之前），每个号行尾还有「补入群」按钮切过去。
  命令行 `tools/join_pool.py` 仍在，**口径必须与它逐字一致**（三源并集 / 25s / 永久跳过 / 其它立刻停）。
- 流程分两步：**查缺口**（只读，真打一次 QQ）→ **开始补**（`confirm`）。**开始补是真加频道、不可撤销**，所以 `ui_test` 里绝不点它。
  **续跑不存断点文件** —— 每次启动重新问 `get-my-join-guild-info` 算缺口，停掉/隔天/换机器都接着补，
  也避免"断点与真实状态不一致"这类最难查的 bug。
- ⚠️ `mark_joined` / `record_join_error` 都是 **UPDATE 不建行**：只在白名单/台账里、从没采集到的频道在 `channel` 表里没行
  ⇒ 两次写入都空转（加入白做、失败原因留不下）。已加 `ensure_row()`（`upsert_channel(Channel(guild_id=gid))` 空壳行，
  不覆盖已有名字/人数）。`join_pool.py` 也有这坑，只是白名单那几个恰好都被采集过。
- ⚠️ `msgRspSortGuilds` **缺键 ⇒ 直接停**（"查不出来"），只有空列表才当"这号一个都没加"。混淆＝把整池重加一遍。
- 停止要能打断 25 秒等待：`asyncio.to_thread(cancel.wait, gap)`，用 `asyncio.sleep` 会白等半分钟。
- 与「跑一轮」互相 409（`_join_busy()` / `_round_busy()`）：都打 QQ、都写库，同时跑日志会串。

## 安装包（`tools/make_installer.py` → `dist/QQ频道运营台-安装包.exe`，52 MB）

- 装到 **`%LOCALAPPDATA%\QQ频道运营台`**，不碰 Program Files（要 UAC，而 exe 没 requireAdministrator 清单 ⇒ 双击没反应）。
- 数据用 **`VACUUM INTO`** 快照，**不能直接复制 `.db`**（WAL 未落盘 ⇒ 少事务/打不开）；目标文件必须不存在。
- 带什么：`.env` · `config/{accounts,accounts.state,qq_accounts,qq_accounts.state}.json`（**不带 example**）·
  `data/qqdrive.db` · **`data/daily/`（`*.md` + `run.log`）** · `~/.qqdrive/token*`。
  ⚠️ **`run.log` 才是「轮次表」的数据源**，日报 `.md` 只有几百字节；只带 .md ⇒ 轮次表 0 行（踩过）。
  ⚠️ `data/` 下别的一律不带（`_preview_full.png`/`_qq_login_qr.png`/`platform.db`/`*.csv` 都是调试产物）。
- `~/.qqdrive/token*` **已存在不覆盖**（可能比包里新）；覆盖安装只换 exe，**勾了才动数据**。
- 🚨 **`--data-from <目录>`**（2026-10-18 加）：默认从**仓库**取数据，而 A 方案之后真相在安装目录
  （仓库 `data/` 停在切换那天）⇒ 打出来的是"看着有数据、其实少几天记录"的旧库，比空库更糟。
  备份/换机器一律 `--data-from "D:\qq频道\QQ频道运营台" --desktop`。
- 🚨 `--windowed` 打包后 **`sys.stdout` 是 `None`**，`print()` 抛 `AttributeError` ⇒ 静默装（`--install`）的回执写 JSON 文件
  （`--json`，默认临时目录）。查回执别看 stdout（GBK 乱码）。
- 快捷方式/卸载都靠 **PowerShell**：中文路径**不能**塞 `-Command`，落 **UTF-8 BOM** 的 `.ps1` 再 `-File`。
- 卸载：`uninstall.bat`（HKCU 卸载项 → 控制面板可见）→ 删 lnk + 注册表键 → 问"数据也删吗"，`n` 只删程序留 `.env`/`config`/`data`。
- 打包环境是 **`.venv-setup`**（Py3.14 + PyInstaller + tkinter）；`.venv-clean` **没有 tkinter**。
- 验收口径（每次改都要跑）：中文带空格路径静默装 → 10 张表逐表行数一致 + `integrity_check=ok` + `pool=84`
  → 装出来的实例跑 `tools/ui_test.py` **50/50** → 卸载答 n 后残留只有 `.env`/`config`/`data`/`uninstall.*`。
  ⚠️ 别用 `( exe & )` 起服务：shell 一退就被杀；用受管后台任务。

## 换机器 / 依赖

- **依赖清单要盘函数内 import**：`requests` 就这么漏的（`baidu.py`/`xunlei.py` 4 处）。**换机器前先 `pip install .` 到空 venv 试一遍**。
- CLI 路径：`CLI_BIN` → npm 全局前缀探测（`%APPDATA%/npm` 等）→ `shutil.which` → 裸名字。
- wheel 必须带 `webui/static/`（`package-data`），否则 `pip install .` 后页面 404；exe 那条是 `--add-data` 塞的。
- 绿色版首启自举：`.env` + `config/accounts.json`（模板来自 `_MEIPASS/config-tpl`，**只带 example**）+ `data/daily`。
  ⚠️ `qq_accounts.json` **故意不铺**（会造幽灵号）。
- 干净环境验证三件套：① 空 venv `pip install .` ② 仓库外 CWD 导全部模块 ③ 空目录丢 exe 打 12 个接口 +
  中文带空格括号路径再打一遍。
- ⚠️ 依赖时序的 UI 断言会骗人：`ui_test2.py` 的 409 原来"等 300ms 再打第二枪"，干净机器上几十毫秒就结束
  ⇒ 第二枪合法 200（已改 `Promise.all` + 补单测）。
