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
  拿到 OSS 表单凭证后 `POST {form.url}`（multipart）返回 204 即成功。撞 `captcha_invalid` 时
  `_with_captcha_retry` 挡不住，要先 `xt._renew_captcha()` 再传。

## 夸克**下载**目前拿不到原图

- `POST /1/clouddrive/file/download` 返回的 `download_url` 一取就 **403**
  `RequestDeniedByCallback / require login [auth expired]`（OSS callback 要登录态，cookie 不管用）；
  `file/quick?fid=` 是 401。
- 唯一能拿到的是响应里的 **`preview_url`**（webp，分辨率与原图一致，但被压过）。
- 2026-10-15 补图就是拿它转 jpg 用的 —— 尺寸够但**画质有损**。要原图只能让用户发。
- 配置键：`PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`，口径是**盘内目录名，不是路径**。
- ⚠️ **`PAN_INTRO_XUNLEI_DIR` 留空 = 迅雷整圈素材发不出去**：`_intro_ids()` 返回空 ⇒ `share_existing` 按口径拒绝建链，
  日志表现为一整片「建链失败: 简介取不到」。**表面像"没素材"，实际是静默瘫痪**，排查时要先看这里。
- ⚠️ 百度 `list_dir` **只认绝对路径**（`/监控简介`），裸目录名必失败。`clean_intro.BaiduCleanClient._resolve_intro_path()` 负责名字→路径解析。

## 发布节奏（实测）

- **白天是账号级风控窗口**：10-14 白天 5 轮 rate_limited 5~6、ok=0；10-13 21:00 rate_limited=7。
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

## 环境 / 约定

- 测试：`C:/Python314/python.exe -m pytest -q`（**420 passed** @ 2026-10-16）。
- 夸克 cookie 在 `.env` 的 `QUARK_COOKIE`；百度 cookie 在 `config/accounts.json`（label「百度一号」）；迅雷走 `D:/code/redian` 的凭据。
- 盘的容量：迅雷已 29.7/30.1 TB，基本别想转存，走 `find_existing` 存量直发。
- 2026-10-16 已清理项目顶层 9 个误建空目录（`(GBK`/`OEM`/`UTF-8`/`codepage`/`here)`/`in`/`not`/`parses`/`the`），
  是某次 shell 命令没给括号加引号炸出来的。以后 `mkdir`/路径带括号**必须引号包住**。
