# API 文档

| 项 | 内容 |
| --- | --- |
| 文档版本 | v0.2.0 |
| 更新日期 | 2026-10-11 |
| 适用范围 | ① 本系统对外 REST 接口 ② 对腾讯频道 CLI / MCP 的调用清单 ③（Phase 2）PanSou 对接 |

---

## 目录

- [一、约定](#一约定)
- [二、本系统 REST 接口](#二本系统-rest-接口)
  - [2.0 本机运营台接口（现行实现）](#20-本机运营台接口现行实现)
  - [2.1 频道与版块](#21-频道与版块)
  - [2.2 采集任务](#22-采集任务)
  - [2.3 帖子数据](#23-帖子数据)
  - [2.4 资源链接](#24-资源链接)
  - [2.5 分析任务与产出](#25-分析任务与产出)
  - [2.6 Agent](#26-agent)
  - [2.7 统计与系统](#27-统计与系统)
  - [2.8 鉴权](#28-鉴权)
- [三、腾讯频道通道接口](#三腾讯频道通道接口)
  - [3.1 通道抽象](#31-通道抽象)
  - [3.2 MCP 协议（纯协议主通道）](#32-mcp-协议纯协议主通道)
  - [3.3 CLI 降级通道](#33-cli-降级通道)
  - [3.4 读接口清单](#34-读接口清单)
  - [3.5 写接口清单（Phase 2）](#35-写接口清单phase-2)
  - [3.6 关键接口参数](#36-关键接口参数)
- [四、网盘通道 —— 迅雷（复用 redian 实现）](#四网盘通道--迅雷复用-redian-实现)
  - [4.1 CLI 命令](#41-cli-命令)
  - [4.2 内部函数接口](#42-内部函数接口)
  - [4.3 简介处理口径](#43-简介处理口径)
  - [4.4 素材源（发布选材）](#44-素材源发布选材)
  - [4.5 成人内容过滤（默认开启，只挡硬性标记）](#45-成人内容过滤默认开启只挡硬性标记)
  - [4.6 简介是硬要求](#46-简介是硬要求)
- [五、每日运营编排（CLI）](#五每日运营编排cli)
  - [5.1 命令](#51-命令)
  - [5.1.1 直链解析（不走签名服务的主路径）](#511-直链解析不走签名服务的主路径)
  - [5.2 publish_target 台账（"每天发新的频道"的机制）](#52-publish_target-台账每天发新的频道的机制)
  - [5.3 计划任务](#53-计划任务)
- [六、（Phase 2）PanSou 对接](#六phase-2pansou-对接)
- [七、错误码](#七错误码)
- [八、变更记录](#八变更记录)

---

## 一、约定

| 项 | 约定 |
| --- | --- |
| 基础路径 | `/api/v1` |
| 请求格式 | `Content-Type: application/json` |
| 鉴权 | `Authorization: Bearer <JWT>` |
| 时间格式 | ISO 8601（`2026-10-11T00:10:00+08:00`） |
| 统一响应 | `{ "code": 0, "msg": "ok", "data": <T> }` |
| 分页参数 | `page`（从 1 开始）、`page_size`（默认 20，最大 100） |
| 分页响应 | `{ "items": [...], "total": 100, "page": 1, "page_size": 20 }` |

**失败响应**

```json
{ "code": 42900, "msg": "触发平台频率限制（retCode 153），已退避重试", "data": null }
```

---

## 二、本系统 REST 接口

> ⚠️ **2026-11-20 更正：下面 2.1–2.8 的 `/api/v1/*` 是早期设计稿，代码里没有实现**
> （`grep -rn "api/v1" src/` 零命中）。当前**唯一在跑**的对外接口是
> **2.0 本机运营台接口**（`http.server`，只绑 `127.0.0.1`），见下节。
> 2.1–2.8 保留作未来开放 REST 层时的规格参考。

### 2.0 本机运营台接口（现行实现）

实现在 `src/qqdrive/webui/server.py`（`Handler.do_GET` / `do_POST` / `do_PUT`）。

**通用约定**

| 项 | 约定 |
| --- | --- |
| 监听地址 | `127.0.0.1:8765` 起顺延找空位；**不对外** |
| 响应格式 | `{"ok": true, "data": …}` / `{"ok": false, "error"/"message": …}` |
| 读接口 | `GET`，无鉴权 |
| 写接口 | `POST`/`PUT`，必须带 `X-QQ-Token: <页面注入的令牌>` |
| CSRF 二次校验 | `Origin`/`Referer` 若是本机之外的主机 ⇒ 403 |
| 状态码 | `200` 成功 / `400` 业务拒绝 / `403` CSRF·令牌失败 / `404` 未知路径 / `409` 互斥占用 / `413` 请求体过大 / `500` 内部错误 |

**读接口（GET）**

| 接口名称 | 路径 | 参数 | 说明 |
| --- | --- | --- | --- |
| 健康检查 | `/api/health` | — | 返回数据根目录与自举提示 |
| 首屏大数字 | `/api/overview` | — | 今日发帖、存活率、池子规模等 |
| 轮次列表 | `/api/rounds` | `n`（默认 12） | 按 `run.log` 的 `run at` 切轮统计 |
| 计划任务 | `/api/plan` | — | 调度时间、下一轮、今日进度、可调参数 |
| 发帖号池 | `/api/accounts` | — | 各号启用/冻结状态 |
| 频道池 | `/api/pool` | — | `publish_target` 台账 |
| 黑名单 | `/api/blocklist` | — | 版块级不可发记录 |
| 投放目标 | `/api/targets` | — | 按存活率排序的目标清单 |
| 日志尾随 | `/api/log` | `offset`（-1 = 全部） | 增量拉 `run.log` |
| 日报 | `/api/report` | `name`（空 = 最新） | `data/daily/*.md` |
| 跑一轮状态 | `/api/run/status` | `since`（行号） | 增量拉本轮日志 + 报告 |
| 扫码登录 | `/api/account/login` | — | 含 `suggest`（建议别名） |
| 群引流设置 | `/api/group` | — | 文案、链接、二维码状态 |
| 补入频道 | `/api/join` | `since` | 补群任务进度 |
| **卡密状态** | `/api/license` | — | `state` ∈ `unactivated`/`active`/`grace`/`expired`/`clock_tamper`；未启用时为 `off` |

**`/api/license` 响应示例**

```json
{
  "ok": true,
  "data": {
    "state": "active",
    "machine": "0123456789abcdef0123456789abcdef",
    "product": "wanp",
    "server": "https://wanp.tian1she.xyz",
    "card": "14f4…58e0",
    "expires_at": "2027-01-01 00:00:00",
    "last_ok_server_ts": "2026-11-20 09:00:00",
    "grace_left_days": 1.0
  }
}
```

> `LICENSE_ENFORCE=0`（`build_from_config` 返回 `None`）时返回
> `{"state": "off", "machine": "", "note": "LICENSE_ENFORCE=0，未启用授权"}`。
> `unactivated` 分支只含 `state/machine/product/server` 四个字段。

**写接口（POST/PUT，均需 `X-QQ-Token`）**

| 接口名称 | 方式 | 路径 | 请求体 | 说明 |
| --- | --- | --- | --- | --- |
| 跑一轮 | `POST` | `/api/run` | `{dry_run?, targets?, stages?}` | 与补群互斥，占用时 409 |
| 设频道来源 | `POST` | `/api/pool/source` | `{guild_id, source}` | 台账「来源」备注 |
| 调运营参数 | `POST` | `/api/plan/params` | 见 `plan.set_params` | 改 `.env` 中的运营参数 |
| 启动扫码登录 | `POST` | `/api/account/login` | `{label?}` | 返回二维码路径 |
| 取消扫码 | `POST` | `/api/account/login/cancel` | — | |
| 撤销黑名单 | `POST` | `/api/unblock` | `{guild_id, channel_id}` | |
| 存群引流 | `POST` | `/api/group` | `{caption?, url?, drop_qr?}` | 写入 `.env` |
| 补群预演 | `POST` | `/api/join/plan` | `{label?}` | 只查不写 |
| 启动补群 | `POST` | `/api/join/start` | `{label?, gap?, limit?}` | 与跑一轮互斥 |
| 停止补群 | `POST` | `/api/join/cancel` | — | |
| **激活卡密** | `POST` | `/api/license/activate` | `{card}` | 同机重复激活 = 续期 |
| **立即心跳** | `POST` | `/api/license/heartbeat` | `{}` | 强制联系服务器续期 |
| 上传二维码 | `PUT` | `/api/group/qr` | 原始图片字节 | 头 `X-File-Name`；上限 `G.MAX_QR_BYTES` |

**静态资源（GET，无鉴权）**

| 路径 | 说明 |
| --- | --- |
| `/` · `/index.html` | 运营台单页（结构） |
| `/static/app.css` | 样式 |
| `/static/app.js` | 脚本；服务端把其中的 `__CSRF_TOKEN__` 替换成真令牌 |
| `/static/reward.jpg` | 页脚打赏码 |

> 三个前端文件按 `index.html`（结构）+ `app.css` + `app.js` 拆分（2026-11-20），
> 资源 URL 带 `?v=<启动随机值>`；响应统一 `Cache-Control: no-store`。
> ⚠️ `app.js` 必须由服务端注入令牌 —— 直接用浏览器打开磁盘上的文件会 403。

**`/api/license/activate` 请求/响应示例**

```json
// 请求
{ "card": "ABCD-1234-EFGH-5678" }

// 成功 200
{ "ok": true, "message": "激活成功，到期 2027-01-01 00:00:00" }

// 失败 400（卡密错 / 已被禁用 / 机器码不符 / 服务器不可达）
{ "ok": false, "message": "卡密不存在" }
```

> ⚠️ 写接口的 `X-QQ-Token` 每次启动随机生成并注入页面；**没有它一律 403**。
> 这是本机服务的唯一门禁（另有 Origin/Referer 校验），不能省。

---

### 2.1 频道与版块（⚠️ 设计稿，未实现）

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 搜索频道 | `GET` | `/api/v1/guilds/search` | Query: `keyword`；对应 `search-guild-content` |
| 我加入的频道 | `GET` | `/api/v1/guilds/mine` | 对应 `get-my-join-guild-info`；含是否已加入标记 |
| 频道详情 | `GET` | `/api/v1/guilds/{guild_id}` | 对应 `get-guild-info` |
| 登记频道到本地 | `POST` | `/api/v1/guilds` | 把目标频道加入采集范围 |
| 更新频道配置 | `PATCH` | `/api/v1/guilds/{guild_id}` | 采集开关、备注等 |
| 版块列表 | `GET` | `/api/v1/guilds/{guild_id}/boards` | 对应 `get-guild-channel-list` |
| 解析分享链接 | `GET` | `/api/v1/resolve` | Query: `url`；对应 `get-share-info` |
| 加入频道 | `POST` | `/api/v1/guilds/{guild_id}/join` | 对应 `join-guild` / `search-and-join` |

**搜索频道 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "items": [
      { "guild_id": "123456", "guild_name": "示例资源频道",
        "member_count": 12000, "is_public": true, "joined": false }
    ],
    "total": 1, "page": 1, "page_size": 20
  }
}
```

### 2.2 采集任务

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 创建采集任务 | `POST` | `/api/v1/collect-jobs` | 见下 |
| 采集任务列表 | `GET` | `/api/v1/collect-jobs` | Query: `guild_id`, `status`, `page`, `page_size` |
| 立即执行 | `POST` | `/api/v1/collect-jobs/{job_id}/run` | |
| 采集日志 | `GET` | `/api/v1/collect-logs` | Query: `job_id`, `ret_code`, `page`, `page_size` |
| 配额探测报告 | `GET` | `/api/v1/collect-logs/rate-probe` | **反推平台真实限流阈值**（基于 `153` 记录） |

**创建采集任务 - 请求参数**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `guild_id` | string | 是 | 目标频道 |
| `channel_ids` | string[] | 否 | 限定版块；空表示全部 |
| `mode` | string | 是 | `snapshot`（全量基线）/ `incremental`（增量）/ `search`（关键词回溯） |
| `keyword` | string | 否 | `mode=search` 时必填 |
| `get_type` | int | 否 | 1=热门 2=最新，默认 2 |
| `max_pages` | int | 否 | 默认 50 |
| `with_detail` | bool | 否 | 是否补全帖子详情（消耗更多配额） |
| `with_comments` | bool | 否 | 是否补全评论 |
| `cron` | string | 否 | 增量模式的调度表达式 |

**响应示例**

```json
{ "code": 0, "msg": "ok", "data": { "job_id": 7, "status": "pending" } }
```

**配额探测报告 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "window": "2026-10-11T00:00+08:00/2026-10-11T01:00+08:00",
    "requests": 120,
    "rate_limited_153": 3,
    "first_153_at": "2026-10-11T00:42:11+08:00",
    "observed_min_interval_s": 1.8,
    "suggested_qps": 0.5
  }
}
```

### 2.3 帖子数据

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 帖子列表 | `GET` | `/api/v1/feeds` | Query: `guild_id`, `channel_id`, `author_tiny_id`, `feed_type`, `link_style`, `kw`, `since`, `until` |
| 帖子详情 | `GET` | `/api/v1/feeds/{feed_id}` | 含内容片段与互动快照 |
| 帖子原始响应 | `GET` | `/api/v1/feeds/{feed_id}/raw` | 返回采集时的原始 JSON（`feed.raw`） |
| 帖子评论 | `GET` | `/api/v1/feeds/{feed_id}/comments` | |
| 帖子互动趋势 | `GET` | `/api/v1/feeds/{feed_id}/metrics` | 多次快照序列 |
| 作者列表 | `GET` | `/api/v1/authors` | Query: `guild_id`, 按发帖量排序 |
| 作者画像 | `GET` | `/api/v1/authors/{tiny_id}` | |

**帖子列表 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "items": [
      {
        "feed_id": "B_xxxx",
        "guild_id": "123456",
        "channel_id": "789012",
        "channel_name": "资源分享",
        "author_tiny_id": "1441152xxxxxxxx",
        "feed_type": 2,
        "title": "【合集】示例剧集 4K 全集",
        "content_text": "……",
        "is_markdown": true,
        "topic_names": ["影视", "4K"],
        "image_count": 3,
        "video_count": 0,
        "weighted_len": 420,
        "link_style": "inline",
        "create_time": "2026-10-10T20:15:00+08:00",
        "collected_at": "2026-10-11T00:12:00+08:00",
        "metrics": { "like_count": 12, "comment_count": 4 }
      }
    ],
    "total": 1, "page": 1, "page_size": 20
  }
}
```

### 2.4 资源链接

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 资源链接列表 | `GET` | `/api/v1/resource-links` | Query: `pan_type`, `guild_id`, `feed_id`, `page` |
| 网盘类型分布 | `GET` | `/api/v1/resource-links/stats` | Query: `guild_id` |
| 导出资源池 | `GET` | `/api/v1/resource-links/export` | Query: `format=csv\|json` |

**资源链接 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "items": [
      {
        "id": 1,
        "feed_id": "B_xxxx",
        "pan_type": "quark",
        "url": "https://pan.quark.cn/s/xxxxxxxx",
        "password": "1234",
        "extracted_at": "2026-10-11T00:12:30+08:00"
      }
    ],
    "total": 1, "page": 1, "page_size": 20
  }
}
```

### 2.5 分析任务与产出

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 创建分析任务 | `POST` | `/api/v1/analysis-runs` | 见下 |
| 分析任务列表 | `GET` | `/api/v1/analysis-runs` | |
| 分析任务详情 | `GET` | `/api/v1/analysis-runs/{run_id}` | 含进度与统计 |
| 频道画像 | `GET` | `/api/v1/guilds/{guild_id}/profile` | `ChannelProfile` |
| 发帖模板库 | `GET` | `/api/v1/guilds/{guild_id}/patterns` | `PostingPattern[]` |
| 导出分析报告 | `GET` | `/api/v1/analysis-runs/{run_id}/report` | Query: `format=md\|html\|json` |

**创建分析任务 - 请求参数**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `guild_id` | string | 是 | 目标频道 |
| `scope` | object | 否 | 样本范围：`since` / `until` / `channel_ids` / `limit` |
| `dimensions` | string[] | 否 | 分析维度：`structure` / `link_style` / `semantics` / `authors` / `timing` |
| `use_llm` | bool | 否 | 是否启用语义分析（默认 false） |
| `llm_max_sample` | int | 否 | 送 LLM 最大样本数 |
| `sample_strategy` | string | 否 | `stratified`（分层，默认）/ `recent` / `top` |

**频道画像 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "guild_id": "123456",
    "feed_total": 1820,
    "short_ratio": 0.62,
    "top_topics": [["影视", 340], ["4K", 210], ["合集", 155]],
    "pan_type_dist": { "quark": 420, "baidu": 310, "aliyun": 180, "115": 60 },
    "active_authors": [["1441152xxx", 96], ["1441152yyy", 71]],
    "peak_hours": [20, 21, 22, 12],
    "link_style_dist": { "inline": 0.58, "link_flag": 0.12, "bare": 0.22, "none": 0.08 },
    "patterns": [
      {
        "name": "剧集更新贴",
        "feed_type": 2,
        "title_template": "【合集】{title} {season} {quality}",
        "body_structure": ["钩子", "简介", "链接区", "免责"],
        "link_style": "inline",
        "topic_names": ["影视", "合集"],
        "image_range": [1, 6],
        "typical_hours": [20, 21],
        "sample_feed_ids": ["B_aaa", "B_bbb"],
        "confidence": 0.82
      }
    ]
  }
}
```

> `link_style_dist.bare` 的占比即是**低质发帖比例**（裸链接不可点击），是很有价值的运营指标。

### 2.6 Agent

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 下发 Agent 任务 | `POST` | `/api/v1/agent/tasks` | Body: `goal`, `mode`, `budget` |
| 查询任务 | `GET` | `/api/v1/agent/tasks/{task_id}` | 状态、步数、工具调用轨迹 |
| 查询轨迹 | `GET` | `/api/v1/agent/tasks/{task_id}/trace` | 每步：工具、参数、结果摘要、耗时 |
| 取消任务 | `POST` | `/api/v1/agent/tasks/{task_id}/cancel` | |
| 可用工具列表 | `GET` | `/api/v1/agent/tools` | 返回工具名、描述、参数 schema |

**下发 Agent 任务 - 请求示例**

```json
{
  "goal": "分析频道 123456 的网盘资源发帖套路，并给出可复用模板",
  "mode": "pipeline",
  "budget": { "max_tool_calls": 200, "max_llm_cost_usd": 5 }
}
```

**响应示例**

```json
{ "code": 0, "msg": "ok", "data": { "task_id": "t_20261011_001", "status": "running" } }
```

> **Phase 1 安全约束**：`/api/v1/agent/tools` 只返回 `read` 类工具；
> 所有 `write` / `high-risk-write` 命令**不注册**，调用即返回 `40300`。

### 2.7 统计与系统

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 仪表盘 | `GET` | `/api/v1/stats/dashboard` | 采集量、帖子数、资源数、限流次数 |
| 通道健康 | `GET` | `/api/v1/health/channel` | Token 状态、连通性、当前 transport |
| 通道自检 | `POST` | `/api/v1/health/channel/probe` | 对应 CLI `doctor` |
| 获取系统配置 | `GET` | `/api/v1/config` | 敏感项脱敏 |
| 更新系统配置 | `PATCH` | `/api/v1/config` | |

**通道健康 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "transport": "mcp",
    "token_present": true,
    "token_source": "file",
    "authorized": true,
    "connectivity": "ok",
    "last_153_at": "2026-10-11T00:42:11+08:00",
    "cli_version": "1.0.10"
  }
}
```

### 2.8 鉴权

| 接口名称 | 方式 | 路径 |
| --- | --- | --- |
| 登录（本系统后台） | `POST` | `/api/v1/auth/login` |
| 校验令牌 | `POST` | `/api/v1/auth/verify` |
| 登出 | `POST` | `/api/v1/auth/logout` |
| 腾讯频道授权引导 | `POST` | `/api/v1/auth/channel/login` | 触发官方 CLI 登录流程，返回二维码/链接 |

> `auth/channel/login` **不实现**设备码协议，只负责**调起官方 CLI** 并回显 `verification_uri` 与二维码路径。

---

## 三、腾讯频道通道接口

### 3.1 通道抽象

所有频道能力经统一接口调用，屏蔽传输差异：

```python
class BaseChannelClient(ABC):
    @abstractmethod
    async def call(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """action: kebab-case 命令名（如 "get-guild-feeds"）
        arguments: snake_case 参数（如 {"guild_id": "123", "get_type": 2}）"""
```

| 实现 | 传输 | 用途 |
| --- | --- | --- |
| `MCPClient` | 直连 MCP 网关 | **主通道（纯协议）** |
| `CLIClient` | `tencent-channel-cli` 子进程 | 降级兜底 |

配置 `CHANNEL_TRANSPORT=mcp|cli` 切换。

### 3.2 MCP 协议（纯协议主通道）

**端点**

```http
POST https://graph.qq.com/mcp_gateway/open_platform_agent_mcp/mcp
Content-Type: application/json
Authorization: Bearer <token>
```

**请求体（JSON-RPC 2.0）**

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "get_guild_feeds",
    "arguments": { "guild_id": "123456", "get_type": 2, "count": 20 }
  }
}
```

**约定**

| 项 | 约定 |
| --- | --- |
| 命令名映射 | CLI `kebab-case` → MCP `snake_case`（如 `get-guild-feeds` → `get_guild_feeds`） |
| 参数键名 | **snake_case**（与 CLI 的 stdin JSON 字段一致） |
| 响应还原 | 网关返回可能为 camelCase，需统一还原为 snake_case 后交业务层 |
| 错误分类 | `8011` → `AuthError`；`153` → `RateLimitError`；其他 → `ChannelError` |

**底层服务**

```
trpc.group_pro.open_developer_console.OpenDeveloperConsoleV2Trpc
```

> 该端点为**内部接口**，官方可能调整。必须保留 `CLIClient` 作为降级路径。

### 3.3 CLI 降级通道

```bash
# 通用形式
tencent-channel-cli <domain> <action> [flags] --json

# 推荐：stdin JSON 传参（避免转义与长度问题）
echo '{"guild_id":"123456","get_type":2}' | tencent-channel-cli feed get-guild-feeds --json
```

| 项 | 约定 |
| --- | --- |
| 输出 | 统一为 `{"success":bool,"data":...}` / `{"success":false,"error":{...}}` |
| Windows | 优先 `tencent-channel-cli.cmd`（`.ps1` 可能被策略拦截导致**卡死**） |
| 超时 | 子进程必须设超时并强制 kill |
| 自省 | `tencent-channel-cli schema <domain>.<action>` 查参数；`schema --search "<中文>"` 搜索 |
| 预演 | `--dry-run` 只回显参数，不消耗配额（调试利器） |

### 3.4 读接口清单

> Phase 1 只允许调用本表。

| domain | action | 说明 | 用途 |
| --- | --- | --- | --- |
| manage | `get-my-join-guild-info` | 我加入的频道 | 频道发现 |
| manage | `search-guild-content` | 搜索频道/帖子/作者 | 频道发现 |
| manage | `get-guild-info` | 频道资料 | 画像 |
| manage | `get-guild-channel-list` | 版块列表 | 采集范围 |
| manage | `get-share-info` | 解析分享链接 | 输入解析 |
| manage | `get-guild-share-url` | 频道分享短链 | 展示 |
| manage | `get-user-info` | 用户资料 | 作者画像 |
| manage | `get-guild-member-list` | 成员列表 | 作者画像 |
| manage | `guild-member-search` | 按昵称搜成员 | 作者画像 |
| manage | `get-join-guild-setting` | 频道加入设置 | 加入前预检 |
| feed | `get-guild-feeds` | **频道主页帖子** | 采集主接口 |
| feed | `get-channel-timeline-feeds` | **版块帖子列表** | 采集主接口 |
| feed | `get-feed-detail` | **帖子详情** | 正文片段 |
| feed | `get-feed-comments` | 帖子评论 | 互动分析 |
| feed | `get-next-page-replies` | 评论回复分页 | 互动分析 |
| feed | `search-guild-feeds` | **频道内搜索帖子** | 关键词回溯 |
| feed | `get-feed-share-url` | 帖子分享短链 | 展示 |
| feed | `get-notices` | 互动消息 | （可选） |

### 3.5 写接口清单（Phase 2）

> **Phase 1 禁止注册**。

| domain | action | risk | 说明 |
| --- | --- | --- | --- |
| feed | `publish-feed` | write | 发表帖子 |
| feed | `alter-feed` | write | 编辑帖子 |
| feed | `do-comment` | write | 发表/删除评论 |
| feed | `do-reply` | write | 发表/删除回复 |
| feed | `do-feed-prefer` | write | 帖子点赞 |
| feed | `do-like` | write | 评论/回复点赞 |
| feed | `del-feed` | **high-risk** | 删除帖子 |
| feed | `move-feed` | write | 移动帖子 |
| feed | `top-feed` | write | 置顶（需管理权限，本项目不可用） |
| feed | `set-feed-essence` | write | 加精（需管理权限，本项目不可用） |
| manage | `join-guild` / `search-and-join` | write | 加入频道 |
| manage | `create-channel` / `modify-channel` | write | 版块管理（不可用） |
| manage | `leave-guild` / `kick-guild-member` | **high-risk** | 不可用 |

### 3.6 关键接口参数

#### 3.6.1 `feed.get-guild-feeds` — 频道主页帖子

| 参数 | 类型 | 默认 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| `guild_id` | string(uint) | — | ✅ | 频道 ID |
| `get_type` | int | 2 | ✅ | **1=热门 2=最新**（传 0 返回空） |
| `count` | int | 20 | | 每页数量 |
| `feed_attach_info` | string | — | | 翻页令牌（上次返回原样透传） |

#### 3.6.2 `feed.get-channel-timeline-feeds` — 版块帖子

| 参数 | 类型 | 必填 |
| --- | --- | --- |
| `guild_id` | string | ✅ |
| `channel_id` | string | ✅ |
| `count` | int | |
| `feed_attch_info` | string | |

> ⚠️ stdin JSON 下该命令翻页字段名是 `feed_attch_info`（**少一个 a**），与 `get-guild-feeds` 的 `feed_attach_info` 不同。

#### 3.6.3 `feed.get-feed-detail` — 帖子详情

`feed_id`(✅) · `guild_id`(推荐) · `channel_id`

#### 3.6.4 `feed.search-guild-feeds` — 频道内搜索

`guild_id`(✅) · `query`（别名 `keyword`）· `next_page_cookie`（翻页）

> 需**已加入**该频道，否则 `retCode 130000`。

#### 3.6.5 `feed.publish-feed` — 发表帖子（Phase 2）

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `guild_id` / `channel_id` | string(uint) | 普通用户模式**必填** |
| `title` | string | 长贴必填；有标题**自动升级为长贴** |
| `content` | string | 纯文本模式，**不渲染 Markdown**；与 `markdown_content` 互斥 |
| `markdown_content` | string | **仅长贴**；支持 `[(0,N)](@img)`、`[video:N]` 占位符 |
| `content_file` | string | 从 txt/md 读正文 |
| `feed_type` | int | 1=短贴（默认）/ 2=长贴 |
| `image` / `video` | string_array | 短贴 ≤18图/≤1视频；长贴 ≤50图/≤5视频 |
| `at_user` | string_array | 格式 `tinyid:昵称`（**必须 tiny_id**） |
| `link` | string_array | 格式 `url\|显示文字`（推荐内联语法） |
| `topic_name` | string_array | 仅短贴支持 |

**发布要点**

- **裸 URL 不可点击** → 必须 `[显示文字](url)` 内联语法或 `--link`；
- 短贴 ≤1000 **加权字**（中文=1，英文/数字=0.5）；长贴 ≤10000 字；
- 长贴**不支持**话题标签，传入会直接报错；
- 成功后**不返回 `feed_id`**，只返回分享短链。

#### 3.6.6 `manage.join-guild` — 加入频道

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `uint64GuildId` | string(uint) | ✅ | 频道 ID |
| `joinGuildComment` | string | | 附言 |
| `joinGuildAnswers` | | | 入群问题回答 |

⚠️ **字段名是 `uint64GuildId`，不是 `guildId`**。写成 `guildId` 会被服务端 schema 挡回来：

```
requestBody validate failed:
Error at "/uint64GuildId": property "uint64GuildId" is missing
```

这个接口的命名**跟隔壁不一样** —— `get-guild-info` 在 `reqGuildInfos[]` 里用的是裸
`guildId`。同一个网关里两种写法并存，别照着隔壁抄。
（实测踩过：第一轮 daily 的 10 次入群**全部**因为这个失败。）

**失败的两种性质**（`Prospector` 会区分并分别处置）：

| 例子 | 性质 | 处置 |
| --- | --- | --- |
| `频道成员人数已达上限` | **永久** | 记 `channel.join_error`，以后不再试 |
| `需要管理员审批` | 临时 | 留痕但重试，且**排在没试过的后面** |

---

## 四、网盘通道 —— 迅雷（复用 redian 实现）

> 变更点 v0.3（2026-10-12）：新增迅雷渠道。
> **不自己实现** —— 迅雷的 `refresh_token` **兑一次就轮换**，自己再存一份会把
> `D:\code\redian` 踢下线。因此直接调用它的 `app.services.xunlei_transfer`，共用同一套凭据记账。

### 4.1 CLI 命令

```
python -m qqdrive.cli xunlei verify
python -m qqdrive.cli xunlei list [--limit 40]
python -m qqdrive.cli xunlei share <资源名> [--no-intro]
```

| 动作 | 说明 | 是否写操作 | 返回 |
| --- | --- | --- | --- |
| `verify` | 连通性自检 + 配额 | 否 | `{"ok", "message", "quota"}` |
| `list` | 列出盘里可作发布素材的条目 | 否 | `[{name, kind, from, id}]` |
| `share` | 按资源名建**我方**分享链（不转存） | **是** | `{ok, share_url, code, resource, reused, reason, steps}` |

**响应示例**（`share`）：

```json
{
  "ok": true,
  "share_url": "https://pan.xunlei.com/s/VP3fw-u3jV470POXWe91FY-QA1?pwd=9ce6",
  "code": "9ce6",
  "resource": "高性价比人生指南pdf",
  "reused": true,
  "reason": "",
  "steps": ["命中「高性价比人生指南pdf」", "素材 1 项",
            "简介 1 个文件在素材目录内（已复制）"]
}
```

失败时 `ok=false`，原因在 `reason`。**区分"盘里没有"与"渠道不可用"** ——
后者 `reason` 取自 `available()`，前者是 `盘里没有「X」`。

### 4.2 内部函数接口

模块：`qqdrive.services.xunlei`

| 函数 | 说明 |
| --- | --- |
| `available() -> (bool, str)` | 凭据是否可用。**"不可用"≠"没资源"** |
| `verify()` / `quota()` | 转发 redian 的同名函数 |
| `list_dir(parent_id)` | 列某目录直接子项（**翻页**） |
| `list_all()` | 列根目录（5 分钟缓存） |
| `search_pool()` | **可搜池** = 根 + 素材根目录的子项（5 分钟缓存） |
| `find_existing(name)` | 按名找条目（目录优先、长度接近） |
| `list_candidates(limit)` | 列出可发素材 |
| `is_folder(id)` | 该 id 是否目录 |
| `share_existing(ids, with_intro=True, copy_intro=True, expire_days="7")` | 建我方分享链 |
| `share_item(item, with_intro=True)` | 给**已定位**的条目建链（不再按名回搜） |
| `bring_and_share(name, with_intro=True)` | 找素材 → 建链，一步到位 |

⚠️ **检索必须用 `search_pool()` / `list_dir()`，不能用 `list_all()`**：
根目录只有 9 个目录、0 个散文件，**真素材全在「最全文件」「7️⃣9️⃣资源✨」的子目录里**；
`list_all()` 只覆盖根，除那 9 个名字外**什么都找不到**（实测踩过）。

⚠️ **列目录必须用 redian 的 `list_all_files`（翻页）而不是 `list_files`（只发一页）**：
根目录原始 200 条里 197 条是**回收站残留**，单页只能看到 4 条活的。

### 4.3 简介处理口径

需求方口径（2026-10-12）：**「简介复制进去就可以了」**。

```
_batch_copy(简介目录的文件 → 素材目录)  →  share_files([素材目录])
```

即分享出去的是**一个目录**，转存的人打开后「资源 + 简介」都在里面，
而不是「一个目录 + 一个散落的 doc」。

| 情况 | 行为 |
| --- | --- |
| 素材是单个目录 | 把简介**复制进**该目录，再分享目录 |
| 复制失败 | **回退**为把简介并进分享清单（**仍然带简介**） |
| 素材不是目录 | 无处可复制 → 并进分享清单 |
| 简介目录没找到 | 本次不带简介，并在 `steps` 里**明说** |
| 目录里已有同名简介 | **跳过**（幂等），不生成 `简介(1).doc` |

⚠️ 两条纪律：
> · **建链是快照** —— 简介必须在 `share_files` 之前就位，建完再补补不进去；
> · **复制失败 ≠ 不带简介** —— 静默降级是本仓的母题，不做。

### 4.4 素材源（发布选材）

`publish` / `rollout` 新增 `--pan`，素材来源由 `services/source.py` 决定：

| `--pan` | 类 | 素材从哪来 | 需要空间 |
| --- | --- | --- | --- |
| `quark-own`（默认） | `QuarkOwnSource` | **我方夸克盘里已有的**（`qqdrive`） | **否** |
| `quark` | `QuarkSource` | 采集到的**他人**分享链（`resource_link` 表） | **是**（要转存） |
| `xunlei` | `XunleiSource` | **我方**迅雷盘里已有的条目 | **否** |

⚠️ **默认是 `quark-own` 而不是 `quark`**（2026-10-13 实测）：转存要空间，而我们的
夸克盘 **86 TB 已满、只剩 29 MB** —— 42 次转存里 30 次报 `32003 capacity limit`，
"转存→换链"整条路断掉。而**建分享链不占空间**：盘里已经躺着的东西，
`create_share()` 一下就有链了。盘里的历史内容我们只占 ~1%（`qqdrive` 755 GB +
`redian监听_*` ~150 GB），清理自己的东西**对 86 TB 没有意义**。

**取材范围**（`DAILY_OWN_DIR`）：**留空 = 整个盘** —— 根目录的非容器项 +
各容器下的一层子项。容器 = `qqdrive` / `redian监听_*` / `来自：*` /
`夸克上传文件` / `夸克云解压` / `监听宣传`（见 `DEFAULT_OWN_CONTAINERS`）——
把它们**整个**当资源发出去毫无意义（分享一个叫「qqdrive」的目录给读者？）。

**排除名单**（`DEFAULT_OWN_EXCLUDE`，可用 `DAILY_OWN_EXCLUDE` **追加**）：
`E2E验证` / `新建文件夹` / `泰罗六期班录像` / `卫星号` / `地球号` /
`平台有限制` / `若和谐` / `网盘拉新` / `hey_kiddo` ——
后几个是"**名字里带微信号**"的广告目录（实测 `平台有限制 …地球号 hey_kiddo25…`），
发出去就是散播别人的联系方式，而且收不回来。

⚠️ **选材会跳过"这些目标已经发过的"**（`Source.pool(skip_keys=...)`）。
不跳的后果很实在：`pool()` 每轮从头顺序取，而发布去重是**按目标**的 ——
第一轮把前 N 条用掉后，第二轮取到的还是同样那几条、全被判重复，
走到池子尽头就没了。**于是"扩大取材范围"根本不产生新材料。**

统一出参：

```json
{"name": "青蛇传", "share_url": "https://pan.xunlei.com/s/xxx?pwd=abcd",
 "passcode": "abcd", "specs": [], "status": "", "category": "", "origin": "青蛇传"}
```

`origin` = 盘里的**原始**目录名，供排查"发出去的和列出来的不是同一个"这类问题。

**`XunleiSource` 的过滤**：迅雷盘的目录名 ≠ 资源名。实测 97 个顶层目录中约一半是
维护盘的脚手架（`A开头游戏`×26、`压缩包使用教程`、`dy代发轻松奶茶💰`…），
`looks_like_resource()` 挡掉后 **97 → 52 条可用**。判据是**标记词 + 泛化词**，
不做"看起来不像资源"的猜测 —— 误挡会让真资源永远发不出去。

| 函数 | 说明 |
| --- | --- |
| `looks_like_resource(raw_name)` | 该盘内目录名是否像可发布资源 |
| `Resource` | 一条素材（name / share_url / passcode / specs / status / category / origin） |
| `Source.pool(need, log=)` | 准备至少 `need` 条素材 |
| `make_source(pan, cfg, store_path, exclude_guild=)` | 按 `--pan` 建源；未知取值抛 `SourceError` |

⚠️ `SourceError` 表示**源不可用**（凭据缺失等），与"池子是空的"是两回事 ——
前者必须报错退出，不能当作"没有素材"静默跳过。

**`--dry-run` 的边界**：只跳过**发布**那一步，选材阶段的转存/建链是**真做**的
（素材得先真的准备好才能演练）。`--pan quark` 演练也会真的转存。

### 4.5 成人内容过滤（默认开启，**只挡硬性标记**）

需求方口径（2026-10-12）：**默认跳过成人素材**，要发得显式加 `--allow-adult`。

> ⚠️ **只挡"硬"的，不挡"软"的**。需求方原话：「擦边的没事可以留着这些漫剧」。
> 所以 `BL` / `双男主` / `腐剧` / `耽美` **不在**过滤表里 ——
> 那是**题材取向**不是成人内容。实测「旭旭男频最🔥」64 个子项里 17 个是 BL 分集，
> 一并挡掉会把这种**正经漫剧合集整包砍掉**。别把它们加回来。

`is_adult()` 覆盖的硬性标记：

| 标记 | 含义 | 例子 |
| --- | --- | --- |
| `🥩` `🚗` `🔞` | 肉 / 车 / 18+ | `F-浮力汇总（🥩🚗）` |
| `浮力` `福利` | 福利 | `朝朝入梦海wai浮.力.合.集🔥` |
| `无雾` `无遮` `🈚` | 未删减 | `W-伪装z男（更至24无雾版…）` |
| `大c度` `大尺度` | 大尺度 | `gl🥩🥩🥩🥩超稀有！（大c度）` |
| `成人` `色情` `涩` | | |

**两个实现要点**（都踩过）：

1. **比之前先去标点** —— 盘里有人把词拆开规避，实测 `朝朝入梦海wai浮.力.合.集🔥`
   把 `浮力` 拆成 `浮.力`，只按原串匹配会漏。
2. **过滤必须下探一层看目录内容，不能只看目录名** ——
   实测 `最新漫剧分享（ai漫剧）` 这名字人畜无害，里面 8 个分集里有一个叫
   `4.浮力汇总（🥩🚗）`。只按目录名挡等于把成人内容**原样发给读者**。

   判据取"**任一**子项命中就跳过"，不是比例阈值 —— 分享是**整包**给出去的，
   一个擦边文件躺在里面读者就会拿到它，"大部分是干净的"没有意义。

   列目录**硬失败**时按"不干净"处理：读不到内容就别发。

### 4.6 简介是**硬要求**

`share_existing` 取不到简介时**不建链、直接失败**（`status: "failed"`）。

> 需求方口径：「发出去的资源也都需要带着简介」。
> 取不到简介还把帖子发出去 = **静默地发了一条不合规的帖子**，发出去就收不回来。
> 宁可少发一条。

⚠️ 配套修掉一个**静默降级**：`_intro_ids()` 原先裸调 `_drive_headers()`，
captcha 过期后 `_intro_file_ids` 会**吞掉异常返回空表**，上层看到的是
"简介目录没找到，本次不带简介" —— 于是每一条帖子都悄悄丢了简介。
现在整段包在 `_with_captcha_retry` 里（redian 自己的 `share_files`/`list_all_files`
都包了，我们这几个补充接口原先漏了；表现是"用了几个小时后建链突然全失败"）。

---

## 五、每日运营编排（CLI）

> 变更点 v0.4（2026-10-12）：新增 `daily` 命令与 `publish_target` 台账。
> 需求方口径：「每天发新的频道，每天需要获取新鲜的血液来维持运转」。
> **本仓没有 REST 服务，编排的唯一对外接口就是这条 CLI 命令。**

### 5.1 命令

```
python -m qqdrive daily [--stages retire,sync,discover,join,boards,collect,resolve,rollout,alive]
                        [--pan quark|xunlei] [--style ...]
                        [--targets N] [--per N] [--dry-run]
```

| 阶段 | 做什么 | 性质 | 上限（`DailyConfig`） |
| --- | --- | --- | --- |
| `retire` | 存活率归零的目标摘掉 | 写（本地） | `DAILY_RETIRE_MIN_POSTS=3` |
| `sync` | 拉「我加入的频道」，**双向**校正 | 读 | — |
| `discover` | 按关键词搜频道并登记 | 读 | `DAILY_KEYWORDS` |
| `join` | 对未加入的频道 `join-guild` | **写·外部可见** | `DAILY_JOIN_LIMIT=10` |
| `boards` | 拉版块列表落库 | 读 | — |
| `collect` | 采新频道帖子（含评论口令） | 读 | `DAILY_COLLECT_LIMIT=8` |
| `resolve` | 直链分类（本地）/ 口令 → 分享链 | 读（口令需签名服务） | `DAILY_RESOLVE_LIMIT=300`**（只对走网络的口令生效）** |
| `rollout` | 按台账排序投放 | **写·外部可见** | `DAILY_ROLLOUT_TARGETS=15` |
| `alive` | 存活率回收 | 读 | `DAILY_ALIVE_LIMIT=200` |

**响应示例**（stdout 是 JSON，stderr 是过程日志）：

```json
{
  "started_at": 1791782640, "finished_at": 1791782977,
  "retired": 1, "joined_known": 29, "discovered": 9, "joined": 0,
  "join_failed": 0, "boards": 176, "collected": 1, "feeds_new": 34,
  "resolved": {"processed": 300, "ok": 285, "env_error": 15, "...": "..."},
  "rollout":  {"ok": 3, "dup": 0, "blocked": 0, "fail": 0, "pool": 8, "targets": 3},
  "alive":    {"存活": 51, "已删": 6},
  "errors": []
}
```

退出码：`0` 无阶段出错，`1` 有阶段出错（`errors` 非空）。

⚠️ **阶段之间互不阻塞** —— 任何一个阶段抛异常都只记进 `errors`，后面的照跑。
一次搜索失败不该让今天一条都不发；但失败**必须出现在 `errors` 和日报里**。

⚠️ **`--dry-run` 只跳过 `join` 与 `rollout`**（两个外部可见的写操作），
`collect` / `resolve` 照跑 —— 它们才有血液产出。

### 5.1.1 直链解析（不走签名服务的主路径）

`resolve` 阶段有两条路，**明文直链是主路**：

| 线索 kind | 走哪 | 需要签名服务 | 耗时 |
| --- | --- | --- | --- |
| `hyperlink` / `plain_url` | `PAN_URL_PATTERNS` 分类 | **否**（纯本地） | 3106 条 5 秒 |
| `kouling` / `comment_kouling` | 本机签名服务 → utoken/v2/parse | 是 | 受限 `limit` |

两条纪律：

1. **直链必须先分类**。实测首轮把直链一律标 `ok`，422 条"成功"里只有 **161 条**
   真是夸克分享链，其余是 `m.q.qq.com`、`pd.qq.com`、`y.music.163.com`、
   `image.guangzi.qq.com`，还有 120 条**不是 URL** —— 台账虚高 **2.6 倍**。
   现在不是网盘链的标 `not_pan`（终态，不计入成功）。
2. **没有签名服务时不碰口令**，且直链**不受 `limit` 约束**（花 CPU 不花配额）。
   口令**留在 pending** 而不是判死 —— 服务起来后要能被再捡走。
   `skipped_kouling` 会报出被跳过的条数。

实测效果：`pending` 3590 → **218**，夸克可用池 143 → **1396 条 / 69 个频道**。

### 5.2 `publish_target` 台账（"每天发新的频道"的机制）

```sql
publish_target(guild_id, channel_id, name, state, ok_count,
               fail_count, note, first_ok_at, last_ok_at)
```

| 动作 | 方法 | 效果 |
| --- | --- | --- |
| 发成功一次 | `Store.mark_target_ok()` | `state='ok'`，进入下一步的白名单 |
| 存活率过低 | `Store.retire_target()` | `state='retired'`，**退出**白名单（不删行） |

⚠️ 退役判据是**存活率**（`DAILY_RETIRE_MAX_RATE=0.3` 且样本 ≥ `DAILY_RETIRE_MIN_POSTS`），
**不是「存活数 = 0」**。实测有目标从 2/2 掉到 **1/6（17%）** ——
「存活数 = 0」抓不到它，它会一直被投下去。

⚠️ `join` 阶段只加**本轮搜索发现**的频道。原先按人数从全库排，
实测加进来 9 个小说群 —— 采了 212 条新帖却只解析出 9 条链接（全是非网盘链），
白占额度。搜索命中说明名字/简介贴着「网盘资源」，比「人多」靠谱。

发布白名单 = `PUBLISH_ALLOWED_GUILDS` **∪** `publish_target.state='ok'` **∪**
**当前已加入的频道**（`PUBLISH_TRUST_JOINED=true` 时，默认开）（见 `app.build_app`）。

| 来源 | 含义 | 谁在维护 |
| --- | --- | --- |
| `.env` 白名单 | 手工钉死的底（防手滑发错地方） | 人 |
| 台账 `state='ok'` | 发成功过、且没被存活率判死的版块 | `Publisher` 自动 |
| **已加入的频道** | **加入即授权** | `sync_joined` 与云端对账 |

⚠️ 第三条是**必须**的（2026-10-12 实测）：没有它，`pick_targets` 从"已加入"里挑目标，
而护栏只认前两条 —— **新加入的频道第一帖必被自家护栏挡回**，
"每天发新的频道"对真正的新频道从未生效（实测 **18 个频道 / 130 个版块**卡住）。
语义上说得通：我们**主动加入过**（每天限 `DAILY_JOIN_LIMIT` 个）的频道，
就是打算投放的频道。

⚠️ 但护栏本身**仍然 fail-closed**：三个来源都空时拒绝一切。
`PUBLISH_TRUST_JOINED=false` 可关掉第三条（代价就是上面那个卡死状态）。

⚠️ 护栏拒绝必须**中断该目标**，不能"换个资源再试"。
实测踩过：21:00 那轮「115网盘影视交流」被拒 14 次，每次都 `pi += 1`，
**把整个素材池吃干净**，后面所有目标一条都发不出去。
现在 `PublishResult.rejected` 会 `break`，统计里单列 `rejected`。

⚠️ **`Store.upsert_channel` 的 `joined` 只升不降**。实测踩过：
`discover()` 把搜索结果逐个 upsert，而搜索返回的 `Channel` 默认 `joined=False`，
于是**把我们已加入的频道改回了"没加入"**（29 → 23），
后面"采集新频道 / 挑投放目标"全都看不见它们。
要真正降回 0 只有一条路：`Store.reconcile_joined()`，以云端列表为准双向校正。

### 5.3 计划任务

```
tools/install-daily-task.ps1                     注册（默认每天 09:00 / 21:00）
tools/install-daily-task.ps1 -Rounds 4           每天 4 轮，在 09:00-23:00 里均匀铺开
tools/install-daily-task.ps1 -Time 09:00,21:00   显式指定
tools/install-daily-task.ps1 -Uninstall          注销
tools/daily.bat                                  执行入口（参数原样透传，可手工调试）
```

⚠️ `daily.bat` 必须 **纯 ASCII + CRLF + 注释里无落单 `)`**；
`install-daily-task.ps1` 必须 **UTF-8 with BOM**。
两条都是实测踩出来的（cmd 按 OEM 代码页解析 `.bat`，PS 5.1 按 ANSI 读无 BOM 的 `.ps1`）。

⚠️ 任务设置里的 **`-DontStopOnIdleEnd` 是必须的**。`New-ScheduledTaskSettingsSet`
的默认值是 `StopOnIdleEnd=$true` + `IdleDuration=PT10M` —— 语义是
"**电脑恢复非空闲时停止任务**"。实测（2026-10-12）：21:00 起跑，21:26 用户回来
动了一下电脑，Windows 就把任务杀了（`LastTaskResult=3221225786=0xC000013A`），
而且死在投放阶段中间，日报都没写出来。

#### 每日上限必须跨进程（"一天几轮"的前提）

| 配置 | 含义 | 只按每轮算的后果 |
| --- | --- | --- |
| `PUBLISH_DAILY_LIMIT` | 每个版块**每天**最多几条 | 2 轮 = 6 条，4 轮 = 12 条 |
| `DAILY_JOIN_LIMIT` | **每天**最多加入几个频道 | 2 轮 = 20 个，4 轮 = 40 个 |

两者现在都以**本地日界**为准，跨进程有效：
`Store.published_today()`（查 `publish_record`）与
`Store.joined_today()`（查 `channel.joined_at`）。
`PublishGuard(count_used=...)` 接受一个回调，`build_app` 传的是
`store.published_today` —— 内存计数一退就清零，那只是"每轮上限"。

⚠️ `pick_targets` 还会**跳过当天已发满的目标**（`published_today >= daily_limit`）。
轮次一多，同几个到顶的目标会反复占掉每轮的名额，真正没发过的反而排不上。

详见 `doc/每日运营.md`。

---

## 六、（Phase 2）PanSou 对接

用于扩充资源来源。接口同 v0.1：

| 接口名称 | 方式 | 路径 |
| --- | --- | --- |
| 网盘资源聚合搜索 | `POST`/`GET` | `/api/search` |
| 批量链接有效性检测 | `POST` | `/api/check/links` |

参数与示例见 v0.1 版本记录；`cloud_types` 取值：
`baidu` `aliyun` `quark` `guangya` `tianyi` `uc` `mobile` `115` `pikpak` `xunlei` `123` `magnet` `ed2k`。

---

## 七、错误码

### 5.1 本系统错误码

| code | 说明 |
| --- | --- |
| `0` | 成功 |
| `40001` | 参数校验失败 |
| `40100` | 未认证 |
| `40300` | 无权限（如 Phase 1 调用写工具） |
| `40400` | 资源不存在 |
| `40900` | 资源冲突 |
| `42200` | 业务规则拒绝（如未加入频道） |
| `42900` | **触发平台频率限制（retCode 153）** |
| `50000` | 服务内部错误 |
| `50200` | 外部依赖异常（MCP 网关 / CLI） |
| `50201` | **频道授权失效（retCode 8011），需重新登录** |

### 5.2 腾讯频道 retCode

| retCode | 含义 | 处置 |
| --- | --- | --- |
| `8011` | 鉴权失败 / 未登录 | 重新 `login` |
| `153` | 接口调用超过频率上限 | **sleep 70s 后重试一次**；仍失败则退避 |
| `20047` | 频道需先加入才能浏览 | 引导 `search-and-join` |
| `20006` | 加入频道后才可互动 | 先加入再评论/回复 |
| `130000` | 搜索失败（未加入该频道） | 先加入再搜索 |
| `10000` / `10001` | 通用错误 | 按 message 处理 |

---

## 八、变更记录

| 版本 | 日期 | 变更点 |
| --- | --- | --- |
| v0.6.0 | 2026-11-20 | **新增 2.0 本机运营台接口**（现行实现）：15 个 GET + 13 个写接口的真实路径/参数/鉴权口径，含卡密三接口（`/api/license`、`/activate`、`/heartbeat`）；<br>**标注 2.1–2.8 为未实现的设计稿**（代码中无 `/api/v1` 路由），保留作未来开放 REST 层规格；<br>补 `X-QQ-Token` + Origin 双重 CSRF 校验说明与 400/403/409/413 状态码 |
| v0.5.0 | 2026-11-04 | 补充卡密授权链路（`/activate`、`/heartbeat`、`/action_token`、`/publish/report` 的云端判定口径） |
| v0.4.0 | 2026-10-12 | **新增每日运营编排**（第五节）：`daily` 命令九个阶段；<br>新增 `publish_target` 台账 —— 发成功一次即进入下一轮白名单，**新频道自动纳入投放**；<br>存活率归零自动退役（样本 <3 条不动手，防过拟合）；<br>新增 Windows 计划任务（`tools/daily.bat` + `install-daily-task.ps1`）；<br>新增 `services/{daily,prospector,rollout}.py`；修 `upsert_channel` 的 `joined` 被搜索结果降级 |
| v0.3.0 | 2026-10-12 | **新增迅雷网盘通道**（第四节）：`xunlei verify/list/share` 三条命令；<br>复用 `D:\code\redian` 的 `xunlei_transfer`（`refresh_token` 兑一次就轮换，不能自己存一份）；<br>**简介口径**：复制进素材目录再分享目录，失败回退为并进清单，已存在则跳过（幂等） |
| v0.2.0 | 2026-10-11 | **通道切换**：废弃 QQ 开放平台机器人接口，改为腾讯频道 CLI / MCP 网关；<br>新增「读接口清单 / 写接口清单 / MCP 协议 / CLI 降级通道」；<br>新增采集、分析、Agent、资源链接等本系统接口；<br>新增 `42900`、`50201` 错误码与频道 retCode 表 |
| v0.1.0 | 2026-10-10 | 初稿：本系统 REST 接口、QQ 开放平台发帖/发消息对接、PanSou 对接 |
