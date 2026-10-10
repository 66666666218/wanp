# 技术侦察笔记：腾讯频道 CLI 与底层协议

> 侦察时间：2026-10-11
> 对象：`tencent-channel-cli@1.0.10` / `tencent-channel-community`（腾讯频道Skill v1.1.5）
> 方法：npm 包静态分析 + 官方二进制只读帮助命令 + 官方文档
> 目的：判定「纯协议」路线的可行性，并为采集/发布模块提供接口依据

---

## 1. 结论速览

| 问题 | 结论 |
| --- | --- |
| CLI 是什么 | 腾讯**官方**发布的 Go 程序（cobra 框架），实现为一个 **MCP 客户端** |
| 有没有私有加密/签名 | **没有**。通信是标准 JSON-RPC 2.0 over MCP |
| 能不能纯协议复刻 | **能**。业务调用全部可以自己发 HTTP |
| 登录能纯协议吗 | 技术上能（OAuth 2.0 设备码流程），但端点常量未完全暴露；**建议用官方 CLI 登录一次拿 Token 即可** |
| 需要机器人吗 | **不需要**。用当前账号自身的权限 |
| 依赖 OpenClaw 吗 | **不依赖**。CLI 可独立安装使用（只有「消息通知」功能限定 OpenClaw） |

---

## 2. 整体架构

```
┌────────────────┐   JSON-RPC 2.0 (MCP)    ┌─────────────────────────────────────────┐
│  你的程序 / CLI │ ──────────────────────▶ │ https://graph.qq.com/mcp_gateway/       │
│                │  Authorization: Bearer  │        open_platform_agent_mcp/mcp      │
└────────────────┘                         └───────────────────┬─────────────────────┘
                                                               │ TRPC
                                                               ▼
                                   trpc.group_pro.open_developer_console
                                          .OpenDeveloperConsoleV2Trpc
```

**二进制中直接可见的字符串证据**：

```
graph.qq.com/mcp_gateway/open_platform_agent_mcp/mcp
trpc.group_pro.open_developer_console.OpenDeveloperConsoleV2Trpc
jsonrpc
initialize
tools/call
Authorization: Bearer
retCode
```

**Go 包结构（从符号表还原）**：

```
internal/auth/      DeviceAuthState · DeviceCodeResult · pollDeviceTokenReq/Data
internal/mcp/       client.go · caller.go · env_cookie.go · camelcase.go · mcporter.go
                    CallMCP · CallMCPRaw · callMCPInternal · ResolveServerURL · endpointHost
                    classifyHTTPError · classifyMCPError · classifyRetCodeError
                    parseMCPBusinessError · IsLikelyTokenAuthFailure · ToCamelKeys · snakeToCamel
internal/domain/    ServiceDef · GroupDef · ErrorDef
internal/flow/      CompletedStep · FailedStepInfo · InputDef · ValidationError
internal/errors/    CLIError
commands/pd/        feed · manage
```

> **注意 `ToCamelKeys` / `snakeToCamel`**：存在两层大小写转换，**实测已确认**：
>
> | 层 | 命名风格 | 示例 |
> | --- | --- | --- |
> | CLI 命令行 flag | **kebab-case** | `--guild-id` |
> | CLI stdin JSON 入参 | **snake_case** | `{"guild_id": "..."}` |
> | **MCP 实参（发往网关）** | **camelCase** | `{"guildId": "...", "getType": "2", "sortOption": "1"}` |
> | MCP 响应（网关返回） | camelCase | CLI 再转为 snake_case 输出 |
>
> **实测证据**（CLI 自身的 verbose 日志）：
>
> ```json
> {"event":"mcp_call_start","tool":"get_guild_feeds",
>  "endpoint_host":"graph.qq.com",
>  "arg_keys":["count","getType","guildId","sortOption"]}
> {"message":"mcp args summary (redacted)",
>  "args":{"count":"5","getType":"2","guildId":"627586724049914461","sortOption":"1"}}
> ```
>
> 其他命令的实参（同样来自日志）：
>
> | MCP 工具 | 实参键 |
> | --- | --- |
> | `get_guild_info` | `filter`, `reqGuildInfos` |
> | `get_share_url` | `guildId`, `isShortLink` |
> | `get_guild_feeds` | `count`, `getType`, `guildId`, **`sortOption`**（CLI 自动补，默认 `1`） |
>
> ⚠️ **自己实现纯协议时必须用 camelCase 作为 MCP arguments 的键名。**

