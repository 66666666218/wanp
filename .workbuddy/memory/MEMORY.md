# qqqindao 长期项目笔记

## 核心排障顺序（先看这里）

- **`ok=0` 三步查**：① `not_joined`/入群覆盖（`python -m qqdrive qq-accounts --joins`）② 建链失败按原因分组（我方配置标 🔥）③ 才是 `rate_limited`。
  历史误判：783 次「简介取不到」被当成白天限流（真因 `PAN_INTRO_XUNLEI_DIR` 为空）；10 条「暂无权限」被当成版块不可发（真因号没入群）。**跳过①②只看③＝据此改错好几轮频率。**
- **静默瘫痪同源**：`PAN_INTRO_XUNLEI_DIR` 留空 ⇒ `_intro_ids()` 空 ⇒ `share_existing` 拒绝建链，日志一整片「建链失败: 简介取不到」，**看着像没素材，实际是配置空**。
- 「白天发不出去」不是铁律：10-14 白天的限流是迅雷建链全失败、反复换素材撞出来的；修好后 10-15 三轮白天 ok=5、限流 0。

## 网盘简介（需求方口径：发出去的资源必须带简介）

- 三盘统一目录名 **`监控简介`**：百度 `/监控简介`、迅雷 `监控简介` 里是 `简介.doc`(2.98MB)+3 图；夸克里是 `热点监控第一时间获取.doc`(3.28MB)+3 图。
  3 图 = `招抖音代发小助手.jpg`、`网盘热点监控.jpg`、`招兼职代发日入200-500.jpg`（第三张百度/迅雷是 373KB 转压版，夸克原图 1.18MB）。
- 配置键 `PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`，值是**盘内目录名，不是路径**。百度 `list_dir` 只认绝对路径（`/监控简介`），`clean_intro..._resolve_intro_path()` 负责名字→路径。
- 上传：`python tools/upload_intro.py {quark,baidu,xunlei} <文件> [--name]`。
  夸克上传 host 是 **`{bucket}.pds.quark.cn`**（pre 给的 `pds.quark.cn` **无 DNS**）；PUT 后必须 OSS `CompleteMultipartUpload` 再 `finish`，否则 `43001`。
  百度分片走 **`d.pcs.baidu.com`**，precreate/create 是 form+bdstoken，单片 ≤4MB。迅雷 `upload_type` 必须是**整数 2**，OSS 表单 POST 返 204 即成功。
- ⚠️ `captcha_invalid` 自愈靠 `xt._json(r)`（转成 `_CaptchaExpired`）；裸 `r.json()` 让 `_with_captcha_retry` **永不触发**，症状＝「迅雷上传/删除过一阵子神秘失效」，易误读成"没有删除原语"。`_with_captcha_retry(fn, cred)` 第二参必须传（续同一个号）。
- ✅ 迅雷删除：`DELETE /drive/v1/files/{id}` → `delete_file/delete_many/delete_by_name`；`/trash` 不是删除接口；404 视作成功。上传**幂等** ⇒ 换图必须**先删后传**（`tools/xunlei_replace_intro.py`）。`clean_intro.XunleiCleanClient.delete_files` 仍**保持跳过**（口径未定）。

## 夸克拿不到原图（2026-10-16 定案）

- `file/download` 的 `download_url` 一取就 **403 `RequestDeniedByCallback`**：OSS 传输前回调 `drive-auth.quark.cn/outer/oss/checkplay` 校验 referer/cookie/ip/x-ulrp，纯 HTTP 过不去（cookie、整套浏览器头、x-ulrp、换 4 域名全试过）。
  `thumbnail`/`quick` → 401；`sharepage/download` → 404；`x-oss-process` 服务端忽略；`sp` 签名锁死（改值 412）。**唯一能拿的是 `preview_url`**（1000×1755 webp ≈120KB）。要原图只能让用户发。
- 可扫性用 **zbar** 判：OpenCV `QRCodeDetector` 对圆点彩色码+中间 logo 识别差，解不出≠图糊。`qm.qq.com/q/...` 是 QQ 加好友码，**微信扫不出来，必须用 QQ 扫**。

## 发布节奏

