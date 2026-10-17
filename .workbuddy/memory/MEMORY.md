# qqqindao 长期项目笔记

## 网盘简介目录（需求方口径：发出去的资源必须带简介）

- **三盘统一叫「监控简介」**（2026-10-15 实测确认）：
  - 百度 `/监控简介` → `简介.doc`(2.98MB) + 三张宣传图
  - 迅雷 `监控简介` → `简介.doc`(2.98MB) + 三张宣传图
  - 夸克 `监控简介` → `热点监控第一时间获取.doc`(3.28MB) + 三张宣传图
    （夸克盘原本没有这个目录，只有 `监听宣传`，2026-10-15 补建）
  - 三张宣传图 = `招抖音代发小助手.jpg`、`网盘热点监控.jpg`、`招兼职代发日入200-500.jpg`
    ⚠️ 第三张百度/迅雷是**压缩版**（373KB，从夸克预览图转的），夸克原图 1.18MB —— 见下方"下载"段

## 上传能力（2026-10-15 从零实现）

- 三盘各一条链路，入口：`QuarkDrive.upload_file()` / `BaiduOwnClient.upload_file()` / `xunlei.upload_file()`；
  CLI：`python tools/upload_intro.py {quark,baidu,xunlei} <文件> [--name]`（传到该盘简介目录）。
- ⚠️ 夸克：真实上传 host 是 **`{bucket}.pds.quark.cn`**（pre 返回的 `upload_url=http://pds.quark.cn` **无 DNS 记录**）；
  PUT 完**必须**先做 OSS `CompleteMultipartUpload` 再 `finish`，否则报 `43001 complete file failed`。
- ⚠️ 百度：分片上传在 **`d.pcs.baidu.com`**（不是 pan.baidu.com）；precreate/create 是 form 编码 + bdstoken；单分片上限 4MB。
- ⚠️ 迅雷：`POST /drive/v1/files` 的 `upload_type` 必须是**整数 2**（UPLOAD_TYPE_FORM），字符串一律 `upload type error`；
  拿到 OSS 表单凭证后 `POST {form.url}`（multipart）返回 204 即成功。
- ⚠️ **`captcha_invalid` 的自愈靠 `xt._json()`，不是靠手动续签**（2026-10-16 修正上面那条旧结论）：
  `upload_file` / `_delete_with` 原来用**裸 `r.json()`**，于是响应体里那坨
  `{'error': 'captcha_invalid'}` 只是普通 dict，外层看不到"这是 captcha 过期"⇒
  `_with_captcha_retry` **永远不触发**。改用 `xt._json(r)`（它转成 `_CaptchaExpired`）即可自动续签重试。
  **症状**："迅雷上传/删除过一阵子就神秘失效"，容易被误读成"没有可用的删除原语"。
  ⚠️ 另外 `_with_captcha_retry(_once, cred)` 的**第二参 `cred` 必须传** ——
  续签要续**同一个号**的 captcha（redian 同日修过同款）。
- ✅ 迅雷**删除**原语（2026-10-16 补）：`DELETE /drive/v1/files/{id}` →
  `xunlei.delete_file / delete_many / delete_by_name`。
  `/drive/v1/files/trash` **不是**删除接口（POST 501 / DELETE file_not_found）。
  404/`file_not_found` 视作成功（否则 captcha 重试会卡在"已删掉的 id"上）。
  ⚠️ 迅雷上传**幂等** ⇒ 换图必须**先删后传**（`tools/xunlei_replace_intro.py`），否则静默 `skipped`。
  ⚠️ `clean_intro.XunleiCleanClient.delete_files` 仍**保持跳过** —— 原语有了，
  但"该不该删"是单独的口径决策，别顺手开。

## 夸克**下载**拿不到原图（2026-10-16 彻底确认）

