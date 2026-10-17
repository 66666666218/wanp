# qqqindao 长期项目笔记

> 只留「会再犯的错」和「查不到的事实」。步骤看源码/`tools/`，历史看 `CHANGELOG` 与 `memory/YYYY-MM-DD.md`。

## 排障顺序（先看这里）

- **`ok=0` 三步查**：① `not_joined`/入群覆盖（`python -m qqdrive qq-accounts --joins`）② 建链失败按原因分组（我方配置标 🔥）③ 才是 `rate_limited`。
  误判史：783 次「简介取不到」当成白天限流（真因 `PAN_INTRO_XUNLEI_DIR` 空）；10 条「暂无权限」当成版块不可发（真因号没入群）。**跳过①②只看③＝据此改错好几轮频率。**
- **静默瘫痪同源**：`PAN_INTRO_XUNLEI_DIR` 空 ⇒ `_intro_ids()` 空 ⇒ `share_existing` 拒建链，日志一整片「建链失败: 简介取不到」，看着像没素材，实际是配置空。
- 「白天发不出去」不是铁律（10-14 白天限流是迅雷建链全失败撞的；修好后白天 ok=5、限流 0）。
- 节奏：每日 **8 轮**（北京 00/03/06/09/12/15/18/21，计划任务 `qqqindao-daily`，轮内 30s/条），**不并发**（`IgnoreNew` + `PT2H`，别为"并发"改频率），`WakeToRun=true`，**没有开机自启**。

## 网盘简介（需求方口径：发出去的资源必须带简介）

- 三盘同一目录名 **`监控简介`**；百度 `list_dir` 只认绝对路径 `/监控简介`，`clean_intro._resolve_intro_path()` 做名字→路径。
  百度/迅雷内 `简介.doc`(2.98MB)+3 图；夸克内 `热点监控第一时间获取.doc`(3.28MB)+3 图。图 = `招抖音代发小助手.jpg`/`网盘热点监控.jpg`/`招兼职代发日入200-500.jpg`。
- 键 `PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`，值是**盘内目录名不是路径**。上传 `tools/upload_intro.py {quark,baidu,xunlei} <文件> [--name]`：
  夸克 host 是 **`{bucket}.pds.quark.cn`**（接口给的 `pds.quark.cn` 无 DNS），PUT 后必须 `CompleteMultipartUpload` 再 `finish` 否则 `43001`；
  百度分片走 `d.pcs.baidu.com`（form+bdstoken，单片 ≤4MB）；迅雷 `upload_type` 必须是**整数 2**，OSS 表单 POST 返 204 即成功。
- ⚠️ `captcha_invalid` 自愈靠 `xt._json(r)`（转成 `_CaptchaExpired`）；裸 `r.json()` 让 `_with_captcha_retry` **永不触发**，症状＝「迅雷上传/删除过一阵子神秘失效」，易误读成"没有删除原语"。第二参必须传 `cred`（续同一个号）。
- ✅ 迅雷删除 `DELETE /drive/v1/files/{id}`（`/trash` 不是删除接口，404 视作成功）；上传**幂等** ⇒ 换图必须**先删后传**（`tools/xunlei_replace_intro.py`）。`XunleiCleanClient.delete_files` 仍**跳过**（口径未定）。
- 夸克原图**拿不到**：`file/download` 一取就 403 `RequestDeniedByCallback`（OSS 前回调 `drive-auth…/checkplay` 校验 referer/cookie/ip/x-ulrp，换 4 域名+cookie+全套头都过不去）；`thumbnail`/`quick` 401、`sharepage` 404、`sp` 签名锁死。**只有 `preview_url`**（≈120KB webp），要原图只能让用户发。
- 判可扫性用 **zbar**：OpenCV `QRCodeDetector` 对圆点彩色码+logo 识别差，解不出≠图糊。`qm.qq.com/q/…` 是 QQ 加好友码，**微信扫不出来**。
- Layer 2：`PUBLISH_CLEAN_DRYRUN=false`（回退改 true）；只读预览 `tools/dryrun_clean.py {quark,baidu,xunlei} <目录名>`。
  ⚠️ 百度「加简介」唯一通路是**建链时并进分享**（`BaiduOwnSource.pool()` 把简介路径并进 `share_paths`），`opera=copy` 路由是死的（`copy_supported=False`），别再试。
  ⚠️ `监控简介` 能过 `looks_like_resource` 但**不是资源**，三盘都跳过它及内容（抓到过 `简介.doc` 被选中建链）。
  `promo.PROTECT_NAMES` 3 个写死（`简介.doc`/`热点监控第一时间获取.doc`/`招兼职代发日入200-500.jpg`）：STRONG_PATTERNS 含 `代发日入` 会误伤，而"运行时现取名单"在凭据故障时会凭空消失。
  ⚠️ 判引流前先分清「我们自己的业务词」——整组「代发」都可能是我们的。**动删除前先确认归属。** 迅雷「加简介」在 `xunlei.share_existing()` 内完成，「去引流」仍跳过。

