# GitHub 对标调研报告

> 调研目标：贴吧 / 知乎 / 微博 三平台「自动养号 + 采集网盘资源 + 仿写发帖」系统
> 调研日期：2026-10-14
> 调研方式：GitHub 检索 + 项目 README/文档精读

---

## 一、调研结论速览

| 项目 | 平台 | 活跃度 | 推荐度 | 核心可借鉴 |
|---|---|---|---|---|
| **TiebaMecha（贴吧机甲）** | 贴吧 | 活跃 · MIT | ★★★★★ | 头号对标。反风控十重机制、养号引擎、存活分析、行为审计 |
| **lumina37/aiotieba** | 贴吧 | v4.8.1 · 1886 commits | ★★★★★ | 贴吧协议底座（采集 + 签到/关注/点赞）；**无发主题帖接口**（第 7 轮实测 + 2026-10-18 复调研：4.8.1 即 PyPI 最新发版，Client 与 api/ 目录双证，上游 master 也没有）；**回帖**：4.8.1 无，上游 master 已有 `Client.add_post`（protobuf）但未发版 |
| **xiaou61/weibo-batch-poster** | 微博 | 2026-05 | ★★★★ | 微博多账号 profile 隔离 + Web 管理台架构 |
| **TeamWiseFlow/xiaobei** | 知乎 | 8.6k stars | ★★★★ | 知乎发布浏览器自动化的判据与坑 |
| **MediaCrawler** | 7 平台 | 活跃 | ★★★ | 兜底采集框架（redian 已内置） |
| happydog-intj/weibo-autoposter | 微博 | 上游 | ★★★ | 微博单条发帖 Playwright 流程 |
| chenky/AutoPublish | 多平台 | 2019 停更 | ★★ | 多平台 MD 发布思路（已过时） |
| Victorzwx/zh_mcp_server | 知乎 | 14 stars · 停更 1 年 | ★★ | 知乎发文章 MCP（Selenium，太弱） |
| senzi/GPT-Weibo-Automation | 微博 | 停更 | ★★ | Selenium + GPT 生成发微博 |
| social-auto-upload | 抖音/小红书等 | 活跃 | ★★ | 矩阵分发与排期架构 |
| AiToEarn | 14+ 平台 | 10.5k stars | ★★ | 内容日历 / 多平台适配思路 |
| Postiz | 海外平台 | 活跃 | ★ | OAuth 合规分发思路 |

**核心判断**：**没有任何一个项目覆盖了我们的完整链路**。它们要么是单平台（贴吧机甲）、要么只发不采集（weibo-batch-poster）、要么只是脚本不是系统（各种 auto-poster）。我们的机会在于**把"采集→转存→换链→仿写→养号→发帖→存活"串成一条链**，这是所有对标项目的空白区。

---

## 二、头号对标：TiebaMecha（贴吧机甲）

- 仓库：`github.com/hwdemtv/TiebaMecha`
- 定位：赛博机甲风格的一站式百度贴吧自动化管理平台，CLI + Web 双界面
- 协议：MIT（可放心借鉴设计）

### 2.1 功能全景

| 模块 | 内容 |
|---|---|
| 矩阵发帖终端 | 战术向导配置、多号轮询/随机/加权、多贴吧轰炸、AI 智能附魔（6 人格）、战术情报引擎（拦截原因分析）、全域战略吧库、本土作战自动判定 |
| **拟人化风控引擎 BionicDelay™** | 对数正态分布延迟、昼夜节律权重、周末/工作日差异化、内部速率墙（RPM 限流） |
| 智能自动回帖 Auto-Bump | 热度守护、时光溯洄记录、手动回炉 |
| 账号指纹隔离 | 独立 CUID + UA、代理枢纽、自动熔断 |
| 全域签到引擎 | 批量签到、浏览伪装（20% 概率）、统计追踪、自动同步 |
| **拟人化养号 BioWarming™** | 深度浏览模拟、搜索模拟（15%）、翻页（30%）、对数正态停顿、冷启动公域发现池、动态行为权重（新号潜行模式）、破冰自动关注、4h 周期守护 |
| 全域通知中心 | 本地 + 远程广播 |
| 自动化规则引擎 | 关键词/正则监控、自动删帖、通知模式 |
| **帖子存活分析** | 存活追踪、死亡原因分类（吧务删/系统屏蔽/用户举报）、多维筛选 |
| 行为审计模块 | 5 维度风险评分（0-10）、自动下调发帖权重 |

