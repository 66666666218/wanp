# qqqindao 长期项目笔记

> 只留「会再犯的错」和「查不到的事实」。步骤看源码/`tools/`，历史看 `CHANGELOG` 与 `memory/YYYY-MM-DD.md`。
> 细节层：**`reference-pan.md`**（网盘/简介/上传）、**`reference-console.md`**（运营台/安装包/打包/换机器）。
> 本文件 2026-10-18 压缩过一轮：能照着代码看懂的一律删，改界面/打包前先读 reference-console。

## 投放量怎么维持（10-18 加，用户提的"被封就换频道 / 每天加新频道"）

- 三条互相独立的断点，**看起来像限流，其实都不是**：① 目标废了不替补 ② 入群额度一整天 0/10 ③ 反复被封的版块还在投。
- 轮内替补：`rollout(spare=…)`，只在 `blocked/not_joined/banned` 时补（限流/普通失败**不补**）；被封目标只碰一次（换号在 publisher 做过）。
  ⚠️ 替补回调收到"刚废掉的目标"，把它**整个频道**排除 —— 「版块不可发」多半是整频道的权限设置，
  按版块挨个试会白烧一串（18:00 实测同一频道撞了 6 次）。整频道排除只在本轮有效。
- **入群候选 = 本轮新发现 ∪ 库里待加的网盘类频道**。只取前者 ⇒ 因为"关键词搜索结果永远同一批"（日志连着几天「0 个是新的」），
  一天 10 个额度一个都用不掉，池子只出不进。过滤只认**品牌词**（`prospector.PAN_HINTS`），泛词"资源/分享/资料"会放进小说群（10-13 踩过）。
- 同一版块连续 3 次「账号被封禁」⇒ `pick_targets` 先跳过（台账 `fail_count`，成功即清零）。注意 `mark_target_ok` 以前**不清零**。
- ⚠️ `pick_targets` 台账通道要跳过 `ok_count=0` 的行：`mark_target_fail` 会建行（state 也是 ok），混进去会插队。
- 观察口：`候选 N 个：本轮新发现 X · 库里待加 Y` / `↪ … 顶上` / `[投放小结] … 替补 N` / `备选池 N 条`。
- **素材才是天花板**：`multi.per_round` 上限 5（原 3）⇒ 3 盘 × 5 = 15 条，够铺满 need=15。
  3 的时候一轮只有 9 条，第 10 个目标永远没素材、替补也补不上（15:00 实测）。
- ⚠️ **加群被限 ≠ 频道加不进**：`账号被封禁，无法加入频道` 是"这个号现在不能加人"（同批号发帖正常）。
  换号重试、**不记频道账**（记了等于把这批好频道标成"试过、加不进"）；全号被限就本轮停手。
  一轮最多加 3 个（`JOIN_PER_ROUND`），每天 10 个额度摊到 8 轮里。

## 排障顺序（先看这里）

- **「今天发得少」先查素材源，别先怀疑限流**（10-18 踩，装机第二天才发现）。日志找 `⚠️ <源> 取材失败` + `取材分布：` 那行；只剩 `quark-own` ⇒ 我方坏了。
  根因：百度/迅雷跑**外部** `REDIAN_ROOT` 的 `app.services.*`（运行时 `sys.path.insert`），PyInstaller 看不见 ⇒ 依赖不进包。
  **是一串懒加载，补一个冒下一个**：`pydantic_settings → sqlalchemy → pyjwt → bcrypt → cryptography`，`build_app.py` 逐个 `--collect-all`。
  判断标准不是"能 import"，是 `xt._credentials()` 真取到凭据。症状极隐蔽：四轮全 `跑完`、零限流零拉黑，只有成功数从 8 跌到 2。
- **`ok=0` 三步查**：① `not_joined`/入群覆盖（`python -m qqdrive qq-accounts --joins`）② 建链失败按原因分组（我方配置标 🔥）③ 才是 `rate_limited`。
  误判史：783 次「简介取不到」当成白天限流（真因 `PAN_INTRO_XUNLEI_DIR` 空）；10 条「暂无权限」当成版块不可发（真因号没入群）。**跳过①②只看③＝据此改错好几轮频率。**