- 每日 **8 轮**：北京 00/03/06/09/12/15/18/21，计划任务 `qqqindao-daily`（备份 `.backup_qqqindao-daily.xml`），轮内 30s/条。
  计划任务**不并发**：`MultipleInstancesPolicy=IgnoreNew` + `ExecutionTimeLimit=PT2H`。**别为"并发"改频率。**
- `WakeToRun=true`（10-16 由 false 改来，之前连丢 04:00/08:00）；`StartWhenAvailable=true` 开机后补跑一次。
  **没有开机自启**（6 个 CalendarTrigger、0 个登录触发器；启动夹里 `RedianMonitor_AutoStart.vbs` 是 redian 的）。

## Layer 2（网盘文件层：去引流 + 加简介）

- `PUBLISH_CLEAN_DRYRUN=false`（10-16 翻真；回退改回 true）。
- ⚠️ 百度「加简介」唯一通路是**建链时并进分享**，不是盘内复制：`BaiduOwnSource.pool()` 把简介路径并进 `share_paths`（实测 errno=0、分享页 5 项全在）。`opera=copy` 路由本来就是死的，`BaiduCleanClient.copy_supported=False`，别再试。
- ⚠️ 简介目录 `监控简介` 能过 `looks_like_resource`，但**不是资源**：三盘都跳过它及其内容（实测抓到过 `简介.doc` 被选中建链，之前没发生只是还没轮到）。
- `promo.PROTECT_NAMES` 现在 3 个：`简介.doc`、`热点监控第一时间获取.doc`、`招兼职代发日入200-500.jpg`（**我们的招代发图**）。
  必须写死：STRONG_PATTERNS 含 `代发日入` 会误伤，而"运行时从简介目录现取名单"那层在凭据故障时会凭空消失（有回归测试：intro_items 为空也不能删）。
- ⚠️ 判引流前先分清「我们自己的业务词」：整组「代发」都可能是我们的（10-15 需求方纠正过）。**动删除前先确认归属。**
- 已知边界：`简介.doc` 会顺带保护别人的同名简介 ⇒ 目录里可能两个简介共存，仅凭文件名分不出归属，口径待定。
- 迅雷「加简介」在 `xunlei.share_existing()` 内完成（失败回退并进分享清单，不静默丢）；迅雷「去引流」仍跳过。
- 只读预览：`python tools/dryrun_clean.py {quark,baidu,xunlei} <目录名>`（百度不传 `--cookie` 时自动读 `config/accounts.json` 第一个号）。

## 多 QQ 发帖号

- 3 个号全可用（主/二号/三号，sha8 `006378d7`/`29f95c50`/`2188eec0`），轮换 `主→二→三`。
- ⚠️ 凭据管理器**单条目** `qq-cli:token` ⇒ 登录会覆盖，必须"登一个导出一个"：`login --json`（出码，落 `~/.qqcli/login-qrcode.png`，599s）→ 本人扫 → `login poll-token --json` → `tools/export_token.py --out <路径>`。
- ⚠️ 验证 token 不能只看文件在：要用它调一次 `client.call("get-my-join-guild-info", {})`，三号各调一次全过才算数。**不要让用户在聊天里贴 QQ 号/密码/token。**
- 加号：`python tools/add_qq_account.py <别名> <token名>` 或 `tools\add_qq.bat`。**bat 内容必须纯 ASCII**（中文别名只走命令行参数，写进 bat 会被 cmd 按 GBK 读成乱码）。
- ⚠️ `account_pool` 挂在 **client** 上（`client.account_pool = pool`），`app.account_pool` 是 None，别误判没挂载。
- ⚠️ 幽灵号：取不到 token 的号不计数、不占轮换位（否则 rotate 到它就抛 AuthError，**每隔一次失败一次**，比单号还差）。`qq-accounts` 会连路径点名。
- 撞限流立即冷却（MAX_FAILS=1，30 分钟）并换号；单号时整套不介入。`publish()` 对每号各试一次（`tries = len(pool) or 1`，单号时逐字不变）。
- ⚠️ 日志回调属性**不能叫 `self._log`**（会盖掉 `Publisher._log(res, draft)`），实测报 `'NoneType' object is not callable`。用 `_notice`。
- 🚨 **发帖的第三前提：这个号得在目标频道里**（token 有效 ≠ 能发帖）。自查 `qq-accounts --joins`（上线当天就抓到主号自己只有 65/66）；补齐 `tools/join_pool.py <token>`（25s 间隔，可断点重跑）。
- ⚠️ 投放池 ≠ config 白名单：allowed = config 30 ∪ 台账 state=ok ∪ 已加入（并集，10-17 后 87）。`pick_targets` 从 `store.list_channels()` 挑，**只补 config 那 30 个不够**。
- ⚠️ 满员频道（`频道成员人数已达上限`）是**永久**条件，里面只有老号 ⇒ 非主号不可达，只能换号重试。判定复用 `prospector.is_permanent_join_error()`。
- 🚨 「当前暂无权限」两种成因、QQ 同一句话：① 版块永久不可发（该拉黑）② **这个号没入群（绝不能拉黑）**。用 `publisher._account_out_of_guild()` 区分，新增 `PublishResult.account_not_joined`（**不并入 `blocked`**），rollout 单列 `not_joined`。
  `{"msgRspSortGuilds": []}` **是可信答案**（= 这号一个频道都没加），不是"查不出来"；只有缺键/抛异常才退回拉黑。
  教训：主号撞一次限流 → 冷却 30 分钟 → `available()` 只剩未入群的号 → 9 个目标全「暂无权限」→ **全被记黑名单**（10 条，6 个当天还发成功过）。一次限流放大成 10 个好版块永久拉黑。