- `file/download` 给的 `download_url` 一取就 **403 `RequestDeniedByCallback`**。
  把 URL 里的 `callback` 参数解开看：`callbackStage=before-execute` +
  `callbackUrl=https://drive-auth.quark.cn/outer/oss/checkplay` ——
  **OSS 在传输前会回调校验 referer/cookie/ip/x-ulrp**，纯 HTTP 客户端过不去
  （带 cookie、模拟浏览器全套头、加 `x-ulrp`、换 4 个域名，全试过）。
- `thumbnail` / `quick` → 401；分享下载 `sharepage/download` → 404 不存在；
  OSS `x-oss-process`（resize/quality/format，query 与 header 两种）→ **服务端直接忽略**；
  `sp` 被签名锁死（改任何值 412）。
- 唯一能拿到的是 **`preview_url`**：1000×1755 webp ≈ 120KB。
- ⚠️ **要原图只能让用户发**。本机也没有副本（搜过 21313 张图）。
- ✅ 好消息：这张 preview 的二维码 **zbar 一次就解出**（`qm.qq.com/q/...`，QQ 加好友码）。
  ⚠️ **QQ 码用微信扫不出来**，必须用 QQ 扫 —— 排查"扫不出"先问这句。
- ⚠️ OpenCV 的 `QRCodeDetector` 对**圆点式彩色码 + 中间 logo** 识别差，
  解不出**不代表图糊**；判断可扫性要用 zbar。
- 配置键：`PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`，口径是**盘内目录名，不是路径**。
- ⚠️ **`PAN_INTRO_XUNLEI_DIR` 留空 = 迅雷整圈素材发不出去**：`_intro_ids()` 返回空 ⇒ `share_existing` 按口径拒绝建链，
  日志表现为一整片「建链失败: 简介取不到」。**表面像"没素材"，实际是静默瘫痪**，排查时要先看这里。
- ⚠️ 百度 `list_dir` **只认绝对路径**（`/监控简介`），裸目录名必失败。`clean_intro.BaiduCleanClient._resolve_intro_path()` 负责名字→路径解析。

## 发布节奏（实测）

- ⚠️ **`ok=0` 的排查顺序（2026-10-16 定案，别再按旧顺序）**：
  ① **`not_joined` / 入群覆盖** —— 首要！`qq-accounts --joins` 一查就知道；
  ② **建链失败**（按原因分组，我方配置标 🔥）；
  ③ 才是 `rate_limited`。
  教训：783 次"简介取不到"被当成限流、以及 10 条"暂无权限"被当成版块不可发，
  都是**跳过①/②直接看③**造成的误判。
- **白天是账号级风控窗口**（旧结论，已被上方修正过）：10-14 白天 5 轮 rate_limited 5~6、ok=0；10-13 21:00 rate_limited=7。
- **夜里有量**：10-15 00:00 那轮 rate_limited=0、ok=5。出量只在夜间窗口，别跟白天较劲。
- 每日 **8 轮**：北京 00/03/06/09/12/15/18/21 点（2026-10-16 从 6 轮/4h 调来），计划任务名 `qqqindao-daily`。
  任务定义备份在 `.backup_qqqindao-daily.xml`。
- ⚠️ **排查顺序：先看建链失败原因，再看 rate_limited。** 建链失败已按原因分组汇总，
  「我方配置/凭据」标 🔥、「平台侧」标 ·。历史教训：783 次"简介取不到"被当成白天限流，
  据此把频率改错好几轮，真根因（一个空配置）却没被发现。
- ✅ `WakeToRun` 已于 2026-10-16 改为 **true**（之前 false，导致 10-14/10-15 连续两天错过 04:00/08:00 两轮）。
  `StartWhenAvailable=true` 只在开机后**补跑一次**错过的轮次。
- ⚠️ **没有开机自启动**：该任务只有 6 个 CalendarTrigger，**0 个开机/登录触发器**。
  （启动文件夹里的 `RedianMonitor_AutoStart.vbs` 是 redian 的看门狗，与本仓库无关。）