### 2.2 十重反风控机制（本项目直接抄的清单）

1. **拟人化延迟**：对数正态分布（大量短停顿 + 少量长停顿）+ 生理节律（凌晨 1-7 点 ×1.5–2.2）+ 周末/工作日差异化 + 边界裁剪
2. **语义级内容混淆**：零宽字符注入、语序打乱（跳过含连接词的句子）、间距人性化、50% 概率表情注入、密度可调 0.1–0.5
3. **渐进式熔断器**：验证码 → 停 30min；连续失败 5 次 → 熔断，24h 内重复触发 30min → 2h → 6h 逐级加重；贴吧级熔断
4. **内容相似度检测**：bigram Jaccard，24h 窗口，阈值 0.7 自动跳过
5. **账号指纹隔离**：独立 CUID、独立 UA、代理绑定
6. **代理预热期**：新绑代理 48h 内只允许签到/浏览，不允许发帖（防 IP 突变关联）
7. **AI 人格自动轮换**：白天轻松人格、晚上专业人格、深夜高冷人格
8. **签到行为伪装**：20% 概率签到前随机浏览 1 帖；账号切换 30–120s 随机延迟
9. **养号行为增强**：搜索 15%、翻页 30%、对数正态停顿
10. **行为审计**：签到率、发帖时间分布、内容多样性、操作间隔等 5 维度风险评分

### 2.3 关键参数（实测安全线）

| 参数 | 值 |
|---|---|
| `delay_min` / `delay_max` | 60s / 300s |
| 单账号日发帖 | **≤ 5 帖** |
| 签到间隔 | **≥ 30 秒** |
| 发帖间隔 | **≥ 3 分钟** |
| 相似度阈值 | 0.7（24h 窗口） |
| 代理预热期 | 48 小时 |
| 验证码熔断 | 30 分钟 |
| 连续失败熔断 | 5 次，24h 内 30min→2h→6h |

### 2.4 后台守护任务频率

| 任务 | 频率 |
|---|---|
| 自动签到 | Cron 可配 |
| 自动监控 | 每 10 分钟 |
| 批量发帖轮询 | 每 30 分钟 |
| Auto-Bump | 每 20 分钟 |
| BioWarming 养号 | **每 4 小时** |
| 行为审计治理 | 每 12 小时 |
| 存活反馈治理 | 每 12 小时 |
| 更新检测 | 每 12 小时 |

### 2.5 技术栈

aiotieba + Flet 0.23.2 + SQLAlchemy 2.0/aiosqlite + Typer/Rich + cryptography(AES-256-GCM) + OpenAI 兼容 API + APScheduler + aiohttp/httpx/aiohttp_socks + Pydantic 2.0

> **我们的偏差**：UI 不用 Flet，改 Vue3 + FastAPI（与 redian 同构，前端经验可复用）。其余栈高度一致，可直接对齐。

### 2.6 不适用处

- 只做贴吧（我们要三平台）
- 有授权/云控耦合（`auth.py` 硬件指纹验证、Pro 授权心跳）—— 我们不抄这部分
- Flet UI —— 换掉

---

## 三、贴吧协议底座：aiotieba

- 仓库：`github.com/lumina37/aiotieba`（v4.8.1，2026-10-11，1886 commits）
- 定位：asyncio + httpx 封装的贴吧核心 API 合集

### 3.1 可用接口（与我们相关的）