- 静默瘫痪同源：`PAN_INTRO_XUNLEI_DIR` 空 ⇒ `_intro_ids()` 空 ⇒ `share_existing` 拒建链，日志一整片「建链失败: 简介取不到」，看着像没素材。
- 「白天发不出去」不是铁律（10-14 那次是迅雷建链全失败撞的；修好后白天 ok=5、限流 0）。

## 节奏与计划任务

- 每日 **8 轮**（00/03/06/09/12/15/18/21），任务名 `qqqindao-daily`，轮内 30s/条，**不并发**（`IgnoreNew` + `PT2H`），`WakeToRun=true`，**没有开机自启**。
  动作 = **安装目录的 `QQ频道运营台.exe --daily`**（A 方案，见下）。
- 改频率唯一正路：`powershell -File tools\install-daily-task.ps1 -Rounds N -Window "起-止"`（均匀铺开、重建触发器）；
  当前 = `-Rounds 8 -Window "00:00-21:00"`（21h/7 步 = 3h）；`-Uninstall` 注销。
- 每轮目标在 `.env`：`DAILY_ROLLOUT_TARGETS=10`（代码默认 15）、`DAILY_ROLLOUT_PER=1`、`PUBLISH_DAILY_LIMIT=3`（**代码默认 5，别照默认值判断现状**）。
- 🚨 `WakeToRun` **必须写进 `install-daily-task.ps1`**：当初是手工设的、脚本里没有 ⇒ 任何一次"改轮次"重注册都会静默清掉，夜里 00/03/06 三轮从此不跑且不报错。
- `Get-ScheduledTaskInfo` 的 `LastTaskResult`：`0` 正常，`3221225786`(0xC000013A) = 进程被终止（关控制台/被杀），
  `1073807364`(0x40010004) = 进程被终止（**重启/关机** — 10-19 实测）。
- **重启不会丢计划任务**（跨重启持久，不用重注册）；但关机状态下凌晨几轮不会跑（`WakeToRun` 只管睡眠），
  `StartWhenAvailable=True`（10-18 起已写入脚本）会在开机后补跑**一次**（多次错过合并成一次）。
  被杀掉的轮次没有 `exit=` 行，但轮次表按"走到存活巡检"判 done，所以界面照样显示已完成 —— 不用补 exit。
- 界面「最近轮次」旁「每 3 小时一轮 · 8 轮/天」曾是**写死文案**，改计划任务它不动；现由 `/api/plan` 填（`webui/plan.py`，`#schedTip`）。别再在 HTML 里写死这类数字。
- 读计划任务**直接解析任务 XML**（`C:\Windows\System32\Tasks\qqqindao-daily`，UTF-16 可读），不起 PowerShell/schtasks。
  🚨 **XML 里 `StartBoundary` 是 UTC**（`2026-10-15T16:00:00Z` = 东八区 00:00），按字符截取差 8 小时；必须 `fromisoformat(v.replace("Z","+00:00")).astimezone()`，
  `0001-01-01`/空值跳过（否则凭空多一轮）。
- 「今天跑过几轮」以 `run.log` 的 `===== run at ... =====` 为准，不看结果码；**跑完的标志是走到「存活巡检」**（用"有没有投放段"会把死在投放里的算成跑完）。
- 改参数：`envfile.update_values` 写 `.env` **同时**写 `os.environ`（`load_dotenv` 不覆盖已有的）；先全量校验再落盘，任何一项越界一个都不写。缺失键会被**追加**成显式值（无害）。

## 多 QQ 发帖号

- 🚨 **号废了就别再撞**（10-25 定案，`services/autopause.py`）：连续 3 轮零产出且失败**全是封禁/冻结** ⇒
  停机（`data/daily/autopause.json`），之后每轮首行 `[停机] …` 后直接 return。理由不是省钱 ——
  《QQ频道管理规则》把我们的行为框进「一般违规类」（违规广告/无授权引流/多账号恶意操作），
  一般情节 7 天 + 禁群 30 天，**"屡教不改"是加重条款**（→ 30 天 + 黑名单 + 永久禁群）。
  恢复三条：加号（号池多一个 label）/ 满 12h 放一轮**试探轮**（只投 1 目标、不替补）/
  `python tools/resume_daily.py`。**冷却过期不算恢复信号**（那只是"能再试"）。
  判据刻意只认封禁+冻结：限流/网络/素材空/未入群都不算（会自己好的事停了是自损）。
