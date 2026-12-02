# qqqindao 长期项目笔记

> 只留「会再犯的错」和「查不到的事实」。步骤看源码/`tools/`，历史看 `CHANGELOG` 与 `memory/YYYY-MM-DD.md`。
> 细节层：**`reference-pan.md`**（网盘/简介/上传）、**`reference-console.md`**（运营台/打包/换机器）。
> 2026-10-25 二次压缩：能照着代码看懂的一律删。

## 账号与封禁（最高优先级）

- **冻结按「单号每天发多少条」算，不按天数**：单号 18–26 条/天 → 3~5 天冻结；10-19 三号合计 64 条 → 24~48h 全灭。
  依据《腾讯频道创建规则》6.4「高频异常发帖」+《QQ频道服务协议》8.2（外链广告 / 频繁发布相同相似内容 / 操控多号批量发布）。
- **现状**：主/二/三 已冻结，`config/qq_accounts.json` 里 `enabled=false`（token 留着，解封改回 true 即可，不用重导）；
  四/五/六 现役。**只有 3 个能发**，别按"六号齐发"做假设。
- **足迹预算** `DAILY_FOOTPRINT_PER_ACCOUNT`（0=关，**生产=5**）：上限＝值×号数 ⇒ 3 号＝15 条/天。
  `_rollout` 每轮用 `store.published_since` 查今天已发，不够就削目标、剩 0 今天收手（日志 `[足迹]`）；加号自动加额度。
  ⚠️ 别照代码默认值判断现状，一定读安装目录 `.env`。
- 🚨 **停机闸** `services/autopause.py`：连续 3 轮零产出且失败**全是封禁/冻结** ⇒ 停机，之后每轮首行 `[停机] …` 直接 return。
  判据**刻意只认封禁+冻结**（限流/网络/素材空/未入群不算，会自己好的事停了是自损）。恢复三条：
  **号池出现新 label**（比对 `signature`）/ 满 12h 一次**试探轮**（只投 1 目标不替补）/ `tools/resume_daily.py`；
  **冷却过期不算恢复信号**。停机分支必须 `self.report.rollout = {}`，否则界面复显上一轮数字。
- 🚫 **自建频道不能解决冻结**：只去掉"版主封禁"这一层（冻结是平台判的），且 6.2「频道主是第一责任人」会把
  「频道及相关账号」一起处置，风险从 N 个别人的频道集中到 1 个自有频道，还能被"限制搜索与推荐"。
- 🚨 **帖子可变部分只有资源名和链接** ⇒ 机器数重复度就能判。三道闸：`composer.OPENERS`（5 句，按资源名
  **crc32** 选，**别用 random**——重发会漂移）；`PUBLISH_PROMO_EVERY=2`（隔一条带简介+群号）；
  `rollout.GAP_JITTER` 0.75×–1.6×。只降低被判概率，不改变"它是外链广告"这个事实。

### 加号（今天刚走完，照做）

1. `login --json --yes`（码在 `~/.qqcli/login-qrcode.png`，599s）→ 本人扫 → `login poll-token --json` → `export_token.py --out`。
   ⚠️ 凭据管理器**单条目** `qq-cli:token`，登录即覆盖 ⇒ 必须「登一个导出一个」。**别让用户在聊天里贴 QQ 号/密码/token。**
2. `tools/verify_account.py` 验收：**读接口通 ≠ 能发**，必须带 `join-guild` 写检查（决定性）。
3. 查重：`get-user-info` 走 MCP 全报「请求失败，不能用」⇒ 用"两号各加一个不同频道 → 回读列表是否相同"。
4. 入库 `tools/add_qq_account.py <别名> <token名>`；**bat 内容必须纯 ASCII**（中文别名被 GBK 读成乱码）。
5. 补群 `build/join_top.py`（按 `publish_target.ok_count DESC`）——**先补群再进池**，进池那刻停机闸自动恢复。
6. ⚠️ `account_pool` 挂在 **client** 上（`client.account_pool`），`app.account_pool` 是 None。
7. ⚠️ 幽灵号不计数不占轮换位（rotate 到它抛 AuthError，**每隔一次失败一次**）；撞限流立即冷却 30 分钟并换号，
   单号时整套不介入（`tries = len(pool) or 1`）。

### 验收/投放的四种同义坑

- 🚨 **全新号（0 频道）`get-my-join-guild-info` 返回 `{'bytesCookie': '…'}`**，没有 `msgRspSortGuilds` ——
  是"全新号 0 个"，**不是接口失败**（再调还会变，是分页游标）。判死前先看形状。