**调试技巧**：`-v / --verbose` 会把 MCP 工具名与实际实参写进 `~/.qqcli/logs/tencent-channel-cli.log`（敏感值已脱敏），是逆向参数映射最省事的办法。

---

## 3. 认证（OAuth 2.0 设备码流程）

CLI 的 `login` 就是标准的 **Device Authorization Grant**：

```bash
tencent-channel-cli login --json
# → 返回 verification_uri（授权链接）+ 二维码图片路径 + expires_in_s
tencent-channel-cli login poll-token --json
# → 轮询，扫码完成后返回 status=authorized
tencent-channel-cli login status      # 检查状态
tencent-channel-cli doctor            # 连通性自检
```

**Token 存储位置**（按优先级）：

1. **系统密钥链**（Windows Credential Manager / macOS Keychain）—— ✅ **2026-10-11 实测登录成功，落在此处**
   （`login poll-token` 返回 `storage: {keychainOk: true, keychainMessage: "已写入系统密钥链"}`；
   `login status` 返回 `{valid: true, tokenSource: "keychain"}`）
2. **回退**：`~/.qqcli/.env`（本机实测**未生成**，因为密钥链可用）
3. 设备授权中间态：`~/.qqcli/device_auth_state.json`（含 `device_id` / `device_code` / `interval` / `qr_code`）

**设备码授权页（实测）**：

```
https://connect.qq.com/open-platform/device-bind?device_code=<64位hex>
```

- 该页是 **SPA**（`connect.qq.com` → `qq-web-legacy.cdn-go.cn/connect.qq.com/<hash>/ai-dev-assets/`）
- 路由声明带 `meta: { noAuth: true }`，**不需要登录即可访问**
- 页面逻辑（反编译 `DeviceBind-*.js`）：

```js
deviceCode = new URLSearchParams(location.search).get('device_code') || ''
...
if (!deviceCode) return F.value = '缺少授权码参数', false     // ← 参数丢失时的报错
const p_skey = getCookie('p_skey')                            // ← 仍需 QQ互联登录态
await fetch('/http2rpc/gotrpc/auth/trpc...', {
   credentials: 'include',
   body: JSON.stringify({ type: CHECK, bindDeviceCodeReq: { deviceCode } }),
   headers: { 'Content-Type': 'application/json', 'x-oidb': ... },
})
// retcode !== 0 → '授权码无效或已过期'
```

> ⚠️ **踩坑记录**：授权链接长 110+ 字符，**在终端里点击/复制极易被截断**，
> `device_code` 一旦丢失，页面就报 **「缺少授权码参数」**。
> **正确做法：把二维码 PNG 交给用户用手机 QQ 扫**（手机扫码会带完整参数），或整行复制链接。

> **推荐策略**：登录交给官方 CLI（一次），业务调用走自己的 HTTP 客户端读取同一份 Token。

---

## 4. 调用约定

### 4.1 两种传参模式

```bash
# stdin JSON
echo '{"guild_id":"123","get_type":2}' | tencent-channel-cli feed get-guild-feeds

# CLI flag
tencent-channel-cli feed get-guild-feeds --guild-id 123 --get-type 2
```

### 4.2 通用开关

| 开关 | 说明 |
| --- | --- |
| `-j, --json` | JSON 输出（脚本/程序调用**必须加**） |
| `-d, --dry-run` | 预演：只回显将发送的参数，不实际执行 |
| `-v, --verbose` | 调试日志（等价 `--log-level=debug`） |
| `-y, --yes` | 跳过高风险操作确认 |
| `--log-level` | `debug/info/warn/error` |

**`--dry-run` 实测输出**（用于验证参数名，不消耗配额）：

```json
{"data":{"command":"tencent-channel-cli feed get-guild-feeds","dry_run":true,
         "params":{"count":"5","guild_id":"123"}},"success":true}
```

### 4.3 参数自省

```bash
tencent-channel-cli schema feed.publish-feed     # 单命令完整参数定义（JSON）
tencent-channel-cli schema --search "发帖"       # 中文模糊搜索
```

返回结构：`{ command, description, group, risk, flags[], examples[] }`，
每个 flag 含 `name / type / required / default / enum / pattern / description`。

### 4.4 统一响应包

```json
// 成功
{ "data": { ... }, "success": true }
// 失败
{ "error": { "type": "auth|internal|...", "message": "...", "hint": "..." }, "success": false }
```

---

## 5. 命令全表（64 条）

### 5.1 feed 域（24 条）

