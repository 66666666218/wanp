# 接口逆向台账 · 埋点矩阵 · 风控归因（2026-11-18）

> 本文只记录**代码里真实存在**的端点与实现位置，以及今天跑出来的实证结论。
> 行号对应本轮代码（`app/adapters/*.py`、`tools/zhihu_draft.py`）。

---

## 0. 先给结论：今天的 403 不是出口、不是头、不是签名

三组对照实验（同一个只读 GET `answers/2034598257951772697/voters?limit=1`）：

| # | 条件 | 结果 |
|---|---|---|
| A | 匿名（无 cookie）+ XHR 头 + `Referer: /answer/{aid}` | **200**，`paging.totals=35` |
| B | 匿名（无 cookie）+ **导航头**（sec-fetch: navigate、Upgrade-Insecure-Requests、`Referer: /`） | **200**（说明"导航头打 JSON"不是 403 主因） |
| C | **#5 小满上岸笔记 的 cookie**，本地 / tx01 / tx02 三个出口 | **全部 403**，`redirect: /account/unhuman?type=Q8J2L3` |
| D | #5 cookie + 手算 `x-zse-96`（本地 / tx01） | **仍然全部 403**，同一个 unhuman |

**结论**：知乎把 **#5 这个账号**钉在 `unhuman`（需人工验证）通道上了。
判据是**账号维度**，与出口 IP、请求头形态、签名都无关 —— 匿名同样的请求返回 200 就是铁证。

顺带否掉两个旧结论：

- 「voters/comments 是免签公开 GET」——**今天仍成立**（匿名 200），所以探测不需要签名；
- 「专栏 `articles/{id}` 只能走浏览器」——**成立**，匿名 GET 返回 `403 code=10003 请求参数异常，请升级客户端后重试`，这是缺签名的标准文案，带签名可以试通（见 P1-3）。

**真正在恶化风控的动作**：`survival` 每 20 分钟（±240s）扫一遍存活帖，每帖背靠背打 voters+comments 两个请求，
每轮 20 帖≈40 个请求、一天≈2880 个。`probe` 收到 403 后走 `_ProbeUnavailable → return True, "probe_failed"`
（`zhihu.py:1409-1419`），**不退避、不告警、不动状态机、不写 AccountEvent**。
即：账号已经被钉住之后，系统还在替它每 20 分钟敲一次门，把 unhuman 一直续着。

---

## 1. 接口台账

### 1.1 知乎

| 端点 | 方法 | 用途 | 通道 | 签名/头 | 状态 |
|---|---|---|---|---|---|
| `zhuanlan.zhihu.com/api/articles/drafts` | POST | 建草稿 | 协议 | cookie + `x-xsrftoken` | ✅ 实发成功 |
| `zhuanlan.zhihu.com/api/articles/{id}/draft` | PATCH | 写正文 | 协议 | 同上（成功 = 200 + 0 字节） | ✅ |
| `zhuanlan.zhihu.com/api/articles/{id}/publish` | PUT | 发布文章 | 协议 | 同上，body `{}` | ✅ |
| `www.zhihu.com/api/v4/questions/{qid}/answers` | POST | 发回答 | 协议 | **x-zse-93/96**，`comment_permission=all` | ✅ |
| `www.zhihu.com/api/v4/comment_v5/{answers\|articles}/{aid}/comment` | POST | 评论/顶帖 | 协议 | x-zse-96，必须带 `reply_comment_id:"0"` | ✅ |
| `www.zhihu.com/api/v4/comments/{cid}` | DELETE | 删评论 | 协议 | x-zse-96 | ✅ 已通，未接入 |
| `www.zhihu.com/api/v4/answers/{aid}` | PUT | 改自己的回答 | 协议 | x-zse-96 | ✅ 已通，未接入 |
| `www.zhihu.com/api/v4/articles/{id}` | GET | 读专栏 | 协议 | **需 x-zse-96**（匿名 10003） | ⚠️ 未实现，现在走浏览器 |
| `www.zhihu.com/api/v4/answers/{aid}` | GET | 读回答 | 协议 | 免签 | ✅ |
| `www.zhihu.com/api/v4/answers/{aid}/voters` | GET | 点赞数 + 存活 | 协议 | 免签 | ✅（403 是账号态） |
| `www.zhihu.com/api/v4/answers/{aid}/comments` | GET | 评论数 + 存活 + 养号翻页 | 协议 | 免签 | ✅ |
| `www.zhihu.com/api/v4/search_v3` | GET | 采集 | 协议 | 免签 | ✅ |
| `www.zhihu.com/api/v4/me?include=account_status` | GET | 身份 + 限制查询 | 协议 | 免签 | ✅ **必须带 include** |
| `www.zhihu.com/api/v4/answers/{aid}/voters` | POST | 点赞 | 协议 | **缺签名 → 500** | ❌ 已从 catalog 摘除 |
| `www.zhihu.com/api/v4/content/publish` | POST | 前端发布口 | 协议 | 签名 | ❌ 2015 在签名校验之前 |
| `/write`、`/question/{qid}` | 页面 | 发布兜底 | 浏览器 | — | ✅ |