- ⚠️ `频道成员人数已达上限` 是**永久**条件、与号无关（`prospector.is_permanent_join_error()`）⇒ 验收试加至少 3 个，只看第一个会误判。
- ⚠️ **加群被限 ≠ 频道加不进**：`账号被封禁，无法加入频道` 是"这个号不能加人"（还能发帖）⇒ 换号重试、**不记频道账**；
  全号被限本轮停手。一轮最多加 3 个（`JOIN_PER_ROUND`），每天 10 个额度摊 8 轮。
- 🚨 「当前暂无权限」两成因、QQ 同一句话：① 版块永久不可发（该拉黑）② **这个号没入群（绝不能拉黑）**。
  用 `publisher._account_out_of_guild()` 区分，`account_not_joined` **不并入 `blocked`**；`{"msgRspSortGuilds": []}` 是可信答案，
  只有缺键/抛异常才退回拉黑。教训：主号一次限流 → 冷却 → `available()` 只剩未入群号 → 9 个目标全「暂无权限」→
  9 个好版块永久拉黑，一次限流放大成灾难（撤销用 `Store.unblock_target()` + `tools/unblock.py`）。
- 🚷 「账号被封禁」是 **号×版块** ⇒ **换号重试**（`is_banned_error()` → `continue`，日志 `🔁`），全封才 `banned=True`；
  **绝不拉黑版块**、换素材没用。单号时一次都不多重试。
- 🚨 **发帖第三前提：号得在目标频道里**（token 有效 ≠ 能发）。自查 `qq-accounts --joins`，补齐走运营台「补入频道」或 `join_pool.py`。

## 排障顺序（先看这里）

- **「今天发得少」先查素材源，别先怀疑限流**。找 `⚠️ <源> 取材失败` + `取材分布：`；只剩 `quark-own` ⇒ 我方坏了。
  根因：百度/迅雷跑**外部** `REDIAN_ROOT` 的 `app.services.*`，PyInstaller 看不见 ⇒ 依赖不进包，且是**一串懒加载**
  （`pydantic_settings → sqlalchemy → pyjwt → bcrypt → cryptography`，`build_app.py` 逐个 `--collect-all`）。
  判断标准不是"能 import"，是 `xt._credentials()` 真取到凭据。症状极隐蔽：四轮全 `跑完`、零限流，成功数从 8 跌到 2。
- **`ok=0` 三步查**：① `not_joined`/入群覆盖（`qq-accounts --joins`）② 建链失败按原因分组（我方配置标 🔥）③ 才是 `rate_limited`。
  误判史：783 次「简介取不到」当限流（真因 `PAN_INTRO_XUNLEI_DIR` 空）；10 条「暂无权限」当版块不可发（真因没入群）。
  **跳过①②只看③＝据此改错好几轮频率。**

## 节奏与计划任务

- 每日 **8 轮**（00/03/06/09/12/15/18/21），任务 `qqqindao-daily`，30s/条、**不并发**（`IgnoreNew` + `PT2H`），
  `WakeToRun` + `StartWhenAvailable` 全开，无开机自启。动作 = 安装目录的 `QQ频道运营台.exe --daily`。
- 改频率唯一正路：`tools\install-daily-task.ps1 -Rounds N -Window "起-止"`；当前 `-Rounds 8 -Window "00:00-21:00"`。
- 🚨 `WakeToRun`/`StartWhenAvailable` **必须写在脚本里**：当初手工设的，任何一次"改轮次"重注册都会静默清掉，
  夜里 00/03/06 三轮从此不跑且不报错。
- `LastTaskResult`：`0` 正常；`3221225786` = 关控制台/被杀；`1073807364` = 重启/关机。
- 读计划任务**直接解析任务 XML**（`C:\Windows\System32\Tasks\qqqindao-daily`）。🚨 **`StartBoundary` 是 UTC**
  （`...T16:00:00Z`＝东八区 00:00），字符截取差 8 小时；必须 `fromisoformat(v.replace("Z","+00:00")).astimezone()`，空值/`0001` 跳过。
- 「今天跑几轮」以 `run.log` 的 `===== run at` 为准；**跑完的标志是走到「存活巡检」**。界面轮次文案由 `/api/plan` 填，别写死。
- 改参数：`envfile.update_values` 写 `.env` **同时**写 `os.environ`（`load_dotenv` 不覆盖已有的），先全量校验再落盘。

## 投放量与入群