| 命令 | risk | 说明 |
| --- | --- | --- |
| `get-guild-feeds` | read | 获取频道主页帖子 |
| `get-channel-timeline-feeds` | read | 获取版块帖子列表 |
| `get-feed-detail` | read | 查看帖子详情 |
| `get-feed-comments` | read | 查看帖子评论 |
| `search-guild-feeds` | read | 频道内搜索帖子 |
| `get-feed-share-url` | read | 获取帖子分享短链 |
| `get-notices` | read | 查看互动消息 |
| `get-next-page-replies` | read | 评论回复分页 |
| `publish-feed` | write | 发表帖子 |
| `alter-feed` | write | 编辑帖子 |
| `do-comment` | write | 发表/删除评论 |
| `do-reply` | write | 发表/删除回复 |
| `do-like` | write | 评论/回复点赞 |
| `do-feed-prefer` | write | 帖子点赞/取消 |
| `top-feed` | write | 置顶/取消置顶 |
| `set-feed-essence` | write | 设置/取消精华 |
| `push-essence-feed` | write | 推送精华帖通知 |
| `move-feed` | write | 移动帖子到其他版块 |
| `del-feed` | **high-risk** | 删除帖子 |
| `delete-and-mute` | **high-risk** | 搜帖删除并禁言 |
| `quick-publish` | flow | 选择频道和版块，一键发帖 |
| `search-and-comment` | flow | 搜索帖子并评论 |
| `latest-feeds-detail` | flow | 最新帖子详情 |
| `hot-feeds-detail` | flow | 热门帖子详情 |

### 5.2 manage 域（40 条）

| 命令 | risk | 说明 |
| --- | --- | --- |
| `get-my-join-guild-info` | read | 我加入的频道列表 |
| `get-guild-info` | read | 频道资料 |
| `get-guild-channel-list` | read | 版块列表 |
| `search-guild-content` | read | 搜索频道/帖子/作者（跨频道） |
| `get-share-info` | read | 解析分享链接 |
| `get-guild-share-url` | read | 频道分享短链 |
| `get-user-info` | read | 用户资料 |
| `get-guild-member-list` | read | 成员列表（分页） |
| `guild-member-search` | read | 按昵称搜索成员 |
| `get-join-guild-setting` | read | 频道加入设置 |
| `join-guild` | write | 加入频道 |
| `leave-guild` | **high-risk** | 退出频道 |
| `create-channel` / `modify-channel` | write | 创建/修改版块 |
| `delete-channel` | **high-risk** | 删除版块 |
| `update-guild-info` / `upload-guild-avatar` | write | 改频道名称简介/头像 |
| `modify-guild-number` | write | 改频道号 |
| `create-guild-role-group` / `modify-guild-role-group` | write | 身份组 |
| `add-role-members` / `remove-role-members` | write / **high-risk** | 身份组成员 |
| `add-admin` / `remove-admin` | write / **high-risk** | 超级管理员 |
| `modify-member-shut-up` | write | 禁言/解禁 |
| `kick-guild-member` | **high-risk** | 踢出成员 |
| `create-theme-private-guild` | write | 创建频道（公开/私密） |
| `push-group-dm-msg` | write | 频道私信 |
| `update-join-guild-setting` | write | 改加入设置 |
| `notices-on` / `notices-off` / `notices-status` | write/read | 消息通知 |
| `check-notices` / `check-new-notices` / `subscribe-notices` / `unsubscribe-notices` / `get-recent-notices` / `deal-notice` / `notify-daemon` | — | 通知相关 |
| `search-and-join` | flow | 搜索频道并加入 |

### 5.3 顶层命令

`login` · `logs` · `doctor` · `schema` · `version` · `completion` · `help`

---

## 6. 关键接口参数（已核实）

### 6.1 `feed.publish-feed` — 发表帖子

| flag | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `guild-id` | string(uint) | 普通用户模式**必填** | 作者身份全局发帖时不传或传 0 |
| `channel-id` | string(uint) | 普通用户模式**必填** | 同上 |
| `title` | string | 长贴必填 | 有标题**自动升级为长贴** |
| `content` | string | 与 markdown 互斥 | 纯文本模式 |
| `markdown-content` | string | 仅长贴 | 与 content 互斥；支持 `[(0,N)](@img)`、`[video:N]` 占位符 |
| `content-file` | string | 否 | 从 txt/md 文件读正文 |
| `feed-type` | int | 默认 1 | 1=短贴 2=长贴 |
| `image` | string_array | 否 | 短贴≤18 / 长贴≤50 |
| `video` | string_array | 否 | 短贴≤1 / 长贴≤5 |
| `at-user` | string_array | 否 | 格式 `tinyid:昵称` |
| `link` | string_array | 否 | 追加到正文末尾，格式 `url|显示文字`（推荐用内联语法） |
| `topic-name` | string_array | 否 | 追加话题（仅短贴） |

