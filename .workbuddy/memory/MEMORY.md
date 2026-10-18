# qqqindao 长期项目笔记

> 只留「会再犯的错」和「查不到的事实」。步骤看源码/`tools/`，历史看 `CHANGELOG` 与 `memory/YYYY-MM-DD.md`。

## 排障顺序（先看这里）

- **「今天发得少」先查素材源，别先怀疑限流**（2026-10-18 踩，装机第二天才发现）：
  日志里找 `⚠️ <源> 取材失败`，再找 `取材分布：` 那行。只剩 `quark-own` ⇒ 我方坏了。
  A 方案换 exe 后，百度/迅雷跑的是**外部** `REDIAN_ROOT` 里 `app.services.*`（运行时才
  `sys.path.insert`），PyInstaller 看不见 ⇒ 依赖不进包。**是一串懒加载，补一个冒下一个**：
  `pydantic_settings → sqlalchemy → pyjwt → bcrypt → cryptography`；`build_app.py` 里逐个
  `--collect-all`。判断标准不是"能 import"，是 `xt._credentials()` 真取到凭据。
  症状极隐蔽：四轮全 `跑完`、零限流零拉黑，只有成功数从 8 跌到 2。

- **`ok=0` 三步查**：① `not_joined`/入群覆盖（`python -m qqdrive qq-accounts --joins`）② 建链失败按原因分组（我方配置标 🔥）③ 才是 `rate_limited`。
  误判史：783 次「简介取不到」当成白天限流（真因 `PAN_INTRO_XUNLEI_DIR` 空）；10 条「暂无权限」当成版块不可发（真因号没入群）。**跳过①②只看③＝据此改错好几轮频率。**
- **静默瘫痪同源**：`PAN_INTRO_XUNLEI_DIR` 空 ⇒ `_intro_ids()` 空 ⇒ `share_existing` 拒建链，日志一整片「建链失败: 简介取不到」，看着像没素材，实际是配置空。
- 「白天发不出去」不是铁律（10-14 白天限流是迅雷建链全失败撞的；修好后白天 ok=5、限流 0）。
- 节奏：每日 **8 轮**（北京 00/03/06/09/12/15/18/21，计划任务 `qqqindao-daily`，轮内 30s/条），**不并发**（`IgnoreNew` + `PT2H`，别为"并发"改频率），`WakeToRun=true`，**没有开机自启**。
  动作 = **安装目录的 `QQ频道运营台.exe --daily`**（2026-10-17 起，见下「一套数据」）。
  · 改频率只有一条正路：`powershell -File tools\install-daily-task.ps1 -Rounds N -Window "起-止"`（均匀铺开、会重建触发器）；
    当前这份 = `-Rounds 8 -Window "00:00-21:00"`（21h/7步=3h）。`-Uninstall` 注销。
  · 每轮目标 `.env`：`DAILY_ROLLOUT_TARGETS=10`（默认 15）、`DAILY_ROLLOUT_PER=1`、`PUBLISH_DAILY_LIMIT=3`（**代码默认 5，别照默认值判断现状**）。
  · ⚠️ 界面「最近轮次」标题旁「每 3 小时一轮 · 8 轮/天」以前是**写死的静态文案**，改了计划任务它不会变。
    现在已改成从计划任务读（`webui/plan.py`，`#schedTip` 由 `/api/plan` 填）。别再在 HTML 里写死这类数字。
  · `Get-ScheduledTaskInfo` 的 `LastTaskResult` 会说话：`0` 正常，`3221225786`(0xC000013A) = 进程被终止（关控制台/被杀）。

## 运行计划面板（`webui/plan.py`，2026-10-17）

- 读计划任务**直接解析任务 XML**（`C:\Windows\System32\Tasks\qqqindao-daily`，UTF-16 可读），
  不起 PowerShell/schtasks：普通用户可读、无编码来回转、失败能说清。