- ⚠️ 别把"白天发不出去"当铁律：10-14 白天的限流其实是**迅雷建链全失败 → 反复换素材重试**撞出来的。
  修好 `PAN_INTRO_XUNLEI_DIR` 后（10-15）三轮白天都是 ok=5、限流 0。**先看建链失败数，再看限流。**

## Layer 2（网盘文件层「去引流 + 加简介」）

- ✅ `PUBLISH_CLEAN_DRYRUN` 已于 2026-10-16 翻 **false**（真正执行删引流 + 复制简介）。
  翻前复核：投放自带 dry-run 连续 7 轮 0 删除；全日志 27 处「将删除」全在 10-15 00:00
  那一轮且删的是我们自己的招代发图（当夜已修 promo）。想回退改回 true 即可。
- ⚠️ **百度「加简介」的唯一通路是建链时并进分享，不是复制进目录**（2026-10-16 定案）：
  盘内复制 `opera=copy` 路由本来就是死的（redian 10-10 实测 6 种参数全 errno=2、
  自转存也被挡）。`BaiduOwnSource.pool()` 把简介路径并进 `share_paths` 的 path_list，
  混合「资源目录 + 4 个简介文件」实测 errno=0 且分享页元数据确认 5 项全在内。
  `BaiduCleanClient.copy_supported=False` —— 别再去试盘内复制。
- ⚠️ **简介目录 `监控简介` 不是资源**：它能通过 `looks_like_resource`，三个盘都跳过它
  及其内容（夸克/迅雷跳过同名目录，百度按路径前缀跳目录+下探出的简介文件）。
  测试实测抓到过 `简介.doc` 被选中建链 —— 之前没发生只是还没被轮到。
- 强模式删除（promo.STRONG_PATTERNS，剥括号后判）；弱模式只报告不删。
- ⚠️ **`promo.PROTECT_NAMES`（静态兜底）现在是 3 个**：`简介.doc`（百度/迅雷简介）、
  `热点监控第一时间获取.doc`（夸克简介）、`招兼职代发日入200-500.jpg`（**我们的招代发图**）。
  加入后两个的理由：STRONG_PATTERNS 里有 `代发日入`，会误伤它们；而"运行时从简介目录现取名单"那层保护
  在凭据故障时会凭空消失，**必须**同时写死（已有回归测试钉住：intro_items 为空时也不能删它）。
- ⚠️ **判引流前先分清"我们自己的业务词"**：`招兼职代发日入200-500.jpg` 曾被我误判成别人的引流图 ——
  它其实是我们的招代发图（2026-10-15 需求方纠正）。STRONG_PATTERNS 里整组「代发」
  （招代发/代发兼职/代发助手/代发赚/代发日入）都可能是我们自己的词，**动删除前先确认归属**。
- **已知边界**：`PROTECT_NAMES` 里的 `简介.doc` 会顺带保护**别人的**简介（别人也常用这个名字），
  于是目录里可能两个简介共存。仅凭文件名分不出归属，口径待定。
- 迅雷的「加简介」在 `xunlei.share_existing()` 内部完成（复制进目录，失败回退并进分享清单，
  不会静默丢简介）；迅雷「去引流」仍降级为跳过（无验证过的删除原语）。
- 只读预览工具：`python tools/dryrun_clean.py {quark,baidu,xunlei} <目录名>`（强制 dry-run）。
  百度侧不传 `--cookie` 时自动读 `config/accounts.json` 第一个账号（2026-10-16 修，原来直接 traceback）。

## 多 QQ 发帖号（`config/qq_accounts.json`）

- ✅ **2026-10-16 三个号全部到位**（主号 token / 二号 token2 / 三号 token3），
  三份 token 指纹两两不同（sha8 `006378d7`/`29f95c50`/`2188eec0`），
  `qq-accounts` 显示「共 3 个号、可用 3 个、幽灵 0」，轮换序列 `主→二→三` 循环。