### 1.2 贴吧（aiotieba 封装，本仓只硬编码两条写接口）

| 端点 | 方法 | 用途 | 状态 |
|---|---|---|---|
| `tiebac.baidu.com/c/c/thread/add?cmd=309730&format=protobuf` | POST | 发主题帖 | ✅ 实发过（tid=11189458738） |
| `tiebac.baidu.com/c/c/post/add?cmd=309731&format=protobuf` | POST | 回帖 | ❌ 恒 `errno=300000`，报文没对上 |
| aiotieba `get_posts` / `get_threads` / `search_global` / `get_user_posts` | — | 采集、养号、存活 | ✅ |
| aiotieba `sign_forum` | — | 签到 | ✅ |
| aiotieba `agree` | — | 点赞 | ❌ 7/7 失败，已摘除 |
| `tieba.baidu.com/f?kw=` / `/p/{tid}` | 页面 | 发帖、回帖兜底 | ✅（回帖只有它） |

关键事实：`_BSK` 只属于**网页端 add_pc**，App 协议 `cmd=309730` 全程不要它。
回帖的正确字段号应从 `clb-128258/tbclient.protobuf`（22.5）核对，而不是猜 `tid=16/17`。

### 1.3 微博

| 端点 | 方法 | 用途 | 状态 |
|---|---|---|---|
| `weibo.com/ajax/statuses/update` | POST | 发微博 | ✅ form；`X-XSRF-TOKEN` 取 **jar 里那份** |
| `weibo.com/ajax/comments/create` | POST | 评论 | ✅ |
| `weibo.com/ajax/statuses/destroy` | POST | 删微博 | ✅ |
| `weibo.com/ajax/statuses/mymblog` | GET | 列表 | ✅ |
| `m.weibo.cn/api/container/getIndex` | GET | 搜索/详情/指标 | ✅（只读） |
| `m.weibo.cn/api/comments/show` | GET | 养号翻页 | ✅ |
| `weibo.com/ajax/profile/info` | GET | 登录探针 | ✅ |
| `m.weibo.cn/api/statuses/update` | POST | 旧发帖 | ❌ 恒 100006（桌面 cookie 调移动写域） |
| `m.weibo.cn/api/attitudes/create` | POST | 点赞 | ⚠️ 在用，但与"写操作走 PC 域"自相矛盾 |

---

## 2. 签名与反爬参数

| 参数 | 谁要 | 实现 | 缺口 |
|---|---|---|---|
| `x-zse-96` | 知乎写接口 + `articles/{id}` GET | `tools/zhihu_sign.js`（调官方 bundle，Node 内算）+ `zhihu_draft.sign()` | **探测/读接口一个都没调**；`articles/{id}` 也没调，白开了浏览器 |
| `x-zse-93` | 同上 | 固定 `101_3_3.0` | — |
| `x-zst-81` | 可选 | **从不发送** | 无 |
| `x-xsrftoken` | zhuanlan 写 | 从 cookie 串正则取 `_xsrf` | 不接收 Set-Cookie，轮换后不会回流 |
| `d_c0` | 签名原文必需 | 从 cookie 取 | **没有任何地方校验存在**；缺失时 node 退出码 2 被归成 `net` → `env:`（归因错误） |
| 贴吧 `_BSK` | 仅网页 add_pc | 无（刻意绕开） | 协议路不需要，方案正确 |
| 贴吧 `tbs` / `sign` | App 协议 | aiotieba 算，盐 `tiebaclient!!!` | — |
| 微博 `X-XSRF-TOKEN` | PC 写 | `_jar_xsrf()` 优先，正则兜底 | — |
| TLS 指纹 | 全平台 | `curl_cffi` impersonate（由 UA 推） | **知乎所有协议写操作走裸 `requests`**（Python JA3）；采集 vendor 也是裸 requests |
| 请求头补全 | 全平台 | `identity.load_headers()` 12~15 个头 | 采集 vendor / login_probe / `_send` 绕过它自己拼 |