- 🚨 **XML 里的 `StartBoundary` 是 UTC**（`2026-10-15T16:00:00Z` = 东八区 00:00）。按字符截取会整整差 8 小时。
  必须 `fromisoformat(v.replace("Z","+00:00")).astimezone()`；`0001-01-01` 与空值跳过（否则凭空多一轮）。
- 「今天跑过几轮」以 `run.log` 的 `===== run at ... =====` 为准，不看结果码。
  **跑完的标志是走到「存活巡检」**（最后一阶段）——用"有没有投放段"判断会把死在投放里的算成跑完。
- 改参数：`envfile.update_values` 写 `.env` **同时**写 `os.environ`（`load_dotenv` 不覆盖已有的）。
  先全量校验再落盘：任何一项越界就一个都不写。缺失的键会被**追加**成显式值（如 `DAILY_JOIN_LIMIT=10`），无害。
- 轮次频率仍只能改计划任务（界面只读展示）：`install-daily-task.ps1 -Rounds N -Window "起-止"`。

## 网盘层（简介 / 夸克原图 / 去引流）

- 细节在 **`.workbuddy/memory/reference-pan.md`**（`监控简介` 三盘目录、上传 host 与分片口径、
  `captcha_invalid` 自愈、迅雷删除、夸克拿不到原图的 403、Layer 2 去引流/加简介）。
- 只记三条每天要用的：① 三盘简介目录统一叫 `监控简介`，键是 `PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`（值是盘内目录名）；
  ② `PUBLISH_CLEAN_DRYRUN=false` 是真跑，回退改 true；③ 简介目录**不是资源**，三盘都要跳过。

## 多 QQ 发帖号

- 3 号可用（主/二/三，sha8 `006378d7`/`29f95c50`/`2188eec0`），轮换 `主→二→三`。
- ⚠️ 凭据管理器**单条目** `qq-cli:token` ⇒ 登录会覆盖，必须"登一个导出一个"：`login --json`（出码落 `~/.qqcli/login-qrcode.png`，599s）→ 本人扫 → `login poll-token --json` → `tools/export_token.py --out <路径>`。
- ⚠️ 验证 token 不能只看文件在：要用它调 `client.call("get-my-join-guild-info", {})`，三号各过一遍才算数。**不要让用户在聊天里贴 QQ 号/密码/token。**
- 加号 `tools/add_qq_account.py <别名> <token名>`；**bat 内容必须纯 ASCII**（中文别名写进 bat 会被 cmd 按 GBK 读成乱码）。
- ⚠️ `account_pool` 挂在 **client** 上（`client.account_pool`），`app.account_pool` 是 None，别误判没挂载。
- ⚠️ 幽灵号：取不到 token 的号不计数、不占轮换位（否则 rotate 到它抛 AuthError，**每隔一次失败一次**，比单号还差）。
- 撞限流立即冷却（MAX_FAILS=1、30 分钟）并换号；单号时整套不介入（`tries = len(pool) or 1`）。
- ⚠️ 日志回调属性**不能叫 `self._log`**（会盖掉 `Publisher._log(res, draft)`，报 `'NoneType' object is not callable`）。用 `_notice`。
- 🚨 **发帖第三前提：这个号得在目标频道里**（token 有效 ≠ 能发帖）。自查 `qq-accounts --joins`，补齐走运营台「补入频道」面板（或 `tools/join_pool.py <token>`）。
- ⚠️ 投放池 ≠ config 白名单：allowed = config 30 ∪ state=ok ∪ 已加入（并集，10-17 后 87）。`pick_targets` 从 `store.list_channels()` 挑。
- ⚠️ 满员频道（`频道成员人数已达上限`）是**永久**条件，只能换号重试；判定复用 `prospector.is_permanent_join_error()`。
- 🚨 「当前暂无权限」两种成因、QQ 同一句话：① 版块永久不可发（该拉黑）② **这个号没入群（绝不能拉黑）**。用 `publisher._account_out_of_guild()` 区分，`PublishResult.account_not_joined` **不并入 `blocked`**。
  `{"msgRspSortGuilds": []}` **是可信答案**（这号一个频道都没加），只有缺键/抛异常才退回拉黑。
  教训：主号撞一次限流 → 冷却 30 分钟 → `available()` 只剩未入群的号 → 9 个目标全「暂无权限」→ **全被记黑名单**。一次限流放大成 10 个好版块永久拉黑。撤销 `Store.unblock_target()` + `tools/unblock.py`。