- ⚠️ **凭据管理器是单条目** `qq-cli:token` ⇒ 登录新号会**覆盖**旧号，
  必须"登一个→导出一个"，三个号分三次扫码。`login --json` 先出二维码（含 base64 PNG +
  落盘 `~/.qqcli/login-qrcode.png`，有效期 599s），用户扫完再 `login poll-token --json`
  （轮询最多 10 分钟）→ `tools/export_token.py --out <路径>`。
- ⚠️ **验证 token 别只看文件存在**：`_read_token_file()` 非空只说明文件在。
  真验证要用该 token 调一次只读接口（如 `client.call("get-my-join-guild-info", {})`），
  三个号各调一次全过才算数。
- ⚠️ `account_pool` 挂在 **client** 上（`build_client` 里 `client.account_pool = pool`），
  **不是挂在 app 上** —— `build_app()` 里查 `app.account_pool` 会得到 None，别误判"没挂载"。
- 加号工具：`python tools/add_qq_account.py <别名> <token名>`（裸名自动补 `~/.qqdrive/`），
  或一键 bat `tools\add_qq.bat <别名> <token名>`（扫码→导出→登记三步合一；
  **bat 内容保持纯 ASCII**，中文别名只走命令行参数 —— 2026-10-16 踩过：bat 里写中文
  被 cmd 按 GBK 读成乱码）。
  每个新号用户只需跑一条 bat。⚠️ **不要让用户在聊天里贴 QQ 号/密码/token** ——
  系统要的是 token 文件，扫码只能本人做。
- 2026-10-16 确认用户共有 **3 个号**（主号+二号+三号），**三个都已扫码导出完毕、全部可用**。
- ⚠️ **「幽灵号」陷阱（2026-10-16 修，与迅雷留空同源）**：`QQAccountPool.load()` 原来只判
  `token_file` 字段非空、**不判文件在不在** ⇒ 配了号没导出 token 时，`rotate()` 每次发帖前推进，
  落到它就抛 AuthError，**每隔一次发帖失败一次**，比单号还差。现在取不到 token 的号判幽灵号：
  不计数、不占轮换位；CLI `qq-accounts` 会把「配了但 token 取不到」的号连路径点出来（不静默）。
- 撞限流立即冷却（MAX_FAILS=1，30 分钟），冷却期换号；单号时整套逻辑不介入（设计如此）。
- 链路已端到端验证：轮换交替、provider 取号、get() 不推进、15:00 轮多账号循环 3 组合正常取材。
- 🚨 **发帖的第三个前提：这个号得在目标频道里**（token 有效 ≠ 能发帖）。
  2026-10-16 实测：只有主号加过频道（`Prospector` 走共享 client，token 是当前游标），
  二号/三号从没加入 ⇒ 21:00 轮 `ok=0`。
  **自查：`python -m qqdrive qq-accounts --joins`**（逐个探测对投放池的覆盖度，
  单号模式也能用）。这个诊断上线当天就抓到**主号自己也只有 65/66**。
  **补齐：`python tools/join_pool.py <token>`**（25s 间隔，可断点重跑）。
- ⚠️ **投放池 ≠ config 白名单**。护栏 allowed = `config 30 ∪ 台账 state=ok 15 ∪ 已加入 65`
  = **66 个**（`app.build_app` 里那条并集），而 `pick_targets` 从 `store.list_channels()`
  挑 —— **只补 config 那 30 个不够**，剩下 36 个照样发不出去。
- ⚠️ **满员频道是死结**：`频道成员人数已达上限` 是**永久**条件（全网谁都加不进），
  实测满员频道里**只有老号在** ⇒ 这类目标对非主号不可达，只能靠换号重试兜。
  判定复用 `prospector.is_permanent_join_error()`，别自己写关键词。