- 撤销通道：`Store.unblock_target()` + `tools/unblock.py`（默认 dry-run）。撤销安全，下一轮重新评估。

## 「已加入」的语义（2026-10-17 定案）

- **`joined` 按所有号的并集维护**，不能用单号视角。原 `sync_joined()` 走共享 client（= 轮换游标那个号）+ 双向 `reconcile` ⇒ 拿单号当全量真相：实测 `65→66→85→86` 来回晃（游标落在主号就把二号独有的 20 个判成"已退出"），护栏 `allowed` 跟着 66↔86 晃。
- ✅ 现在逐号问一遍取并集（`MCPClient.call_as(token, ...)`，**不推进轮换**）。真实校验：主 66 / 二 86 / 三 65 → **并集 87**。
- ⚠️ **半个答案不许做减法**：有号没答上 ⇒ `demote=False` 只加不减；**全失败 ⇒ 跳过校正**（空集照做会清空池子）。冷却中的号**也必须**列进待问列表，否则 `complete` 会在并集不完整时成立。
- ⚠️ `joined_at` 重盖会吃光入群额度（66↔86 每并回一次就记"今天加入"⇒ `今日已加入 X/10` 见底）⇒ 判据 `joined=1 OR joined_at>0`。
- `channel.join_source` 三档：`self`（我方 `join-guild` 成功）/ `sync`（仅在某号列表里看到）/ `''`（历史，**视同可信**，不静默缩池）。
  投放走 `Store.pool_channel_ids()`（`joined=1 AND join_source!='sync'`），**护栏与 `daily.pick_targets` 两处都要用**。
  ⚠️ 凡真走了加入动作的路径都必须调 `mark_joined()`（`join_pool.py` 已补），否则下一轮被判 sync 踢出池子。
- ⚠️ `reconcile_joined` 只 UPDATE **不建行** ⇒ 0→1 发生在 `upsert_channel`，`join_source` 要**传给 upsert**。
- `sync` 档来源是"各账号的个人订阅"（相亲群、C 语言群、高校论坛…），10-17 那 2 条误拉黑就是这么来的。
  工具：`tools/pool_audit.py [--all|--sync gid…|--restore gid…] [--apply]`（默认 dry-run，末尾给可复制的 `--sync` 建议行）。

## 帖子里的「加群」引流（2026-10-17）

- `PUBLISH_GROUP_INVITE`（**原样输出**，空=不加）→ 正文词序：指路语 / 分享链 / `👥 引流行` / 简介。
  三处都接了：`rollout()` / `cli publish` / `daily`；不配时正文**逐字不变**（有测试钉住）。