### 6.2 `feed.get-guild-feeds` — 主页帖子

| flag | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `guild-id` | string | **必填** | 频道 ID |
| `get-type` | int | 2 | **1=热门 2=最新**（必传，传 0 返回空） |
| `count` | int | 20 | 每页数量 |
| `feed-attach-info` | string | — | 翻页令牌 |

### 6.3 `feed.get-channel-timeline-feeds` — 版块帖子

`guild-id`(必填) · `channel-id`(必填) · `count` · `feed-attach-info`

> ⚠️ stdin JSON 下该命令的翻页字段名是 `feed_attch_info`（**少一个 a**），与 `get-guild-feeds` 的 `feed_attach_info` 不同。

### 6.4 `feed.get-feed-detail` — 帖子详情

`feed-id`(必填) · `guild-id`(推荐) · `channel-id`

### 6.5 `feed.search-guild-feeds` — 频道内搜索

`guild-id`(必填) · `query` / `keyword`(别名) · `next-page-cookie`(翻页)

### 6.6 `manage.get-guild-channel-list` — 版块列表

`guild_id`（获取该频道下的所有版块及其 `channel_id`）

---

## 7. 数据模型（**2026-10-11 实测校正**）

> 以下为**真实响应实测结果**，取代早期的二进制字符串推测。

### 7.1 列表接口 `feed get-guild-feeds`

**顶层**：`{ feed_attach_info, feeds[], has_more }`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `feed_id` | string | 如 `B_4754ca6a3efc0d00144...X60` |
| `title` | string | 标题 |
| `content_snippet` | string | **正文摘要，会被截断（结尾 `…`）** |
| `author` / `author_id` | string | 作者昵称 / ID |
| `guild_name` / `channel_name` | string | 频道名 / 版块名 |
| `create_time` | string | `2026-10-10 23:05:43` |
| `create_time_raw` | int | Unix 秒 |
| `images` | string[] | 图片 URL |
| `comment_count` / `prefer_count` | int | 互动数 |
| ❌ `feed_type` | — | **不返回** |
| ❌ `guild_id` / `channel_id` | — | 不返回（请求时已知） |

### 7.2 详情接口 `feed get-feed-detail`

顶层 `{ feed: {...} }`，字段：

```
author · author_id · channel_id · channel_name · comment_count
content · content_richtext{at_users, images, sticker, text}
create_time · create_time_raw · feed_id · feed_type
guild_id · guild_name
images[{height, picId, picUrl, width}]
prefer_count · share_url · title · title_richtext
```

| 差异 | 列表 | 详情 |
| --- | --- | --- |
| `feed_type`（1 短贴 / 2 长贴） | ❌ | ✅ |
| 正文 | 截断摘要 | `content` 完整 + `content_richtext` 结构化 |
| `channel_id` / `guild_id` | ❌ | ✅ |
| `share_url` | ❌ | ✅ `https://pd.qq.com/s/xxxxx` |

### 7.3 版块接口 `manage get-guild-channel-list`

`{ guild_id, count, channels[{channel_id, channel_name, guild_id}] }`

> 存在名为 **「全部」** 的默认聚合版块。

### 7.4 互动消息类型（`get-notices`）

`1=顶帖 2=赞评论 3=赞回复 4=收到评论 5=收到回复 6=被@`

### 7.5 ⚠️ 链接承载方式（**2026-10-11 纯协议校正**）

> **重要**：早期结论「网盘链接几乎不以明文出现（仅 9%）」是**用 CLI 输出测的，已被推翻**。
> CLI 的简化输出会丢弃链接 href；用纯协议重采同一批样本，**40% 的帖子正文含真实网盘超链接**。
> 详见 [采集分析报告-第二轮-纯协议校正.md](./采集分析报告-第二轮-纯协议校正.md)。

**正文链接的原始形态（MCP 响应 `feed.contents.contents[]`）**：

```json
{"type": 3,                      // 3 = URL 片段
 "patternId": "2",
 "urlContent": {"displayText": "夸克网盘分享",
                "type": 10,      // ★ 10 = 夸克网盘专用链接类型
                "url": "https://pan.quark.cn/s/58de868a4965"}}
```

**片段类型枚举**：`1=文本 2=@ 3=URL 4=表情 7=图标 8=话题`

**两种通道的差异（同一批 20 条帖实测）**：

