# qqguild-drive · 腾讯频道网盘资源 Agent

一个**智能体（Agent）**，采集腾讯频道里的网盘资源帖子，并**分析别人是怎么发帖的**，为后续自动生成与发布打基础。

> 当前状态：**Phase 1 完整系统已跑通** —— Agent 架构，采集/解析/分析/报告一条链贯通。
> 真实实测：60 条帖子 → 46 条含资源线索（77%）→ 49 条解析成可用分享链（96%）。

---

## 快速开始

```bash
# 1. 官方 CLI（提供通道能力）
npm install -g tencent-channel-cli
tencent-channel-cli login --json          # 扫码
tencent-channel-cli login poll-token --json

# 2. 装本项目
pip install -e .
cp .env.example .env                       # 按需修改

# 3. 通道自检
python -m qqdrive probe

# 4. 一句话跑完整条链路（Agent）
python -m qqdrive agent "分析频道 627586724049914461 的网盘资源发帖套路"
```

**也可以分步来：**

```bash
python -m qqdrive tools                    # Agent 能用哪些工具
python -m qqdrive search "网盘资源"          # 搜索并登记频道
python -m qqdrive boards  <guild_id>        # 版块
python -m qqdrive collect <guild_id>        # 采集帖子（含正文与资源链接）
python -m qqdrive quality                   # 频道质量评级（决定采谁）
python -m qqdrive comments --all --min-grade B   # 补评论（口令常藏在评论里）
python -m qqdrive resolve                   # 口令 → 真实分享链接
python -m qqdrive links --status ok         # 查看已解析的分享链
python -m qqdrive analyze <guild_id>        # 频道画像（JSON）
python -m qqdrive report  <guild_id> --out report.md
```

### 通道

| 通道 | 说明 | 是否需要 Token |
| --- | --- | --- |
| `mcp` | **纯协议**直连 MCP 网关（主） | 需要 |
| `cli` | 调 `tencent-channel-cli` 子进程（降级） | 不需要（CLI 自管鉴权） |

> ⚠️ **纯协议路径必须用 MCP**：CLI 的简化输出会**丢弃链接 href**。
> 实测同一批样本：CLI 测得正文含链接 **0/20**，纯协议测得 **8/20**。

### 口令解析（可选）

需要本机签名服务（redian 的 unidbg 签名机）：

```bash
export QUARK_SIGN_TOKEN=<redian .env 里的值>
export QUARK_SIGN_PORT=29341
```

未配置时口令解析会返回 **环境故障**（而不是"没有口令"）—— 这是刻意的，避免一次抖动把整批线索永久判死。

```bash
python -m pytest tests/ -q     # 464 项测试
```

---

## 本地运营台（图形界面）

不想开命令行就双击 `dist/QQ频道运营台.exe` —— 它**自己开一个窗口**（pywebview + 系统自带 Edge WebView2），
不是浏览器标签页：有标题栏、图标、任务栏项，也没有地址栏。**关掉窗口 = 退出程序**。
底层的本地服务仍然只绑 `127.0.0.1`（窗口里的页面就是从它加载的），只是不再调浏览器。

- 想把界面放回浏览器（调试 / 多屏对照）：加 `--browser`
- 只要服务、不要任何界面（跑脚本、UI 测试）：`--no-browser`（或 `--headless`）
- 双击版**没有黑色控制台**，所有输出落在 `data/ui.log`（超 8 MB 自动轮转一份）；
  机器上没有 WebView2 时会先提示、再自动退回用浏览器打开

- **看板**：今日发帖 / 今日存活率 / 投放池 / 黑名单 / 可发版块 / 语料
- **运行计划**：一天跑几轮、下次几点、今天哪几轮跑过/中断/还没到（读的是计划任务的真实触发器），
  以及**每轮投放几个频道 · 每个频道每轮几条 · 每个频道每天上限 · 每天最多入群几个** ——
  改完点保存即生效（写 `.env` 的同时写进本进程，不用重启）。
  注意：**轮次频率本身不在这里改**，那是 Windows 计划任务（见下面的重设命令）。
- **轮次**：最近 8 轮的成功 · 限流 · 拉黑 · 未入群 · 退役，以及**按号**分布
- **投放池**：来源（我方加入 / 仅同步发现 / 历史）、人数、存活率，可一键移出/放回
- **加号（扫码登录）**：发帖号面板右上角「+ 扫码登录新号」——
  弹二维码 → 手机扫码 → 自动导出 token 到 `~/.qqdrive/tokenN` → 登记进号池，下一轮自动启用。
  ⚠️ 凭据管理器只有 `qq-cli:token` **一个条目**，登录新号会覆盖上一次登录的那个号，所以一个一个来。