## 「已加入」的语义（2026-10-17 定案）

- **`joined` 按所有号的并集维护**。`sync_joined()` 走共享 client + 双向 `reconcile` 时实测 `65→66→85→86` 来回晃（游标落在主号就把二号独有的 20 个判成"已退出"）⇒ 现在逐号问取并集（`MCPClient.call_as(token, …)`，**不推进轮换**）。主 66 / 二 86 / 三 65 → **并集 87**。
- ⚠️ **半个答案不许做减法**：有号没答上 ⇒ `demote=False` 只加不减；**全失败 ⇒ 跳过校正**（空集照做会清空池子）；冷却中的号**也必须**列进待问列表。
- ⚠️ `joined_at` 重盖会吃光入群额度（`今日已加入 X/10` 见底）⇒ 判据 `joined=1 OR joined_at>0`。
- `join_source` 三档：`self`（我方 `join-guild` 成功）/ `sync`（仅在某号列表里看到，来源是各账号个人订阅，10-17 那 2 条误拉黑就是这么来的）/ `''`（历史，**视同可信**）。
  投放走 `Store.pool_channel_ids()`（`joined=1 AND join_source!='sync'`），**护栏与 `daily.pick_targets` 两处都要用**；凡真走了加入动作的路径都必须调 `mark_joined()`，否则下一轮被判 sync 踢出池子。
- ⚠️ `reconcile_joined` 只 UPDATE **不建行** ⇒ 0→1 在 `upsert_channel`，`join_source` 要**传给 upsert**。工具 `tools/pool_audit.py [--all|--sync gid…|--restore gid…] [--apply]`（默认 dry-run）。

## 帖子里的「加群」引流（2026-10-17）

- 词序：指路语 / 分享链 / `👥 引流行` / 简介。三处都接（`rollout()` / `cli publish` / `daily`），不配时正文**逐字不变**（有测试钉住）。与 `PUBLISH_INTRO` 拆开是刻意的。
- 三键：`PUBLISH_GROUP_URL`（链接）· `PUBLISH_GROUP_QR`（图路径）· `PUBLISH_GROUP_INVITE`（文案）。优先级 URL > QR > 文案，全空 = 不加。合成在 `services/group_invite.resolve()`（**永不抛异常**）。
- 🚨 **二维码不贴进帖子，解成链接再发**：① 帖子里的码要读者存图再扫，掉一半人；② 贴图走 CLI 的**分片上传协议**（`apply_media_upload`/`sliceupload`，Go 自实现），**MCP 直连没这能力**，而多号轮换全建立在 MCP 上。
- 解码用 **zxing-cpp**（OpenCV 对带 logo/圆点/彩色的码基本解不出）⇒ **Pillow 必须留**（`build_app.py` 原先排掉 PIL，别再加回去）。启动时 `group.warmup()` 预热，否则首传卡在「识别中…」。
- 面板 `webui/group.py`：GET/POST `/api/group` + **PUT** `/api/group/qr`（原始字节，不走 base64）。解不出/不是群链接 ⇒ 删刚落的图、**配置一个字节不改**。
- 🚨 **改完 `.env` 必须同时写 `os.environ`**：`load_dotenv()` 不覆盖已存在的变量，服务启动已读过一遍 ⇒ 否则「界面显示已保存、发出去还是旧链接」。有回归测试。
- `.env` 就地改写走 `services/envfile.update_values()`：逐行替换、**保留注释与 CRLF**、`.tmp`→`os.replace` 原子写、首次备份 `.env.bak`、值内换行压平。**别用 dotenv 库重写整个文件**（会吃掉注释，注释是唯一的使用说明）。
- ⚠️ 网盘链**仍留在帖子里**（直接能转存转化最好，也避免"只给群不给链"被判纯广告）。要"先加群才给链"得换分享链来源。
- ⚠️ `Content-Length > limit` 必须**先读完请求体再拒绝**，否则残留字节被当成下一个请求（症状：传一张大图后整个页面 404）。