---

## 3. 埋点矩阵

| 埋点 | 知乎 | 贴吧 | 微博 | 缺口 |
|---|---|---|---|---|
| `delta_time`（声明打字耗时） | 仅文章链 | 无 | 无 | 回答/评论没有；且 `_hesitate` 睡在 PATCH **之后**，与声明的耗时对不上 |
| `traceId` | 仅已废弃的 `content/publish` | 无 | 无 | 三条在跑的写链路都没有 |
| 发前停留 | 仅浏览器路（2~5 min 预浏览） | 无 | 无 | 三条协议写路都是"门禁→立刻写" |
| `Referer` 链 | 有，但指向**从未访问过**的页面 | aiotieba 无概念 | 指向首页/at 页，不是帖子页 | 无"先浏览再写" |
| 停留/间隔 | `bionic.dwell_time` 仅养号用 | 养号有 | 养号有 | 发布路径不消耗它 |
| 指纹同源 | UA/CH/TLS 由存档推 | 只改 UA（TLS 是 aiohttp） | 同知乎 | 无运行时断言 |
| cookie 域 | 不校验 | — | 不校验（踩过 XSRF 域坑） | `session_for` key 不含 account.id，两号可能共用 jar |
| 请求级审计 | **无** | 无 | 无 | 403 只留一行 warning，库里没有任何证据 |

---

## 4. 与"真人浏览器"的形态差（按 ROI 排序）

1. **写路径的 TLS 是 Python 的**：`zhihu_draft._send` 用裸 `requests`，`RequestContext.request_kwargs()` 根本不返回
   impersonate。这是最硬的自曝 —— 头可以伪装，JA3 不能。
2. **写之前没打开过那个页面**：`Referer: /question/{qid}` 而从未 GET 过问题页；`Referer: /write` 同理。
3. **403 不退避**：见 §0。
4. **`delta_time` 与真实间隔错位**：`_hesitate` 位置错，等于声明"打了 3 分钟字"但 0.4 秒就提交。
5. **多号共用连接池/CookieJar**：`session_for` 的 key 是 `(ua, impersonate, proxy, mobile, xhr)`，不含 `account.id`。
6. **微博 `MWeibo-Pwa: 1`（移动端标记）发到 `weibo.com` PC 域**。
7. **贴吧回帖还在浏览器**：协议端点已存在，只差报文。

---

## 5. GitHub 参考

### 中文

| 项目 | 借鉴点 |
|---|---|
| `zhihulite/zhihu_zse96` | Python/Node/Lua/Dart 四语言实现，附 Android Hook 定位法（`SignInterceptor` / `CryptoUtils` / `com.bangcle.c`）。可直接对照我们的 bundle 方案是否漏了 `x-zse-93` 与 `1.0_/2.0_` 前缀差异 |
| `huwenshu/ZhihuApis` | **架构与本项目最像**：FastAPI + 内嵌 JS 运行时算签名 + 评论全量采集（含楼中楼）。可借它的"签名服务常驻"避免每次起 Node 进程 |
| 掘金《知乎评论爬取——x-zse-96 参数逆向分析》 | 签名原文构造细节：`zse93 + url + dc0 + body + zst81`，`filter(Boolean)`，先 md5 再 encrypt —— 与我们 `zhihu_sign.js` 完全一致，可作为回归依据 |
| 看雪《入门实战-知乎 x-zse-96 参数分析》 | unidbg + bangcle 白盒 AES 路线。结论与我们一致：**服务端解密验证**，确定性重实现不等价 |
| `lumina37/aiotieba` | 已在用。protobuf / BLCP / 签名全套；回帖报文可对照它的 `add_post` |
| `rongyuio/aiotieba-go` | Go 全量移植，**签名/cuid_galaxy2/c3_aid 有逐字节测试向量** —— 用来交叉验证我们的 protobuf 字段号最省事 |
| `clb-128258/tbclient.protobuf` | 贴吧 protobuf 定义（更新至 22.5）。`cmd=309731` 的字段号从这里查，不要再猜 |
| `dataabc/weibo-search`、`dataabc/weiboSpider` | 微博 m 端 `containerid` 的各种形态（搜索/主页/关注/粉丝），我们只用了搜索那一支 |
| `TiebaMeow/TiebaScraper`、`WebTiebaManager` | 贴吧工程的调度与频控组织方式 |