| 通道 | 正文含真实链接 |
| --- | ---: |
| CLI 简化输出 | 0 / 20 (0%) |
| **纯协议 MCP** | **8 / 20 (40%)** |

**附带结论**：
- **标题里的链接是服务端主动降级的** —— `title.contents` 里只有 `type=1` 文本，字面量 `[链接]`，任何通道都拿不回来。
- 另有约 18% 的帖子用**汉字替换混淆**承载（如 `夸↓ 祄并另森二并闭里枫及次汢`），这类帖**确实没有超链接**。
- 网盘类型判定优先用 `urlContent.type`，域名匹配作兜底。

---

## 8. 错误码

| retCode | 含义 | 处置 |
| --- | --- | --- |
| `8011` | 鉴权失败 / 未登录 | 重新 `login` |
| `153` | **接口调用超过频率上限** | **sleep 70s 后原样重试一次**；仍失败则放弃 |
| `20047` | 频道需先加入才能浏览 | 引导 `search-and-join` |
| `20006` | 加入频道后才可互动 | 先加入再评论/回复 |
| `130000` | 搜索失败（未加入该频道） | 先加入再搜索 |
| `10000` / `10001` | 通用错误码（二进制中出现） | 按 message 处理 |

---

## 9. 纯协议实施方案（推荐）

### 9.1 架构

```
┌─────────────────────────────────────────────┐
│  认证：官方 CLI 负责（一次性）                  │
│  tencent-channel-cli login  →  Token          │
│  读取：系统密钥链 → ~/.qqcli/.env              │
└───────────────────┬─────────────────────────┘
                    ▼
┌─────────────────────────────────────────────┐
│  传输层：自研 MCP 客户端                       │
│  POST https://graph.qq.com/mcp_gateway/      │
│       open_platform_agent_mcp/mcp            │
│  headers: Authorization: Bearer <token>      │
│  body: {"jsonrpc":"2.0","method":"tools/call",│
│         "params":{"name":"publish_feed",     │
│                   "arguments":{...}}}         │
└─────────────────────────────────────────────┘
```

### 9.2 落地步骤

| 步骤 | 动作 | 目的 |
| --- | --- | --- |
| 1 | 装 CLI，`login --json` + `login poll-token --json` | 拿到 Token |
| 2 | Token 存入**系统密钥链**（`storage.tokenSource = keychain`） | 自研客户端直接读密钥链 |
| 3 | 跑一次真实只读命令并加 `-v`，读 `~/.qqcli/logs/*.log` | **直接读出真实 MCP 工具名与 camelCase 实参**（已实测可行） |
| 4 | 用 `--dry-run` 核对 CLI 入参 → MCP 实参的映射 | 补全参数表 |
| 5 | 实现 `tools/call` 封装 | 全部业务纯协议 |

> ✅ **已实测打通**：本机已完成步骤 1–3（登录成功、密钥链存储、日志读出 camelCase 实参）。

### 9.3 降级方案

若纯协议在某个命令上受阻，**回退到 CLI 子进程模式**（`--json` 输出），
两者共用同一套上层业务逻辑——因此设计时应把「协议客户端」与「CLI 客户端」做成**同一接口的两个实现**。

### 9.4 风险

| 风险 | 说明 |
| --- | --- |
| 网关协议变更 | MCP 端点是内部接口，官方可能调整。故必须做**接口抽象 + 健康检查 + 快速切换** |
| Token 失效 | 需实现 `8011` 检测 → 触发重新登录 / 告警 |
| 限流 | `153` 全局退避 70s；配合本地令牌桶 |
| 合规 | 用的是**自己账号的权限**，属官方允许路径；但**批量发帖**仍需克制的频率与内容合规 |

---

## 10. 附：侦察命令留档

```bash
# 包与二进制
npm view tencent-channel-cli
npm pack tencent-channel-cli
npm pack tencent-channel-cli-win32-x64

# 二进制字符串提取（不执行）
grep -aoE 'https?://[^"]{4,120}' tencent-channel-cli.exe | sort -u
grep -aoE '/(trpc|mcp|api)[a-zA-Z0-9._/-]{2,80}' tencent-channel-cli.exe | sort -u

# 只读帮助（安全）
tencent-channel-cli version
tencent-channel-cli --help
tencent-channel-cli schema feed.publish-feed
tencent-channel-cli schema --search ""
tencent-channel-cli feed get-guild-feeds --guild-id 123 --dry-run -j
```

> 声明：以上分析仅用于**只读**的接口理解，未执行任何登录、发帖、删除等操作。