| 类别 | 接口 |
|---|---|
| 读取 | 主题帖/精华帖列表（按回复/发布/热门序）、楼层列表、楼中楼、用户主页/关注吧/粉丝列表 |
| **写入（养号）** | 关注吧/取关、关注用户、点赞点踩/取消、**签到**、删帖、屏蔽 |
| **写入（发帖）** | ❌ **发主题帖不支持**：4.8.1 与上游 master 均无 `add_thread`（2026-10-18 四路实证：dir(Client)+api/ 目录+PyPI 发版列表+master）；**回帖**：master 已有 `Client.add_post`（protobuf over HTTP/WS，需 cuid_galaxy2/z_id/c3_aid 设备标识）**但未发版**，等 aiotieba >4.8.1 再接；私信有 `send_msg` |
| 吧务 | 删帖、封禁、加精、置顶、黑名单（我们用不上） |

### 3.2 项目特色

- 类型注解 + 方法注释全覆盖
- protobuf 序列化请求参数
- websocket 接口
- **与官方版本高度一致的密码学实现**（这点很关键，贴吧 sign 算法是核心门槛）

### 3.3 生态验证

redian 已用 `aiotieba` 实现贴吧纯协议采集，实测 **12 秒/轮**、匿名可用、`tieba_prefer_protocol` 开关已在 `config/settings.py:833`。**这条路已被自家项目验证过，风险最低。**

### 3.4 周边生态（可选参考）

| 项目 | 说明 |
|---|---|
| dog194/TiebaManager | 带 UI 的吧务管理器 |
| TiebaMeow/TiebaManageBot | 功能全面的贴吧管理 QQ bot |
| TiebaMeow/WebTiebaManager | Web 贴吧管理和自动化平台 |
| TiebaMeow/TiebaScraper | 贴吧爬虫 |
| Dilettante258/eazy-tieba | eztb 贴吧工具箱 |

---

## 四、微博：xiaou61/weibo-batch-poster

- 仓库：`github.com/xiaou61/weibo-batch-poster`（2026-05）
- 上游参考：`happydog-intj/weibo-autoposter` 的 Playwright 普通微博发帖流程

### 4.1 功能

- 多微博账号管理、账号分组（如漫画组/电视剧组）
- 发帖模板管理、图片上传与图片库
- 按分组或账号批量发送普通微博
- **每个账号独立 Playwright 浏览器 profile 保存登录态**
- 本地 SQLite 存储配置、任务和日志

### 4.2 技术栈

FastAPI + uvicorn + Playwright + SQLite，监听 `127.0.0.1:8000`

### 4.3 值得抄的

| 点 | 说明 |
|---|---|
| ★ profile 隔离 | `data/profiles/<账号ID>/` 一个号一个目录，与 redian 的 `data/xhs_N/` 同思路 |
| 模板变量 | `{{account}} {{groups}} {{date}} {{time}} {{datetime}}` |
| 图片处理 | 先落 `data/uploads/images/`，发帖时交给页面上传；单张 ≤10MB，单条 ≤9 张 |
| 安全 | 不保存密码，登录态存本地 profile，`data/` 进 .gitignore，只监听 127.0.0.1 |

### 4.4 缺失（我们要补的）

- 无养号、无采集、无 AI 仿写、无存活监控、无限频熔断

---

## 五、知乎：发布只能走浏览器

### 5.1 关键结论

**知乎没有任何可用的公开发布 API。** 所有能做知乎发布的项目都是浏览器自动化（Selenium / Playwright）。

### 5.2 TeamWiseFlow/xiaobei（zhihu-publish）

- 8.6k stars，Python
- 支持文章 + 回答发布、标题/内容/话题管理、**cookie 预热**、扫码登录、富文本编辑器支持（有限制）

**已记录的坑（直接抄进我们的设计）**：

| 坑 | 说明 |
|---|---|
| 编辑器加载 | 需等待 3–5 秒，确认 `.WriteIndex-page` 或 `.PostEditor` 出现才继续 |
| `markdown_not_supported` | **Markdown 标记原样显示不被渲染** —— 必须走富文本逐段输入 |
| 不适用 | Headless/API-only 环境 |

### 5.3 Victorzwx/zh_mcp_server

- 14 stars，停更 1 年
- Selenium + ChromeDriver 发知乎文章，MCP 服务形态
- 价值有限，但证明了"发文章"这条路可行

### 5.4 知乎采集（好消息）

**采集不需要浏览器**。redian 已验证知乎 `api/v4/search_v3` **无需 x-zse 签名**即可搜索（`cross_accounts.py:204`）。所以知乎是**协议采集 + 浏览器发布**的混合路线。