- **黑名单 / 台账**：撤销误拉黑；看每个版块发成功过几次
- **群引流**：把读者引进我们自己的 QQ 群。**粘一条群邀请链接**，或者**把群二维码图片拖进面板**
  —— 后端当场解码出链接、回填、显示"发出去长什么样"，保存即生效（下一轮发帖带上，不用重启）。
  ⚠️ 二维码**不会**被贴进帖子，而是解成链接再发：帖子里的码要读者先存图再扫，中间掉一半人；
  而且贴图要走 CLI 的分片上传协议，MCP 直连通道没有那个能力（多号轮换全建立在这条通道上）。
  三键：`PUBLISH_GROUP_URL` / `PUBLISH_GROUP_QR` / `PUBLISH_GROUP_INVITE`（文案），都空 = 不加这一行。
- **补入频道**：发帖的**第三个前提** —— 号不在目标频道里，发出去就是「当前暂无权限」（token 有效不代表能发）。
  选一个号 →「查缺口」（只读，真打一次 QQ）看还差多少 →「开始补」按**投放池**逐个加入：
  25 秒一个、满员频道自动跳过、其它原因立刻停，进度和日志实时可见，随时可以停。
  每次启动都重新算缺口，所以停掉、隔天、换台机器再点都是接着补（不用管「跑到哪了」）。
- **跑一轮**：演练或真跑，日志实时滚动，阶段可只挑几个
- **日志与日报**：增量读 `data/daily/run.log`；手动补跑的日报单独放 `data/daily/manual/`（不覆盖计划任务那份）

```bash
.venv-clean/Scripts/python.exe tools/build_app.py   # 重新打 exe（干净环境，PyInstaller 装在这份 venv 里）（需 pyinstaller）
.venv-setup/Scripts/python.exe tools/make_installer.py --desktop   # 打安装包（见下）→ dist/QQ频道运营台-安装包.exe
python -m qqdrive.webui --port 8765   # 源码模式直接起服务（默认开窗口，--browser / --no-browser 可切）

powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Rounds 8 -Window "00:00-21:00"   # 改轮次频率（当前就是 8 轮 / 每 3 小时）
powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Exe "D:\qq频道\QQ频道运营台\QQ频道运营台.exe"   # 指定跑哪份程序
powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Dev      # 改回跑仓库的 daily.bat（开发用）
powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Uninstall                          # 注销计划任务
```

> **绿色版口径**：exe 放在哪个目录，就以哪个目录为数据根（`.env` / `config/` / `data/`）。
> 想跑真数据就把它放进本项目根目录；放进空目录时，首次运行会自己生成 `.env` 模板与 `data/` 并给出提示。
> 窗口版没有控制台，**排障看 `data/ui.log`**；`data/webview/` 是 WebView2 的用户数据（缓存），删了会重建。
>
> 写接口带 CSRF 防护（页面注入的随机令牌 + Origin 校验）；账号只展示 token 的 sha8 指纹，不显示明文。

> **安装包口径**：`tools/make_installer.py` 打的是**带数据的 setup**（程序 + `.env` + `config/` +
> 数据库快照 + 历史日报 + 发帖号凭据），默认装到 `%LOCALAPPDATA%\QQ频道运营台`，**不需要管理员权限**，
> 装完建桌面/开始菜单快捷方式，控制面板里能卸载（答「不删数据」就只删程序，`.env`/`config`/`data` 留着）。
> 换机器就把这一个 exe 拷过去双击。
>
> ⚠️ 它默认**含个人数据**（网盘 cookie / 发帖号 token）—— 只给自己备份或换机器用。
>
> **装完之后，自动发帖也跑安装目录这一份**（2026-10-17 起）：计划任务的动作是
> `QQ频道运营台.exe --daily`，数据根 = 安装目录，所以**窗口里看到的和自动跑的是同一套 `data/`**。
> 以前计划任务跑的是仓库里的 `tools\daily.bat`，于是同一台机器上长出两套数据 ——
> 仓库的 `data/` 每轮都在长，安装目录的 `data/` 冻在"装软件那一刻"，窗口里的记录永远不动。
> 仓库那份现在只用于**开发**（`-Dev` 切回去）；两条路写的是两个 `data\`，别同时用。
> 要发给别人，用 `python tools/make_installer.py --no-data` 打不含数据的包。
> 打包要 `.venv-setup`（Py3.14 + PyInstaller + tkinter），不能用 `.venv-clean`（那份没有 tkinter）。

---

## Agent 架构

```
                    ┌──────────────┐
   目标（自然语言） → │ ChannelAgent │  pipeline（确定性）/ autonomous（LLM 驱动）
                    └──────┬───────┘
                           │ 调用
                    ┌──────▼───────┐
                    │ ToolRegistry │  只注册**只读**工具，写操作调不到
                    └──────┬───────┘
        ┌──────────┬───────┼────────┬──────────┐
   search_ch  collect  resolve  analyze  build_report
        └──────────┴───────┴────────┴──────────┘
                           │
              Collector / Resolver / Analyzer / Reporter
                           │
        MCPClient（纯协议） / CLIClient（降级）  ← BaseChannelClient 双实现
                           │
                    SQLite（幂等 upsert）