- 🚨 **「当前暂无权限」有两种成因，QQ 给的是同一句话**：
  ① 版块永久不可发（该拉黑）② **这个号没入群**（**绝不能拉黑**）。
  2026-10-16 的因果链：主号撞一次限流 → `MAX_FAILS=1` 冷却 30 分钟 →
  `available()` 只剩两个未入群的号 → 剩下 9 个目标全「暂无权限」→
  **全被记黑名单**（21:14–21:20 共 10 条，其中 6 个当天还发成功过）→ `ok=0`。
  **一次限流被放大成 10 个好版块的永久拉黑。**
  现在用 `publisher._account_out_of_guild()` 判：按"当前号在不在该频道"区分；
  新增 `PublishResult.account_not_joined`（**不并入 `blocked`**），rollout 单列 `not_joined`。
  ⚠️ `{"msgRspSortGuilds": []}` **是可信答案**（= 这号一个频道都没加，三号就是这样），
  **不是**"查不出来"；只有响应缺键/抛异常才退回原行为（拉黑）。
- ⚠️ **黑名单必须有撤销通道**：`Store.unblock_target()` + `tools/unblock.py`（带 dry-run）。
  已撤销 2026-10-16 那 10 条误判（41 → 31）。撤销安全 —— 修好的判定下一轮会重新评估。
- ⚠️ **`publish()` 现在对每个号各试一次**（`tries = len(pool) or 1`；单号时行为逐字不变）。
  号进不了这个频道不代表别的号不行 —— 不换号 = "轮到新号时这个目标本轮必然发空"。
- ⚠️ **日志回调属性不能叫 `self._log`** —— `Publisher` 已有 `_log(res, draft)` 方法，
  属性会盖掉它，实测报 `'NoneType' object is not callable`。用的是 `_notice`。
- ⚠️ **计划任务不会并发**：`MultipleInstancesPolicy=IgnoreNew`（上一轮没完新的不启动）、
  `ExecutionTimeLimit=PT2H`。轮内 30s/条、轮间 3 小时。**别为"并发"改频率。**

## 「已加入」的语义（2026-10-17 定案，多号之后才暴露）

- **`joined` 必须按"所有号的并集"维护，不能用单号视角。**
  `sync_joined()` 原来走共享 client（= 当前轮换游标那个号）+ `reconcile_joined()`
  双向校正 ⇒ 拿**某一个号**的列表当全量真相。实测「云端报告已加入」一路
  `65 → 66 → 85 → 86`：游标落在二号是 86，落在主号就把二号独有的 20 个判成"已退出"，
  下一轮再并回来。护栏 `allowed`（config ∪ 台账 ∪ 已加入）跟着一起 66↔86 晃。
- ✅ 现在 `sync_joined()` **逐个号问一遍取并集**（`MCPClient.call_as(token, ...)`，
  **不推进轮换**）。真实校验：主号 66 / 二号 86 / 三号 65 → **并集 87**。
- ⚠️ **半个答案不许做减法**：有号没答上 ⇒ `reconcile_joined(..., demote=False)` 只加不减；
  **所有号都失败 ⇒ 完全跳过校正**（空集照做会把整个池子一次清空）。
  ⚠️ 冷却中的号也**必须**列进待问列表 —— 预先过滤会让 `complete` 在并集不完整时成立。
- ⚠️ **`joined_at` 的重盖会吃光入群额度**：频道在 66↔86 之间荡时，每并回来一次就被记成
  "今天加入的" ⇒ `今日已加入 X/10` 见底。判据已改成 `joined=1 OR joined_at>0`。
- **`channel.join_source` 三档**：`self`（我方 `join-guild` 成功）/ `sync`（仅"在某个号的
  列表里看到"）/ `''`（历史数据，**视同可信**，不静默缩池）。
  投放走 `Store.pool_channel_ids()`（排掉 `sync`），护栏与 `daily.pick_targets` 两处都要用。
  ⚠️ **凡是真的走了加入动作的路径都必须调 `mark_joined()`**，否则下一轮被判成 `sync` 踢出池子
  （`tools/join_pool.py` 已补）。