### 英文

| 项目 | 借鉴点 |
|---|---|
| `lexiforest/curl_cffi` | 已在用，但**写路径没用**。`impersonate="chrome"` 应贯穿所有协议请求（含 `zhihu_draft._send`） |
| `Kaliiiiiiiiii-Vinyzu/patchright` | Playwright 的 CDP 层反检测补丁，API 兼容、换 import 即可。我们现在的 headless Chromium 每次探活都新起一个，本身是强特征 |
| `daijro/camoufox` | Firefox 引擎层改指纹（不是 JS override），指纹内部自洽。适合把"浏览器兜底路"整体换掉 |
| `zhkl0228/unidbg`、`lostjay/zhihu_android_crawler` | App 端签名模拟的英文方案；只在 bundle 方案失效时才有必要 |
| `TheGP/untidetect-tools` | 反检测工具清单，选型时扫一眼避免踩坑 |

---

## 6. 行动清单

**P0（今天）**
1. #5 必须**人工过 unhuman**：浏览器打开 `https://www.zhihu.com/account/unhuman?type=Q8J2L3`，用该号登录态完成验证。
   在此之前任何协议探测都是白打，且会续期这个状态。
2. `probe` 收到 `403 + /account/unhuman` 时：写 `AccountEvent`、**退避到 6h**、告警一次。不要继续 20 分钟一轮。
3. 19:03 的 #64 发帖任务：先单发验证，别让"探测 403"掩盖"写也被拦"。

**P1（本周）**
4. `zhihu_draft._send` 换 `curl_cffi`（`RequestContext.request_kwargs` 增加 impersonate），这是最大的一处形态差。
5. `_hesitate` 移到 `create_draft` 与 `write_draft` 之间；回答/评论补 `delta_time`。
6. 协议写之前先 GET 一次目标页（问题页/帖子页），让 Referer 有出处。
7. `articles/{id}` 改签名 GET，替掉每帖每 20 分钟起一个 Chromium 的探活。
8. `session_for` 的 key 加 `account.id`。
9. 贴吧回帖按 `tbclient.protobuf` 22.5 重核字段号。

---

## 7. 网页版 vs App 版：App 更严，换端救不了（2026-11-18 实测）

### 7.1 四方对照（同一份 #5 cookie）

| 请求 | 结果 |
|---|---|
| 网页域 `GET /api/v4/me?include=account_status` | **200**，`id=c71a07…`、`name=小满上岸笔记` |
| 网页域 `GET /answers/{aid}/voters` | 403 `code=40352` → `unhuman` |
| **App 域** `GET api.zhihu.com/answers/{aid}`（App UA + x-app-za） | 403 `code=40352` → `unhuman` |
| **App 域** `GET api.zhihu.com/me` | 403 `code=40352` → `unhuman` |
| App 域**匿名** | 403 `code=40353 请您登录后查看更多`（无匿名通道） |

三条结论：

1. **凭据没废，是"降权观察"**：`/me` 200 说明登录态活着、`account_status` 为空；
   但凡"读内容/写内容"的接口一律 40352。这是限权，不是封号。
2. **App 域比网页域更严**：网页 `/me` 200，App `/me` 403。所谓"App 风控更小"在本案
   **不成立**，方向刚好反了。
3. **App 域没有匿名通道**（40353 强制登录），而网页域匿名 200。对矩阵来说 App 域更脆。

### 7.2 三平台的"端"现状

| 平台 | 现在走什么 | 真正的 App 端 | 换端收益 |
|---|---|---|---|
| 贴吧 | **已经是 App 协议**（aiotieba `cmd=309730`，实发成功过） | 就是这条路 | **零** —— 缺的是 `309731` 报文，不是端 |
| 知乎 | 网页域 API + 网页签名（`2.0_` / `101_3_3.0`） | `api.zhihu.com`（`1.0_` / `101_1_1.0` 另一套） | **负**（实测更严 + 无匿名） |
| 微博 | PC 域 `weibo.com/ajax/*`（写接口唯一活路） | `api.weibo.cn`（需 `s` 签名 + `from`） | 未知，成本高 |