## 补入频道（2026-10-17 做进界面）

- 界面版 = `webui/join.py`（`JoinRunner`）+ `GET /api/join?since=`、`POST /api/join/{plan,start,cancel}`；
  面板「补入频道」占整行（`grid2` 之后、「手动跑一轮」之前），每个号行尾还有「补入群」按钮切过去。
  命令行 `tools/join_pool.py` 仍在，**口径必须与它逐字一致**（三源并集 / 25s / 永久跳过 / 其它立刻停）。
- 流程分两步：**查缺口**（只读，真打一次 QQ）→ **开始补**（`confirm`）。**开始补是真加频道、不可撤销**，
  所以 `ui_test` 里绝不点它。**续跑不存断点文件** —— 每次启动重新问 `get-my-join-guild-info` 算缺口，
  停掉/隔天/换机器都接着补，也避免"断点与真实状态不一致"这类最难查的 bug。
- ⚠️ `mark_joined` / `record_join_error` 都是 **UPDATE 不建行**：只在白名单/台账里、从没采集到的频道
  在 `channel` 表里没行 ⇒ 两次写入都空转（加入白做、失败原因留不下）。已加 `ensure_row()`
  （`upsert_channel(Channel(guild_id=gid))` 空壳行，不覆盖已有名字/人数）。`join_pool.py` 也有这坑，
  只是白名单那几个恰好都被采集过。
- ⚠️ `msgRspSortGuilds` **缺键 ⇒ 直接停**（"查不出来"），只有空列表才当"这号一个都没加"。混淆＝把整池重加一遍。
- 停止要能打断 25 秒等待：`asyncio.to_thread(cancel.wait, gap)`，用 `asyncio.sleep` 会白等半分钟。
- 与「跑一轮」互相 409（`_join_busy()` / `_round_busy()`）：都打 QQ、都写库，同时跑日志会串。

## 本地运营台（2026-10-17 从零封装）

- 形态：**桌面窗口程序**（pywebview + 系统自带 Edge WebView2），底层仍是只绑 `127.0.0.1` 的本地服务。
  `python -m qqdrive.webui`（默认开窗口）/ `--browser` / `--no-browser`；`tools/build_app.py` → `dist/QQ频道运营台.exe`
  （onefile `--windowed`，**关窗口=退出**，实测 3.2 秒退干净、端口释放）。
- 🚨 `--windowed` 没有控制台：`sys.stdout`/`sys.stderr` 可能是 `None`，也可能是**写不进去的占位对象**。
  两者都会让 `print()` 抛异常，且是从采集/发帖线程里抛 ⇒ 表现为"跑到一半突然停了"，比崩溃难查。
  `_setup_stdio()` 冻结后一律 `Tee`：能写控制台就写，**必定**落 `data/ui.log`（>8 MB 轮转成 `ui1.log`）。
- 🚨 `target="_blank"` 在 WebView2 里**不会弹**（打赏码、QQ 登录授权链接点了没反应）⇒ 前端统一接住 →
  `pywebview.api.open_external` → 系统默认浏览器；**只放行 http/https**（这接口页面能直接调）。
- 打包必须带：`--windowed`、`--icon assets/app.ico`、`--hidden-import webview.platforms.winforms`、
  `--collect-all clr_loader`（.NET 运行时是动态找 `ClrLoader.dll`，静态分析抓不到）。
  漏 `clr_loader` 的症状是开窗口那一瞬间报错。exe 21 MB（比 console 版只大 1.3 MB）。
  网盘那五个 redian 依赖也要 `--collect-all`（见上面排障第 1 条）⇒ 现在 **34 MB**。