- 与 `PUBLISH_INTRO` 拆两个键是刻意的：简介是需求方内容，引流是我们自己的，要能单独关。
- ⚠️ **网盘链仍留在帖子里**（直接能转存转化最好，也避免"只给群不给链"被判纯广告）。
  要"先加群才给链"得换分享链来源，不是改这一键。
- 改 `.env` 即生效，**不用重启计划任务**（每轮重读配置）。

## 本地运营台（2026-10-17 从零封装）

- 形态：**本地 Web 控制台 + 单文件 exe（绿色版）**。源码 `python -m qqdrive.webui`；打包 `python tools/build_app.py` → `dist/QQ频道运营台.exe`（10.8MB, onefile `--console`）。
  `--console` 是故意的：关窗口=停服务，是唯一可靠的退出方式。
- 面板：六卡概览 / 最近 8 轮（含按号）/ 三号状态 / 投放池（移出·放回）/ 黑名单撤销 / 台账 / 增量日志 / 日报 / 一键跑一轮（演练·真跑、阶段、目标数、实时日志）。
- **数据根 = exe 所在目录**（`sys.executable` 父目录），`main()` 先 `os.chdir` 再 `load_config()`（`DB_PATH`/`DAILY_REPORT_DIR` 是相对路径）。onefile 的 `__file__` 在 `%TEMP%` 解包目录，拿它当根会丢数据。
- ⚠️ 打包后不许裸 `print` 带 emoji（GBK 抛 `UnicodeEncodeError`，且在 `main()` 里 ⇒ **服务没起就退出**，双击只见窗口一闪）。统一 `server._say()`。
- ⚠️ `write_report()` 按天单文件 ⇒ 手动补跑**必须**写 `data/daily/manual/`，否则覆盖计划任务那份（已踩，09:00 被冲掉）。`data.latest_report()` 支持 `auto:`/`manual:` 前缀。
- ⚠️ 日志增量读要在**字节**层 `rfind(b"\n")` 切整行；按字符算在 CRLF/UTF-8 下错位（"隔几行掉一句"）。
- ⚠️ `rounds()` 必须按 `=== [阶段] ===` 切：采集阶段 `✅ 频道名: 新帖 N` 与发帖成功同形，只看 ✅ 会把 9 数成 18。
- CSRF：只绑 `127.0.0.1`；写接口要 `X-QQ-Token`（页面注入随机令牌）+ Origin/Referer 校验；token 对外只出 sha8。
- 回归工具：`tools/ui_test.py <url>`（33 项真机点击，含 4 项页脚断言，跑在库副本上）、`tools/ui_test2.py <url>`（11 项：窄屏溢出、连点幂等、日志暂停、并发 409、日报选择保持）。
  ⚠️ `ui_test.py` 那条"无令牌写请求"是**故意**的，它招来的 403 已从异常清单排除，否则永远显示 1 项失败、真 bug 被掩盖。
- 页脚常驻「作者 zhou031208n（微信/QQ 同号）+ 打赏码」，图在 `static/reward.jpg`。
  ⚠️ 原图是整屏截图 1118×1524，按整图缩到 124px 时二维码只剩 ~50px **手机扫不动**；
  已裁到白色卡片 677×739，显示 155px 才可扫。
- 静态资源走 `GET /static/<文件名>`：`os.path.basename` 先把 `../`/绝对路径压成末段，穿越返 404（有回归测试）—— 放跑一个就是 `.env` 被读走。
- **加号入口（2026-10-17）**：「发帖号」面板右上角「+ 扫码登录新号」→ 登出二维码 → 扫码 →
  自动导出 token 到 `~/.qqdrive/tokenN` + 登记进 `config/qq_accounts.json`（下一轮自动启用）。
  官方 CLI 契约（实测）：`login --json` 已登录时会拒绝，**必须带 `--yes`**；
  `data.qr_code` 是**裸 base64**（无 `data:` 前缀）、`verification_uri` 是兜底授权链接、
  `expires_in_s=599`；`login poll-token --json` 阻塞最长 10 分钟。CLI stdout 夹日志行 ⇒
  解析要**从最后一行能解析的 JSON 取**。
  ⚠️ 实现必须放 `src/`（**exe 里没有 `tools/`**）：`webui/login.py` + `services/cred_export.py`
  + `services/account_registry.py`；两个 tools 脚本退化成外壳。
  ⚠️ 号池文件坏了抛 `AccountsFileError`（不是 `SystemExit`，那会连带弄死服务端线程）。
  ⚠️ 取消/成功后**要把二维码从页面撤掉**，否则留着作废的码等人去扫。