### 7.3 模拟器：不建议，ROI 为负

模拟器能改的只有**设备指纹层**，而本案卡在**账号+行为层**（`/me` 通、内容接口全 403）。
层不对，装了也没用。而且它引入的可检测面比现在更多（业界检测是几十个信号打分）：

| 检测面 | 模拟器暴露什么 |
|---|---|
| 系统属性 | `ro.kernel.qemu=1`、`ro.hardware=goldfish/ranchu`、`ro.product.model=sdk_gphone` |
| 设备节点 | `/dev/qemu_pipe`、`/dev/goldfish_pipe`、`/dev/socket/qemud` |
| CPU | `/proc/cpuinfo` 报 Intel/AMD；`SUPPORTED_ABIS` x86_64 优先 + `libhoudini`/`libndk_translation` |
| GPU | `SwiftShader` / `ANGLE` / `llvmpipe`，不是 Adreno/Mali |
| 传感器 | `Goldfish 3-axis Accelerometer`，数值恒定不变（"没人在拿手机"） |
| 电池 | 恒定电量/温度、一直 AC 充电 |
| 完整性 | 无 TEE ⇒ Play Integrity 拿不到 `MEETS_DEVICE_INTEGRITY` |
| 自动化 | 要跑 Appium/uiautomator2 就得开 root + Xposed/LSPosed，而这些本身在应用列表里 |

注意最后一条：**为了自动化而去 root，等于主动贴标签**。这不是"藏得不够好"，是结构性矛盾。

真要上 App 端，真实度排序是：**二手真机 > 云手机 > 模拟器**。但按 §7.1，本案换端不解决问题。

### 7.4 比特浏览器：有价值，但只对"浏览器兜底路"

它解决的是另一层：**Web 指纹一致性 + 档案持久化**。这恰好是我们浏览器通道现在的短板 ——
`BrowserSession` 每次 `chromium.launch()` 新起一个裸实例，headless 特征、无历史、
无 IndexedDB，Canvas/WebGL 用默认值。

能拿到的东西：

- 每号一个 profile：cookie / localStorage / 浏览历史跨任务保留（历史本身降低验证评分）
- 真实内核 + 指纹一致（Canvas/WebGL/字体/时区/分辨率），配 `proxyMethod=2` 绑定现有隧道
- 三种窗口模式：headed / hidden（窗口移屏外，JS 测不出 headless）/ headless
- 本地 API `POST http://127.0.0.1:54345/browser/open {id}` → 返回 `ws`
  → `pw.chromium.connect_over_cdp(ws)`，**和现在自己 launch 的用法一模一样**

接入点很集中：`app/infra/browser.py:271` 那一行
`self._browser = self._pw.chromium.launch(**launch_kwargs)`，改成
"有 profile_id 就 `connect_over_cdp`，否则照旧 launch"。代理/UA/viewport 那些
逻辑对 CDP 接管的情况要跳过（profile 里已定），否则两套指纹会打架。

**不要**用它替代协议路：协议路的价值是"不起浏览器"，接进指纹浏览器就退化成浏览器方案，
吞吐和稳定性都掉一档。它只该出现在本来就非用浏览器不可的地方（知乎 `/write`、
贴吧回帖、滑块墙后的补救）。

### 7.5 结论

| 方案 | 解决哪一层 | 本案有效性 | 建议 |
|---|---|---|---|
| 模拟器 / 云手机 | 设备指纹 | **无效**（问题不在这层），且新增 root/Xposed 标签 | 不做 |
| 真机 + 自动化 | 设备指纹（最真） | 仍然无效（同上），成本最高 | 不做 |
| 比特浏览器 | Web 指纹 + 档案持久化 | **对浏览器兜底路有效** | 做，限定范围 |
| 协议路形态修正（TLS/前置浏览/delta_time） | 行为层 | **有效**，成本最低 | 优先做 |
| 人工过 unhuman + 降频 | 账号层 | **唯一解** | 立刻做 |

一句话：**先把账号从 unhuman 里放出来、把行为形态修对，再谈端。**
换端是在错的层上加硬件，花的钱不会变成通过率。