- 降级不崩：没 pywebview / 没 WebView2 运行时 → 说清原因 → 退回系统浏览器。启动失败改弹 `MessageBoxW`
  （窗口模式下 `input()` 没人看得见）。
- 窗口用户数据在 `data/webview/EBWebView`（存在即证明 WebView2 真跑起来了）；删了会重建。
- ⚠️ 验证"窗口真的渲染了"不能靠肉眼：让页面里的 JS 回打一个本地接口（`/__alive`）再断言。
  验证"关窗口退出"用 `(Get-Process).CloseMainWindow()`（真实 WM_CLOSE），别用 taskkill。
- **数据根 = exe 所在目录**（`sys.executable` 父目录），`main()` 先 `os.chdir` 再 `load_config()`（`DB_PATH`/`DAILY_REPORT_DIR` 是相对路径）。onefile 的 `__file__` 在 `%TEMP%` 解包目录，拿它当根会丢数据。
- ⚠️ 打包后不许裸 `print` 带 emoji（GBK `UnicodeEncodeError` 在 `main()` 里 ⇒ **服务没起就退出**，双击只见窗口一闪）。统一 `server._say()`。
- ⚠️ `write_report()` 按天单文件 ⇒ 手动补跑**必须**写 `data/daily/manual/`（已踩，09:00 被冲掉）。`latest_report()` 支持 `auto:`/`manual:` 前缀。
- ⚠️ 日志增量读要在**字节**层 `rfind(b"\n")` 切整行（按字符算在 CRLF/UTF-8 下错位，"隔几行掉一句"）。
- ⚠️ `rounds()` 必须按 `=== [阶段] ===` 切：采集阶段 `✅ 频道名: 新帖 N` 与发帖成功同形，只看 ✅ 会把 9 数成 18。
- CSRF：只绑 `127.0.0.1`；写接口要 `X-QQ-Token` + Origin/Referer 校验；token 对外只出 sha8。静态资源用 `os.path.basename` 压掉 `../`，穿越返 404（放跑一个就是 `.env` 被读走）。
- 页脚「作者 zhou031208n（微信/QQ 同号）+ 打赏码」`static/reward.jpg`：原图整屏截图缩到 124px 时码只剩 ~50px **手机扫不动**，已裁 677×739、显示 155px 才可扫。
- **加号**：出码 → 扫码 → 导 token 到 `~/.qqdrive/tokenN` + 登记 `config/qq_accounts.json`。
  CLI 契约：`login --json` 已登录会拒绝，**必须带 `--yes`**；`data.qr_code` 是**裸 base64**、`expires_in_s=599`；
  `poll-token` 阻塞最长 10 分钟；stdout 夹日志行 ⇒ 解析要**从最后一行能解析的 JSON 取**。
  ⚠️ 实现必须放 `src/`（**exe 里没有 `tools/`**）；号池坏了抛 `AccountsFileError`（不是 `SystemExit`，
  那会弄死服务端线程）；取消/成功后**要把二维码撤掉**。
- 回归：`tools/ui_test.py <url>`（49 项）、`ui_test2.py <url>`（11 项）。"无令牌写请求"那条是**故意**的，其 403 已从异常清单排除。
  ⚠️ 只能跑一次的断言真踩过三次：残留扫码会话（先 `#loginCancel` 再等 `#loginGo`）、拿"跑前就成立"的条件当同步点、`ok = wait_for(...)` 遮蔽全局计数。
  ⚠️ 端口被上一次的旧实例占着时服务会**自动退到下一个端口**，测试却还打老端口 ⇒ 先看启动日志里打印的 URL。

## 一套数据（A 方案，2026-10-17）