```

**护栏**：① 工具层只读；② 调用预算上限；③ 每步落审计轨迹；④ 失败不静默。

---

## ⚠️ 四个关键约束

1. **不需要机器人**：官方 CLI 用的是**当前账号自身的权限**。但需求方目前是**普通成员**，因此
   ❌ 不能用「作者身份」全局发帖，❌ 不能加精/置顶/移帖，❌ 不能删别人的帖。
2. **未加入也能采集公开频道**（已实测）——Phase 1 无需加入任何频道。
3. **网盘链接的承载方式有四种**（实测）：
   ① 正文超链接　② 明文 URL　③ 正文口令（`/~xxx~/` 或中文串）
   ④ **评论口令** —— 正文只写"自取⬇️"，口令藏在评论里且是 **base64 编码**。
4. **有平台限流**：命中 `retCode 153` 需退避 70s。真实阈值不透明，需靠采集实测反推。

---

## 目标

```
Phase 1（本期）  采集 ──▶ 分析 ──▶ 频道画像 + 发帖模板
Phase 2（后置）  生成 ──▶ 发布（普通成员身份）
```

**Phase 1 只读**。先把"别人怎么发、发什么、什么格式有效"搞清楚，再谈自动发帖。

---

## 技术基座

**腾讯频道官方 CLI** —— 不是第三方协议，不需要机器人：

```
tencent-connect/tencent-channel-community   ← 官方「腾讯频道Skill」（64 条命令）
tencent-channel-cli                          ← 官方 CLI（Go，底层是 MCP 客户端）
connect.qq.com/ai                            ← 官方 AI 开发者平台（领 Token）
```

**协议路线**：登录交给官方 CLI（一次性扫码），**业务调用全部纯协议自实现**——
直连 `graph.qq.com` 的 MCP 网关发 JSON-RPC 2.0，无私有加密与签名。

---

## 文档

| 文档 | 内容 |
| --- | --- |
| [doc/开发文档.md](./doc/开发文档.md) | 需求、平台约束、Agent 架构、模块设计、数据库设计、开发计划 |
| [doc/技术侦察-腾讯频道CLI.md](./doc/技术侦察-腾讯频道CLI.md) | **协议侦察笔记**：MCP 网关、认证、64 条命令、数据模型、错误码 |
| [doc/API.md](./doc/API.md) | 本系统 REST 接口 + 腾讯频道通道接口 + PanSou 对接 |
| [doc/参考项目调研.md](./doc/参考项目调研.md) | GitHub 开源项目调研与选型 |
| [CHANGELOG](./CHANGELOG) | 变更记录 |

---

## ⚠️ 四个关键约束

1. **不需要机器人**：官方 CLI 用的是**当前账号自身的权限**。但需求方目前是**普通成员**，因此
   ❌ 不能用「作者身份」全局发帖，❌ 不能加精/置顶/移帖，❌ 不能删别人的帖。
2. **未加入也能采集公开频道**（已实测）——Phase 1 无需加入任何频道。
3. **网盘链接的承载方式有四种**（实测）：
   ① 正文超链接　② 明文 URL　③ 正文口令（`/~xxx~/` 或中文串）
   ④ **评论口令** —— 正文只写"自取⬇️"，口令藏在评论里且是 **base64 编码**。
4. **有平台限流**：命中 `retCode 153` 需退避 70s。真实阈值不透明，需靠采集实测反推。

---

## 技术栈（规划）

| 层 | 选型 |
| --- | --- |
| 语言 / 后端 | Python 3.11 · FastAPI · SQLAlchemy 2.x（async） |
| 通道 | 自研 MCP 客户端（主）+ `tencent-channel-cli` 子进程（降级） |
| 存储 | PostgreSQL 15 · Redis 7 |
| 调度 | APScheduler |
| 分析 | 规则统计 + LLM 语义（可插拔 provider） |
| 前端 | Vue 3 · TypeScript · Vite |
| 部署 | Docker Compose |

---

## 合规声明

- 走**官方 CLI / 官方 MCP 网关**，使用本人账号权限，属官方允许路径。
- Phase 1 **只读**，不注册任何写操作工具。
- 批量采集与（Phase 2 的）自动发帖仍受平台频率与内容规则约束，需保持克制频率。
- 本项目为技术方案文档，不鼓励任何侵犯版权的内容分发行为。
- Token 等同账号权限，严禁提交进仓库或写入日志。

---

## 许可

待定。