## 多 QQ 发帖号

- 3 号可用（主/二/三，sha8 `006378d7`/`29f95c50`/`2188eec0`），轮换 `主→二→三`。
- ⚠️ 凭据管理器**单条目** `qq-cli:token` ⇒ 登录会覆盖，必须"登一个导出一个"：`login --json`（出码落 `~/.qqcli/login-qrcode.png`，599s）→ 本人扫 → `login poll-token --json` → `tools/export_token.py --out <路径>`。
- ⚠️ 验证 token 不能只看文件在：要用它调 `client.call("get-my-join-guild-info", {})`，三号各过一遍才算数。**不要让用户在聊天里贴 QQ 号/密码/token。**
- 加号 `tools/add_qq_account.py <别名> <token名>`；**bat 内容必须纯 ASCII**（中文别名写进 bat 会被 cmd 按 GBK 读成乱码）。
- ⚠️ `account_pool` 挂在 **client** 上（`client.account_pool`），`app.account_pool` 是 None，别误判没挂载。
- ⚠️ 幽灵号：取不到 token 的号不计数、不占轮换位（否则 rotate 到它抛 AuthError，**每隔一次失败一次**，比单号还差）。
- 撞限流立即冷却（MAX_FAILS=1、30 分钟）并换号；单号时整套不介入（`tries = len(pool) or 1`）。
- ⚠️ 日志回调属性**不能叫 `self._log`**（会盖掉 `Publisher._log(res, draft)`，报 `'NoneType' object is not callable`）。用 `_notice`。
- 🚨 **发帖第三前提：这个号得在目标频道里**（token 有效 ≠ 能发帖）。自查 `qq-accounts --joins`，补齐 `tools/join_pool.py <token>`（25s 间隔、可断点续跑）。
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

## 本地运营台（2026-10-17 从零封装）

- 形态：本地 Web 控制台 + 单文件 exe。`python -m qqdrive.webui`；`tools/build_app.py` → `dist/QQ频道运营台.exe`（onefile `--console`，关窗口=停服务，唯一可靠退出方式）。面板：概览 / 最近 8 轮（含按号）/ 三号状态 / 投放池 / 黑名单撤销 / 台账 / 增量日志 / 日报 / 一键跑一轮 / 群引流 / 加号扫码登录。
- **数据根 = exe 所在目录**（`sys.executable` 父目录），`main()` 先 `os.chdir` 再 `load_config()`（`DB_PATH`/`DAILY_REPORT_DIR` 是相对路径）。onefile 的 `__file__` 在 `%TEMP%` 解包目录，拿它当根会丢数据。
- ⚠️ 打包后不许裸 `print` 带 emoji（GBK `UnicodeEncodeError` 在 `main()` 里 ⇒ **服务没起就退出**，双击只见窗口一闪）。统一 `server._say()`。
- ⚠️ `write_report()` 按天单文件 ⇒ 手动补跑**必须**写 `data/daily/manual/`（已踩，09:00 被冲掉）。`latest_report()` 支持 `auto:`/`manual:` 前缀。
- ⚠️ 日志增量读要在**字节**层 `rfind(b"\n")` 切整行（按字符算在 CRLF/UTF-8 下错位，"隔几行掉一句"）。
- ⚠️ `rounds()` 必须按 `=== [阶段] ===` 切：采集阶段 `✅ 频道名: 新帖 N` 与发帖成功同形，只看 ✅ 会把 9 数成 18。
- CSRF：只绑 `127.0.0.1`；写接口要 `X-QQ-Token` + Origin/Referer 校验；token 对外只出 sha8。静态资源用 `os.path.basename` 压掉 `../`，穿越返 404（放跑一个就是 `.env` 被读走）。
- 页脚「作者 zhou031208n（微信/QQ 同号）+ 打赏码」`static/reward.jpg`：原图整屏截图缩到 124px 时码只剩 ~50px **手机扫不动**，已裁 677×739、显示 155px 才可扫。
- **加号**：出码 → 扫码 → 导 token 到 `~/.qqdrive/tokenN` + 登记 `config/qq_accounts.json`。
  CLI 契约：`login --json` 已登录会拒绝，**必须带 `--yes`**；`data.qr_code` 是**裸 base64**、`verification_uri` 兜底、`expires_in_s=599`；`poll-token` 阻塞最长 10 分钟；stdout 夹日志行 ⇒ 解析要**从最后一行能解析的 JSON 取**。
  ⚠️ 实现必须放 `src/`（**exe 里没有 `tools/`**）；号池文件坏了抛 `AccountsFileError`（不是 `SystemExit`，那会弄死服务端线程）；取消/成功后**要把二维码撤掉**。