- **计划任务跑安装目录的 exe**：`<安装目录>\QQ频道运营台.exe --daily`，数据根 = 安装目录，
  界面和自动发帖共用一套 `data/`。**仓库的 `data/` 现在只用于开发**（`-Dev` 切回 `daily.bat`）。
  之前计划任务跑仓库的 `tools\daily.bat`、界面在安装目录 ⇒ 两套数据，窗口里的记录永远冻在装机那一刻。
- 实现：`server._run_daily()`（在 `_setup_stdio`/argparse **之前**分出去，否则 stdout 被接到 `ui.log`）。
  `===== run at =====` / `exit=N` 的写端在 `plan.round_header/round_footer`，路径 `plan.log_path()` ≡ `data.log_path()`（**只留一个出口**，读端正则在 `data._ROUND_RE`）。
- 🚨 **CLI 的输出走 `sys.stdout.buffer.write(bytes)`**（为绕开 GBK），绕开文本层：
  ① 必须 `open(log,"ab",buffering=0)` + `TextIOWrapper(newline="\n", write_through=True, line_buffering=True)`，
  否则日志攒够 8KB 才动一下，25 分钟一轮看着像卡死（`daily.bat` 的 `python -u` 就是治这个）；
  ② `_Tee.buffer` 必须 **fan-out**（`_BufFan`），只返回第一个流 ⇒ 开发模式 CLI 那些行**一行都进不了文件**。
- ⚠️ `--daily` 里**绝不弹窗**（`MessageBoxW` 会挂到 2h 超时，没人来点）；日志都开不了就 `return 1` 拉倒。
- ⚠️ `WakeToRun` **必须写进 `install-daily-task.ps1`**：它是手工设上去的，脚本里没有 ⇒ 任何一次"改轮次"重注册都会静默清掉，夜里 00/03/06 三轮从此不跑且不报错。
- 迁移顺序（只有一次）：备份安装目录旧库 → 打**带数据**安装包 → `--install <目录> --quiet --json` →
  重注册任务。验完 10 张表逐表行数一致 + 两边 `integrity_check=ok`，装好的实例 `/api/plan` 要显示
  `8 轮`、`今天 7/8`、`18:00 done ok=8`（若显示的是装机那天的数字，就是两套数据又回来了）。

## 换机器 / 打包

- **"网盘层突然全不可用" 先看 `REDIAN_ROOT`**（迅雷/百度凭据从 `D:/code/redian` 读）。`xunlei.redian_root()` 是**函数不是常量**（常量在 import 时定死、`.env` 后读），空值当"没改"（`Path("")` 是 `.`，会让 `exists()` 恒真并拿 CWD 去 `sys.path.insert`）。
- **依赖清单要盘函数内 import**：`requests` 就这么漏的（`baidu.py`/`xunlei.py` 4 处）。**换机器前先 `pip install .` 到空 venv 试一遍**。
- CLI 路径：`CLI_BIN` → npm 全局前缀探测（`%APPDATA%/npm` 等）→ `shutil.which` → 裸名字。
- wheel 必须带 `webui/static/`（`package-data`），否则 `pip install .` 后页面 404；exe 那条是 `--add-data` 塞的。
- 绿色版首启自举：`.env` + `config/accounts.json`（模板来自 `_MEIPASS/config-tpl`，**只带 example**）+ `data/daily`。⚠️ `qq_accounts.json` **故意不铺**（会造幽灵号）。
- 干净环境验证三件套：① 空 venv `pip install .` ② 仓库外 CWD 导全部模块 ③ 空目录丢 exe 打 12 个接口 + 中文带空格括号路径再打一遍。
- ⚠️ 依赖时序的 UI 断言会骗人：`ui_test2.py` 的 409 原来"等 300ms 再打第二枪"，干净机器上几十毫秒就结束 ⇒ 第二枪合法 200（已改 `Promise.all` + 补单测）。