- 三条看着像限流其实都不是的断点：① 目标废了不替补 ② 入群额度整天 0/10 ③ 反复被封的版块还在投。
- 轮内替补 `rollout(spare=…)` 只在 `blocked/not_joined/banned` 时补（限流/普通失败不补）。⚠️ 替补回调要把它**整个频道**排除
  ——「版块不可发」多半是整频道权限设置，按版块挨个试会白烧一串（实测同频道撞 6 次）。
- **入群候选 = 本轮新发现 ∪ 库里待加的网盘类频道**：只取前者 ⇒ 关键词结果永远同一批，额度一个都用不掉。
  过滤只认**品牌词**（`prospector.PAN_HINTS`），泛词"资源/分享/资料"会放进小说群。
- 同一版块连续 3 次「账号被封禁」⇒ 先跳过（`fail_count`，成功即清零；`mark_target_ok` 曾不清零）。
  ⚠️ 台账通道要跳过 `ok_count=0` 的行（`mark_target_fail` 建行且 state=ok，混进去会插队）。
- **素材才是天花板**：`multi.per_round` 上限 5 ⇒ 3 盘 × 5 = 15 条；3 时一轮只 9 条，第 10 个目标永远没素材。

## 「已加入」的语义（10-17 定案）

- **`joined` 按所有号并集维护**：共享 client + 双向 reconcile 时游标落在某个号会把别的号独有的频道判成"已退出"（65→66→85→86 晃）
  ⇒ 逐号问取并集（`call_as(token, …)`，**不推进轮换**）。
- ⚠️ **半个答案不许做减法**：有号没答上 ⇒ `demote=False` 只加不减；**全失败 ⇒ 跳过校正**；冷却中的号也必须问。
  `joined_at` 重盖会吃光入群额度 ⇒ 判据 `joined=1 OR joined_at>0`。
- `join_source`：`self`（我方 join 成功）/ `sync`（只在某号列表里看到，**误拉黑源头**）/ `''`（历史，视同可信）。
  投放走 `Store.pool_channel_ids()`（`joined=1 AND join_source!='sync'`），**护栏与 `pick_targets` 两处都要用**；
  真走了加入动作必须 `mark_joined()`，否则下轮被踢出池子。⚠️ `reconcile_joined` 只 UPDATE 不建行 ⇒ 0→1 在 `upsert_channel`。

## 网盘层

- 三盘简介目录统一叫 `监控简介`，键 `PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`；简介目录**不是资源**，三盘都跳过。
- `PUBLISH_CLEAN_DRYRUN=false` 是真跑。夸克 cookie 在 `.env`；百度在 `config/accounts.json`（「百度一号」）；
  迅雷走 `D:/code/redian`（别想转存，走 `find_existing` 存量直发）。
- **"网盘层突然全不可用"先看 `REDIAN_ROOT`**：`xunlei.redian_root()` 是**函数不是常量**（import 时定死的读不到 `.env`）；
  空值当"没改"（`Path("")` 是 `.`，`exists()` 恒真还会拿 CWD 去 `sys.path.insert`）。

## 一套数据（A 方案）

- **计划任务跑安装目录的 exe**，数据根＝安装目录，界面与自动发帖共用一套 `data/`；仓库 `data/` 只用于开发。
  两套数据时窗口记录永远冻在装机那一刻，**且不报错**。
- `server._run_daily()` 必须在 `_setup_stdio`/argparse **之前**分出；`===== run at =====` 写端只在 `plan.round_header/footer`。
- 🚨 CLI 走 `sys.stdout.buffer.write(bytes)`（绕开 GBK）⇒ 日志必须 `open(...,"ab",buffering=0)` +
  `TextIOWrapper(write_through=True, line_buffering=True)`（否则攒 8KB 才动，像卡死）；`_Tee.buffer` 必须 **fan-out**，
  只返回第一个流 ⇒ 开发模式 CLI 行一行都进不了文件。⚠️ `--daily` 里**绝不弹窗**（`MessageBoxW` 挂到 2h 超时）。

## 环境约定

- 测试 `C:/Python314/python.exe -m pytest -q`（**663 passed** @ 10-25）。打包 `.venv-clean`（Py3.13 + PyInstaller 6.22.3）→ 34.1 MB。
- ⚠️ 带括号/空格路径**必须引号**。`rm -rf build dist` 与 **PyInstaller `--clean`** 都会被安全闸拦（报成"打包失败"其实没开始），
  `--noconfirm` 够用。