- 回归：`tools/ui_test.py <url>`（44 项）、`ui_test2.py <url>`（11 项）。"无令牌写请求"那条是**故意**的，其 403 已从异常清单排除。
  ⚠️ 只能跑一次的断言真踩过三次：残留扫码会话（先 `#loginCancel` 再等 `#loginGo`）、拿"跑前就成立"的条件当同步点、`ok = wait_for(...)` 遮蔽全局计数。

## 换机器 / 打包

- **"网盘层突然全不可用" 先看 `REDIAN_ROOT`**（迅雷/百度凭据从 `D:/code/redian` 读）。`xunlei.redian_root()` 是**函数不是常量**（常量在 import 时定死、`.env` 后读），空值当"没改"（`Path("")` 是 `.`，会让 `exists()` 恒真并拿 CWD 去 `sys.path.insert`）。
- **依赖清单要盘函数内 import**：`requests` 就这么漏的（`baidu.py`/`xunlei.py` 4 处）。**换机器前先 `pip install .` 到空 venv 试一遍**。
- CLI 路径：`CLI_BIN` → npm 全局前缀探测（`%APPDATA%/npm` 等）→ `shutil.which` → 裸名字。
- wheel 必须带 `webui/static/`（`package-data`），否则 `pip install .` 后页面 404；exe 那条是 `--add-data` 塞的。
- 绿色版首启自举：`.env` + `config/accounts.json`（模板来自 `_MEIPASS/config-tpl`，**只带 example**）+ `data/daily`。⚠️ `qq_accounts.json` **故意不铺**（会造幽灵号）。
- 干净环境验证三件套：① 空 venv `pip install .` ② 仓库外 CWD 导全部模块 ③ 空目录丢 exe 打 12 个接口 + 中文带空格括号路径再打一遍。
- ⚠️ 依赖时序的 UI 断言会骗人：`ui_test2.py` 的 409 原来"等 300ms 再打第二枪"，干净机器上几十毫秒就结束 ⇒ 第二枪合法 200。已改 `Promise.all` + 补单测。

## 环境 / 约定

- 测试 `C:/Python314/python.exe -m pytest -q`（**526 passed** @ 2026-10-17）。打包 **`.venv-clean`**（Py3.13.14 + PyInstaller 6.22.3）→ `tools/build_app.py` → **19.8 MB**；旧 `.venv-build` 弃用。
- 常备脚本（`tools/`）：`join_pool` `unblock` `pool_audit` `upload_intro` `xunlei_replace_intro` `dryrun_clean` `build_app` `add_qq_account` `ui_test` `ui_test2`。
- 夸克 cookie 在 `.env` 的 `QUARK_COOKIE`；百度在 `config/accounts.json`（label「百度一号」）；迅雷走 `D:/code/redian`。迅雷盘 29.7/30.1 TB，基本别想转存，走 `find_existing` 存量直发。
- ⚠️ `mkdir`/路径带括号**必须引号包住**（10-16 曾炸出 9 个垃圾目录 `(GBK`/`OEM`/…）。`rm -rf build dist` 会被安全闸拦（80 文件 > 阈值），PyInstaller 自带 `--noconfirm --clean`。
- 行尾**混合**：`CHANGELOG`/`README.md`/`.env.example`/`tests/test_system.py`/`src/**`（除 `webui/{server,login,data,runner,group}.py`、`webui/static/*`、`services/{baidu,envfile,group_invite}.py`）是 CRLF；`tools/*`、`tests/{test_webui,test_portability,test_group_invite}.py`、本文件是 LF。改错会造上千行噪音 diff。
- ⚠️ `curl` 在本机默认走代理（`HTTP_PROXY=127.0.0.1:19548`）⇒ 打本地接口全加 `--noproxy '*'`。