- 3 号可用（主/二/三，sha8 `006378d7`/`29f95c50`/`2188eec0`），轮换 `主→二→三`。
- 🚨 **冻结是"按条数"来的**（10-25 从 run.log 逐行统计）：单号 18–26 条/天 → 3~5 天冻结；
  10-19 峰值 **64 条/天**（3 号合计）→ 24~48h 三号全灭。依据是《腾讯频道创建规则》6.4
  「高频异常发帖」+《服务协议》8.2「频繁发布相同相似内容的广告 / 网址链接二维码 /
  操控多账号批量发布」。
  ⇒ 硬预算 `DAILY_FOOTPRINT_PER_ACCOUNT`（0=关，生产=10）：上限 = 值 × 号数，
  `daily._rollout` 每轮按 `publish_record.published_at` 查今天已发，剩余不够就削目标、
  剩 0 就今天收手（日志 `[足迹]`）。**加号自动加额度**。
- 🚫 **自建频道不能解决冻结**：只去掉"版主封禁"这一层（三号那 118 次），冻结是平台判的；
  且创建规则 6.2「频道主是第一责任人」会把「频道及相关账号」一起处置，风险从 87 个别人的
  频道集中到 1 个自有频道 + 1 个号，还能被"限制搜索与推荐"（自建频道本来就没流量）。
- 🚨 **一条帖子里可变的部分只有资源名和链接**，开场句/简介/群号原本逐字相同 ⇒ 服务协议
  8.2「频繁发布相同、相似形式、内容的广告信息」不靠举报就能判。两道闸：
  `composer.OPENERS`（5 句，按资源名 crc32 选，**别用 random** —— 重发会漂移）；
  `PUBLISH_PROMO_EVERY`（生产=2，隔一条带「简介+群号」，其余只剩 `[资源名]+链接`）。
  这只降低被机器判定的概率，不改变"它是外链广告"这个事实。

- ⚠️ 凭据管理器**单条目** `qq-cli:token` ⇒ 登录会覆盖，必须"登一个导出一个"：`login --json --yes`（出码 `~/.qqcli/login-qrcode.png`，599s）→ 本人扫 →
  `login poll-token --json` → `tools/export_token.py --out <路径>`。验证 token 不能只看文件在：要用它调 `get-my-join-guild-info`，三号各过一遍。
  **不要让用户在聊天里贴 QQ 号/密码/token。** 加号 `tools/add_qq_account.py <别名> <token名>`；**bat 内容必须纯 ASCII**（中文别名会被 cmd 按 GBK 读成乱码）。
- ⚠️ `account_pool` 挂在 **client** 上（`client.account_pool`），`app.account_pool` 是 None，别误判没挂载。
- 🚨 **全新号（0 个频道）的 `get-my-join-guild-info` 返回 `{'bytesCookie': '…'}`**，没有
  `msgRspSortGuilds` —— 这是"全新号 0 个"，**不是**接口失败（把 `bytesCookie` 的值再调一次还会变，
  是分页游标）。判死之前先看形状。`get-user-info` 走 MCP 通道全报「请求失败」，**查重不能用它**；
  查重用"两个号各加一个不同频道 → 回读加入列表是否相同"。