- ⚠️ 已修：日报 Tab 切走再切回归会重置成最新那份 ⇒ `loadReport()` 不传参时回落 `#repPick.value`。

## 换机器 / 打包（2026-10-17 审查定案）

- **"网盘层突然全不可用" 先看 `REDIAN_ROOT`**：迅雷/百度凭据是从 `D:/code/redian` 读的。
  `xunlei.redian_root()`（**函数，不是常量** —— 常量在 import 时定死、`.env` 是后读的）读环境变量，
  空值当"没改"（`Path("")` 是 `.`，会让 `exists()` 恒真并拿 CWD 去 `sys.path.insert`）。
- **依赖清单要盘函数内 import**：`requests` 就是这么漏的（`baidu.py`/`xunlei.py` 共 4 处函数内 `import`），
  pip 装包阶段看不见 ⇒ 干净环境 `ModuleNotFoundError`。**换机器前先 `pip install .` 到空 venv 试一遍**。
- CLI 路径：`CLI_BIN` → npm 全局前缀探测（`%APPDATA%/npm` 等）→ `shutil.which` → 裸名字。
- wheel 必须带 `webui/static/`（`[tool.setuptools.package-data]`）；exe 那条是 `--add-data` 塞的，
  所以只在 `pip install .` 时才暴露 "打开页面 404"。
- 绿色版首启自举：`.env` + `config/accounts.json`（模板来自 `_MEIPASS/config-tpl`，**只带 example**）
  + `data/daily`。⚠️ `qq_accounts.json` **故意不铺**（会造幽灵号，加号已有扫码登录）。
- 干净环境验证三件套：① 空 venv `pip install .` ② 仓库外 CWD 导全部模块（61 个） ③ 空目录丢 exe 打 12 个接口 + 中文带空格括号路径再打一遍。
- ⚠️ 依赖时序的 UI 断言会骗人：`ui_test2.py` 那条 409 原来"点完等 300ms 再打第二枪"，
  干净机器上 retire 一轮几十毫秒就结束 ⇒ 第二枪合法 200。已改 `Promise.all` 同时两枪 + 补单测。

## 环境 / 约定

- 测试 `C:/Python314/python.exe -m pytest -q`（**497 passed** @ 2026-10-17）。
  打包：**`.venv-clean`**（Py3.13.14 + PyInstaller 6.22.3，按新电脑环境建的）→ `.venv-clean/Scripts/python.exe tools/build_app.py` → 12.6 MB。旧 `.venv-build` 不再用。
- 常备脚本：`join_pool.py` / `unblock.py` / `pool_audit.py` / `upload_intro.py` / `xunlei_replace_intro.py` / `dryrun_clean.py` / `build_app.py` / `add_qq_account.py`（均在 `tools/`）。
- 夸克 cookie 在 `.env` 的 `QUARK_COOKIE`；百度在 `config/accounts.json`（label「百度一号」）；迅雷走 `D:/code/redian` 凭据（可用 `REDIAN_ROOT` 改）。
- 迅雷盘 29.7/30.1 TB，基本别想转存，走 `find_existing` 存量直发。
- ⚠️ `mkdir`/路径带括号**必须引号包住**（10-16 曾被炸出 9 个垃圾目录 `(GBK`/`OEM`/…）。
- 行尾**混合**：`CHANGELOG`/`README.md`/`.env.example`/`tests/test_system.py`/`src/**`（除 `webui/{server,login,data,runner}.py`、`webui/static/*`、`services/baidu.py`）是 CRLF；`tools/*`、`tests/test_webui.py`/`test_portability.py`、本文件是 LF。改错会造上千行噪音 diff。
- ⚠️ `rm -rf build dist` 会被安全闸拦（80 个文件 > 阈值）：PyInstaller 自己有 `--noconfirm --clean`，别删。