---

## 六、其他参考项目

### 6.1 MediaCrawler

- 7 平台（xhs / dy / ks / bili / wb / tieba / zhihu）
- redian 已内置完整源码于 `tools/MediaCrawler/`，由 `mediacrawler_source.crawl()` 调用
- 定位：**兜底**。优先走纯协议，协议挂了才用它

### 6.2 多平台分发类（平台不匹配，但架构可借鉴）

| 项目 | 平台 | 可借鉴 |
|---|---|---|
| social-auto-upload | 抖音/TikTok/B站/快手/小红书/视频号 | 登录态管理 + 发布队列 |
| AiToEarn（yikart） | 14+ 平台，10.5k stars | **内容日历排期**、多平台格式适配、数据回收闭环 |
| Postiz | X/Bluesky/Mastodon/Discord | OAuth 合规授权流程、定时发布 |
| chenky/AutoPublish | 知乎/CSDN/掘金/公众号等 | 多平台 MD 发布（**2019 年，已过时**） |
| Anning01/AIMedia | 头条/公众号/百家号/企鹅号 | 热点抓取 → AI 改写 → 多平台发布三段式 |

---

## 七、行业通识：养号到底在养什么

整合所有对标项目后，"养号"的实质是三件事：

### 7.1 养行为画像

让平台认为这是**一个真实用户在正常逛**，而不是一个脚本在批量操作。

- 浏览深度（翻页、停顿）
- 行为多样性（搜索 + 浏览 + 关注 + 点赞，而非只有发帖）
- 时间分布（昼夜节律、周末差异，而非 24h 均匀）

### 7.2 养账号权重

平台对新号有隐形限流。需要通过**低危行为的高频积累**把权重抬起来，才敢开始发帖。

- 贴吧：签到涨经验/等级
- 知乎：浏览 + 点赞 + 关注话题
- 微博：日常刷 + 互动

**TiebaMecha 的做法**：`warm_level` 驱动动态权重，新号进"潜行模式"（停顿 ×2，高危互动概率 ≤5%）。本项目直接采用。

### 7.3 养信任（避免触发风控）

- **IP 稳定**：登录态绑 IP，代理不能频繁换
- **指纹一致**：UA、client hints、TLS 指纹、cookie 四者同源
- **内容不重复**：相似度检测 + 语义混淆
- **节奏像人**：对数正态延迟

---

## 八、我们要做得比它们更好的地方

| 维度 | 对标项目 | 我们 |
|---|---|---|
| 链路完整度 | 单平台 or 只发不采 | **采集→转存→换链→仿写→养号→发帖→存活 全闭环** |
| 账号管理 | 贴吧专用状态机 or 无 | **三平台统一状态机**（改自 redian 7 态 + 分级冷却） |
| 网盘换链 | **全部没有** | ★ 独有能力（复用 redian 夸克/百度/迅雷转存） |
| 死链治理 | 无 | ★ 死链终态判定 + 发帖前二次验活 |
| 跨账号去重 | 无 | ★ 同一资源不重复搬（redian `already_have` / `reuse_if_have`） |
| 平台覆盖 | 贴吧机甲只贴吧；weibo-poster 只微博 | 贴吧 + 知乎 + 微博 |

---

## 九、立即可执行的下一步

1. **Star / clone 三个必读仓库**，重点读源码：
   - `TiebaMecha/src/tieba_mecha/core/maintenance.py`（养号引擎）
   - `TiebaMecha/src/tieba_mecha/core/batch_post.py`（发帖 + 熔断）
   - `TiebaMecha/src/tieba_mecha/core/obfuscator.py`（语义混淆）
2. **`pip install aiotieba`**，用 redian 的 `tieba_search.py` 先跑一轮，验证贴吧协议采集在当前网络下仍可用
3. **从 redian 抽 vendor**：7 个可复用模块复制进 `vendor/`，写 `vendor/README.md` 标来源与改动点
4. **最小链路验证**：采集 → 抽链 → 百度转存 → 拿到自己的分享链接（CLI，半天）