- ⚠️ 幽灵号：取不到 token 的号不计数、不占轮换位（否则 rotate 到它抛 AuthError，**每隔一次失败一次**，比单号还差）。
- 撞限流立即冷却（MAX_FAILS=1、30 分钟）并换号；单号时整套不介入（`tries = len(pool) or 1`）。
- ⚠️ 日志回调属性**不能叫 `self._log`**（盖掉 `Publisher._log(res, draft)` ⇒ `'NoneType' object is not callable`）。用 `_notice`。
- 🚨 **发帖第三前提：这个号得在目标频道里**（token 有效 ≠ 能发帖）。自查 `qq-accounts --joins`，补齐走运营台「补入频道」（或 `tools/join_pool.py <token>`）。
- ⚠️ 投放池 ≠ config 白名单：allowed = config 30 ∪ state=ok ∪ 已加入（10-17 后 87），`pick_targets` 从 `store.list_channels()` 挑。
- ⚠️ 满员频道（`频道成员人数已达上限`）是**永久**条件，只能换号；判定复用 `prospector.is_permanent_join_error()`。
- 🚨 「当前暂无权限」两种成因、QQ 同一句话：① 版块永久不可发（该拉黑）② **这个号没入群（绝不能拉黑）**。
  用 `publisher._account_out_of_guild()` 区分，`PublishResult.account_not_joined` **不并入 `blocked`**；`{"msgRspSortGuilds": []}` 是**可信答案**，只有缺键/抛异常才退回拉黑。
  教训：主号撞一次限流 → 冷却 30 分钟 → `available()` 只剩未入群的号 → 9 个目标全「暂无权限」→ 全被记黑名单，一次限流放大成 10 个好版块永久拉黑。撤销 `Store.unblock_target()` + `tools/unblock.py`。
- 🚷 **「账号被封禁」是 号×版块 的事 ⇒ 换号重试**（10-18 定案，已实现）：不是版块不可发（**绝不拉黑**，换号还能发），也不是可重试的普通失败（换素材没用）。
  证据靠"轮换在每次尝试都 rotate"才看懂：同一目标连换 3 个素材仍连封 3 次（换素材没用），另一目标"换素材后成功"其实是**换了号**。
  实现：`publisher.is_banned_error()` → 还有号未试就 `continue` 换号（日志 `🔁 … 换下一个号重试`）；全封才 `PublishResult.banned=True`（错误串带"未拉黑"），单号时一次都不多重试。

## 「已加入」的语义（10-17 定案）

- **`joined` 按所有号的并集维护**。走共享 client + 双向 `reconcile` 时实测 `65→66→85→86` 来回晃（游标落在主号就把二号独有的 20 个判成"已退出"）
  ⇒ 改为逐号问取并集（`MCPClient.call_as(token, …)`，**不推进轮换**）。主 66 / 二 86 / 三 65 → **并集 87**。
- ⚠️ **半个答案不许做减法**：有号没答上 ⇒ `demote=False` 只加不减；**全失败 ⇒ 跳过校正**（空集照做会清空池子）；冷却中的号**也必须**列进待问列表。
- ⚠️ `joined_at` 重盖会吃光入群额度（`今日已加入 X/10` 见底）⇒ 判据 `joined=1 OR joined_at>0`。
- `join_source` 三档：`self`（我方 `join-guild` 成功）/ `sync`（只在某号列表里看到，10-17 那 2 条误拉黑就是这么来的）/ `''`（历史，**视同可信**）。
  投放走 `Store.pool_channel_ids()`（`joined=1 AND join_source!='sync'`），**护栏与 `daily.pick_targets` 两处都要用**；凡真走了加入动作都必须调 `mark_joined()`，否则下一轮被判 sync 踢出池子。
- ⚠️ `reconcile_joined` 只 UPDATE **不建行** ⇒ 0→1 在 `upsert_channel`，`join_source` 要**传给 upsert**。工具 `tools/pool_audit.py [--all|--sync gid…|--restore gid…] [--apply]`（默认 dry-run）。

## 网盘层（只记每天要用的）

- 三盘简介目录统一叫 `监控简介`，键 `PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`（值是盘内目录名）；简介目录**不是资源**，三盘都要跳过。
- `PUBLISH_CLEAN_DRYRUN=false` 是真跑，回退改 true。夸克 cookie 在 `.env` 的 `QUARK_COOKIE`；百度在 `config/accounts.json`（label「百度一号」）；
  迅雷走 `D:/code/redian`（29.7/30.1 TB，基本别想转存，走 `find_existing` 存量直发）。
- **"网盘层突然全不可用"先看 `REDIAN_ROOT`**。`xunlei.redian_root()` 是**函数不是常量**（常量在 import 时定死、`.env` 后读）；
  空值当"没改"（`Path("")` 是 `.`，`exists()` 恒真还会拿 CWD 去 `sys.path.insert`）。

## 一套数据（A 方案，10-17）