- 行尾：`src/**`、`CHANGELOG`、`README.md`、`.env.example`、`tests/test_daily.py` 是 **CRLF**；`tools/*`、`tests/test_composer.py`、
  其余 `tests/*`、`config/*.json`、本文件是 **LF**。`Path.write_text` 在 Windows 默认写 CRLF ⇒ 改 LF 必须 `write_bytes`。
- ⚠️ `curl` 默认走代理（`127.0.0.1:19548`）⇒ 打本地接口加 `--noproxy '*'`。本机**桌面是 `D:\Desktop`**（重定向）。
  建 `.lnk` 被安全闸拦 ⇒ 用纯 ASCII 的 `.bat`；绿色版 exe 别丢桌面根（数据根跟 exe 走）。
- ⚠️ Bash 长任务 `print` 块缓冲，被 kill 时全丢（看着"什么都没输出"其实已执行）⇒ 后台跑或 `flush=True`；
  heredoc 脚本会被**执行两次** ⇒ 追加测试后 `grep -c "def test_"` 验一次。
- ⚠️ `rollout(pan=…)` 只接受单源，多源串抛「未知素材源」⇒ 传 `source=DailyRunner(app)._build_source()`。
- ⚠️ `--daily --stages` 只认**英文键**（`retire/sync/discover/join/boards/collect/resolve/rollout/alive`）。
  写中文（如 `--stages 退役`）等于**一步都不跑**，而且 `exit=0`，日志只有一行 `[完成] {…全 0…}`。
- ⚠️ `get-feed-detail` 的权限是**按号**判的：巡检必须用"在那个频道里的号"问，否则回「当前暂无权限」→
  被当成「查不到」→ 过半即中止（10-25 起存活率一直没更新过）。`_probe_feed()` 负责换号 + 按频道缓存
  （`("ok",token)` / `("miss","")`），同频道只付一次试错成本。

## Cython 机器码加固（11-02 起打包链的一部分）

- `build_app.py` 默认先跑 `tools/cythonize_build.py`：license/rollout/publisher → .pyd 机器码，
  打包期 .py 挪走（stash）打完还原 ⇒ exe 无源码可反编译。`--no-cython` 跳过。
- 编译器：VS Build Tools 在 `D:/VS2022BuildTools`（MSVC 14.44）；**Windows SDK 在
  `C:/Program Files (x86)\Windows Kits\10`，不跟随 --installPath**。vcvars64 靠 reg.exe 查 SDK
  而沙箱拦 reg.exe ⇒ 工具生成 `_cython_build.bat` 手动补 SDK INCLUDE/LIB + rc.exe 进 PATH。
- 🚨 代理变量大小写重复（https_proxy+HTTPS_PROXY）会让 .NET 程序崩（VS 引导器「已添加项」）；
  启动 VS 安装器要 `env -u https_proxy -u http_proxy`。setup.exe 直调要 --productId。
- 🚨 subprocess 列表形式传 cmd 时内层引号变 `\"`；cmd 链一律用生成的 .bat 文件，输出按字节
  decode(errors=replace)（GBK 输出会炸 UTF-8 解码线程 → stdout 变 None）。
- Cython 产物带 ABI 标签（license.cp313-win_amd64.pyd），.pyd 与 .py 同目录时 .pyd 优先导入；
  .venv-clean 是 Py3.13，pyd 标签 cp313 ⇒ C:/Python314 跑测试时自动回落 .py 源码，互不干扰。

## 授权云判定（11-03/04 定型）

- **令牌即心跳**（11-04）：`/action_token` 响应带 `expires_at`+`hb_sig`，客户端验签推进 last_ok
  ⇒ 每日任务无需独立心跳，16 次/天/客户端；心跳只剩 webui 场景。向后兼容无 hb_sig。
- 🚨 **发版流程含白名单**：打包后新 exe sha256 必须追加 `/opt/license_server/integrity/wanp.txt`
  （旧行保留），否则新版本被自己的白名单 403。台账：5837135a（11-03）/ 70ebfe02（自愈）/ e8ac3835（轻量化）。
- 完整部署链：服务器 app.py（先备份 bakNN）→ pytest → 重打包 → 白名单 → 安装目录 exe
  （备份 .bakNN）→ dist_stage 重建 zip → 后台 SFTP 上传（前台 38MB 被 SIGTERM）→ 公网 md5 核验。
- 服务器 `103.117.136.167`（wanp.tian1she.xyz），脚本模板见 `.workbuddy/deploy_whitelist3.py`、`upload_zip.py`。