- ⚠️ **`reconcile_joined` 不建行**（只 UPDATE）—— 0→1 那一刻发生在 `upsert_channel` 里，
  所以 `sync_joined` 要把 `join_source` **传给 upsert**，不能只传给 reconcile。
- `sync` 档的来源就是"各账号的个人订阅"：相亲交友群、C 语言技术群、各高校论坛…
  2026-10-17 那 2 条 `当前暂无权限` 黑名单（`84269661635401615`、`71059801639571581`）
  全是这么来的。工具：`python tools/pool_audit.py` / `--sync <gid…>` / `--restore <gid…>`（默认 dry-run）。

## 本地运营台（图形界面，2026-10-17 从零封装）

- 形态：**本地 Web 控制台 + 单文件 exe**（绿色版）。源码跑 `python -m qqdrive.webui`；
  打 exe `python tools/build_app.py` → `dist/QQ频道运营台.exe`（10.8 MB, onefile --console）。
  面板：概览 / 最近 8 轮（含按号）/ 三个号状态 / 投放池（移出·放回）/ 黑名单撤销 /
  台账 / 增量日志 / 日报 / 一键跑一轮。测试 **464 passed**。
- **数据根 = exe 所在目录**（`sys.executable` 的父目录），`main()` 先 `os.chdir` 再
  `load_config()` —— `DB_PATH`/`DAILY_REPORT_DIR` 全是相对路径。
  ⚠️ onefile 运行时 `__file__` 在 `%TEMP%` 解包目录，拿它当根会把数据写丢。
- ⚠️ **打包后不许裸 `print` 带 emoji**：GBK 控制台抛 `UnicodeEncodeError`，且发生在
  `main()` 里 ⇒ **服务还没起来就退出**，双击只看到窗口一闪。统一走 `server._say()`。
- ⚠️ **`write_report()` 是按天单文件**（`data/daily/YYYY-MM-DD.md`）⇒ 手动补跑必须写
  `data/daily/manual/`，否则覆盖计划任务那一轮的日报（已踩，09:00 那份被冲掉过）。
- ⚠️ 日志增量读要在**字节**层切整行；按字符算偏移在 CRLF/UTF-8 下会错位（"隔几行掉一句"）。
- ⚠️ `rounds()` 必须按 `=== [阶段] ===` 切：采集阶段的 `✅ 频道名: 新帖 N` 与发帖成功同形，
  只看 ✅ 会把 9 条数成 18 条（已钉测试）。
- 写接口 CSRF：`X-QQ-Token`（页面注入的随机令牌）+ Origin 校验；只绑 `127.0.0.1`。

## 环境 / 约定

- 测试：`C:/Python314/python.exe -m pytest -q`（**454 passed** @ 2026-10-17）。
- 常备诊断脚本（`data/` 下）：
  `tools/join_pool.py <token> [间隔]`（按**完整投放池**补入群）、
  `tools/unblock.py [--apply]`（撤销黑名单，默认 dry-run）、
  `_xunlei_promo.py {list,put}`（迅雷简介目录换图，先删后传）。
  `tools/pool_audit.py [--all] [--sync <gid…>] [--restore <gid…>] [--apply]`（投放池审计/改来源）。
  只读预览：`tools/dryrun_clean.py {quark,baidu,xunlei} <目录名>`。
- 夸克 cookie 在 `.env` 的 `QUARK_COOKIE`；百度 cookie 在 `config/accounts.json`（label「百度一号」）；迅雷走 `D:/code/redian` 的凭据。
- 盘的容量：迅雷已 29.7/30.1 TB，基本别想转存，走 `find_existing` 存量直发。
- 2026-10-16 已清理项目顶层 9 个误建空目录（`(GBK`/`OEM`/`UTF-8`/`codepage`/`here)`/`in`/`not`/`parses`/`the`），
  是某次 shell 命令没给括号加引号炸出来的。以后 `mkdir`/路径带括号**必须引号包住**。