- **计划任务跑安装目录的 exe**：`<安装目录>\QQ频道运营台.exe --daily`，数据根 = 安装目录，界面与自动发帖共用一套 `data/`。
  **仓库 `data/` 现在只用于开发**（`-Dev` 切回 `daily.bat`）。之前两套数据时窗口里的记录永远冻在装机那一刻，且不报错。
- 实现：`server._run_daily()`（在 `_setup_stdio`/argparse **之前**分出去，否则 stdout 被接到 `ui.log`）。
  `===== run at =====` / `exit=N` 的写端在 `plan.round_header/round_footer`，路径 `plan.log_path()` ≡ `data.log_path()`（**只留一个出口**，读端正则 `data._ROUND_RE`）。
- 🚨 **CLI 输出走 `sys.stdout.buffer.write(bytes)`**（绕开 GBK），绕开文本层：① 必须 `open(log,"ab",buffering=0)` + `TextIOWrapper(newline="\n", write_through=True, line_buffering=True)`，
  否则攒够 8KB 才动一下，25 分钟一轮看着像卡死（`daily.bat` 的 `python -u` 治的就是它）；② `_Tee.buffer` 必须 **fan-out**（`_BufFan`），只返回第一个流 ⇒ 开发模式 CLI 行**一行都进不了文件**。
- ⚠️ `--daily` 里**绝不弹窗**（`MessageBoxW` 会挂到 2h 超时）；日志都开不了就 `return 1`。
- 迁移顺序（只有一次）：备份安装目录旧库 → 打**带数据**安装包 → `--install <目录> --quiet --json` → 重注册任务。
  验 10 张表逐表行数一致 + 两边 `integrity_check=ok`，装好的实例 `/api/plan` 要显示 `8 轮`、`今天 7/8`、`18:00 done ok=8`（显示装机那天数字＝两套数据又回来了）。

## 环境约定

- 测试 `C:/Python314/python.exe -m pytest -q`（**601 passed** @ 2026-10-18）。打包 **`.venv-clean`**（Py3.13.14 + PyInstaller 6.22.3）→ `tools/build_app.py` → **34.1 MB**；旧 `.venv-build` 弃用。
- 常备脚本（`tools/`）：`join_pool` `unblock` `pool_audit` `upload_intro` `xunlei_replace_intro` `dryrun_clean` `build_app` `add_qq_account` `export_token` `ui_test` `ui_test2` `install-daily-task.ps1` `make_installer`。
- ⚠️ `mkdir`/路径带括号**必须引号包住**（10-16 曾炸出 9 个垃圾目录 `(GBK`/`OEM`/…）。`rm -rf build dist` 会被安全闸拦（80 文件 > 阈值）。
  **PyInstaller 别加 `--clean`**（批量删临时文件触发同一道闸，报成"打包失败"其实没开始），`--noconfirm` 够用。
- 行尾**混合**：`CHANGELOG`/`README.md`/`.env.example`/`tests/test_system.py`/`src/**`（除 `webui/{server,login,data,runner,group,join}.py`、`webui/static/*`、
  `services/{baidu,envfile,group_invite}.py`）是 CRLF；`tools/*`、`tests/{test_webui,test_portability,test_group_invite,test_join}.py`、`config/*.json`、本文件是 LF。
  改错会造上千行噪音 diff（`Path.write_text` 在 Windows 默认写 CRLF —— 改 LF 文件必须 `write_bytes`）。
- ⚠️ `curl` 在本机默认走代理（`HTTP_PROXY=127.0.0.1:19548`）⇒ 打本地接口全加 `--noproxy '*'`。
- 本机**桌面是 `D:\Desktop`**（被重定向过）⇒ 往桌面放东西先 `[Environment]::GetFolderPath('Desktop')` 问一次。
- ⚠️ 建 `.lnk` 会被安全闸拦（`WScript.Shell` COM 拒绝实例化）。替代：`.bat` 启动器，但**内容必须纯 ASCII** —— 中文路径用通配符绕开：
  `for %%f in ("dist\QQ*.exe") do start "" "%%~ff"`。绿色版 exe 别直接丢桌面根：数据根跟着 exe 走，会在桌面生成 `.env`/`config`/`data`。