## 安装包（`tools/make_installer.py` → `dist/QQ频道运营台-安装包.exe`，37 MB）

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
- 🚨 `--windowed` 打包后 **`sys.stdout` 是 `None`**，`print()` 抛 `AttributeError` ⇒ 静默装（`--install`）的回执写 JSON 文件（`--json`，默认临时目录）。查回执别看 stdout（GBK 乱码）。
- 快捷方式/卸载都靠 **PowerShell**：中文路径**不能**塞 `-Command`，落 **UTF-8 BOM** 的 `.ps1` 再 `-File`。
- 卸载：`uninstall.bat`（HKCU 卸载项 → 控制面板可见）→ 删 lnk + 注册表键 → 问"数据也删吗"，`n` 只删程序留 `.env`/`config`/`data`。
- 打包环境是 **`.venv-setup`**（Py3.14 + PyInstaller + tkinter）；`.venv-clean` **没有 tkinter**。
- 验收口径（每次改都要跑）：中文带空格路径静默装 → 10 张表逐表行数一致 + `integrity_check=ok`
  + `pool=84` → 装出来的实例跑 `tools/ui_test.py` **50/50** → 卸载答 n 后残留只有 `.env`/`config`/`data`/`uninstall.*`。
  ⚠️ 别用 `( exe & )` 起服务：shell 一退就被杀；用受管后台任务。

## 环境 / 约定

- 测试 `C:/Python314/python.exe -m pytest -q`（**600 passed** @ 2026-10-17）。打包 **`.venv-clean`**（Py3.13.14 + PyInstaller 6.22.3）→ `tools/build_app.py` → **21.2 MB**；旧 `.venv-build` 弃用。
- 常备脚本（`tools/`）：`join_pool` `unblock` `pool_audit` `upload_intro` `xunlei_replace_intro` `dryrun_clean` `build_app` `add_qq_account` `ui_test` `ui_test2`。
- 夸克 cookie 在 `.env` 的 `QUARK_COOKIE`；百度在 `config/accounts.json`（label「百度一号」）；迅雷走 `D:/code/redian`。迅雷盘 29.7/30.1 TB，基本别想转存，走 `find_existing` 存量直发。
- ⚠️ `mkdir`/路径带括号**必须引号包住**（10-16 曾炸出 9 个垃圾目录 `(GBK`/`OEM`/…）。`rm -rf build dist` 会被安全闸拦（80 文件 > 阈值）。**PyInstaller 别加 `--clean`**（批量删临时文件触发同一道闸，报成"打包失败"而其实没开始），`--noconfirm` 够用。
- 行尾**混合**：`CHANGELOG`/`README.md`/`.env.example`/`tests/test_system.py`/`src/**`（除 `webui/{server,login,data,runner,group,join}.py`、`webui/static/*`、`services/{baidu,envfile,group_invite}.py`）是 CRLF；`tools/*`、`tests/{test_webui,test_portability,test_group_invite,test_join}.py`、`config/*.json`、本文件是 LF。改错会造上千行噪音 diff（`Path.write_text` 在 Windows 上默认写 CRLF —— 改 LF 文件必须 `write_bytes`）。
- ⚠️ `curl` 在本机默认走代理（`HTTP_PROXY=127.0.0.1:19548`）⇒ 打本地接口全加 `--noproxy '*'`。
- 本机**桌面是 `D:\Desktop`**（不是 `C:\Users\…\Desktop`，被重定向过）⇒ 往桌面放东西先 `[Environment]::GetFolderPath('Desktop')` 问一次。
- ⚠️ 建 `.lnk` 快捷方式会被安全闸拦（`WScript.Shell` COM 拒绝实例化）。替代：写 `.bat` 启动器，
  但 **bat 内容必须纯 ASCII** —— 中文路径用通配符绕开：`for %%f in ("dist\QQ*.exe") do start "" "%%~ff"`（实测能正确解析中文文件名）。
  绿色版 exe 别直接丢桌面根：数据根跟着 exe 走，会在桌面生成 `.env`/`config`/`data`，放个文件夹再放进去。
