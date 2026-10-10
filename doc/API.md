# API 文档

| 项 | 内容 |
| --- | --- |
| 文档版本 | v0.1.0 |
| 更新日期 | 2026-10-10 |
| 适用范围 | ① 本系统对外 REST 接口 ② 对接的第三方/官方接口清单 |

---

## 目录

- [一、约定](#一约定)
- [二、本系统 REST 接口](#二本系统-rest-接口)
  - [2.1 采集源 Source](#21-采集源-source)
  - [2.2 采集任务与日志](#22-采集任务与日志)
  - [2.3 资源库 Resource](#23-资源库-resource)
  - [2.4 发布目标 PublishTarget](#24-发布目标-publishtarget)
  - [2.5 发布任务 PublishTask](#25-发布任务-publishtask)
  - [2.6 系统配置与统计](#26-系统配置与统计)
  - [2.7 鉴权](#27-鉴权)
- [三、对接 QQ 开放平台接口](#三对接-qq-开放平台接口)
- [四、对接 PanSou 接口](#四对接-pansou-接口)
- [五、错误码](#五错误码)
- [六、变更记录](#六变更记录)

---

## 一、约定

| 项 | 约定 |
| --- | --- |
| 基础路径 | `/api/v1` |
| 请求格式 | `Content-Type: application/json` |
| 鉴权 | `Authorization: Bearer <JWT>` |
| 时间格式 | ISO 8601（`2026-10-10T23:55:00+08:00`） |
| 统一响应包装 | `{ "code": 0, "msg": "ok", "data": <T> }` |
| 分页参数 | `page`（从 1 开始）、`page_size`（默认 20，最大 100） |
| 分页响应 | `{ "items": [...], "total": 100, "page": 1, "page_size": 20 }` |

**标准成功响应**

```json
{ "code": 0, "msg": "ok", "data": { } }
```

**标准失败响应**

```json
{ "code": 40001, "msg": "参数校验失败: page_size 超出范围", "data": null }
```

---

## 二、本系统 REST 接口

### 2.1 采集源 Source

#### 2.1.1 获取采集源列表

| 项 | 值 |
| --- | --- |
| 接口名称 | 获取采集源列表 |
| 请求方式 | `GET` |
| URL 路径 | `/api/v1/sources` |
| 请求参数 (Query) | `enabled` (bool, 可选) 过滤启停状态 |

**响应示例**

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "items": [
      {
        "id": 1,
        "name": "pansou_api",
        "type": "pansou_api",
        "enabled": true,
        "config": { "base_url": "http://pansou:8888", "keywords": ["4K", "合集"] },
        "last_run_at": "2026-10-10T23:00:00+08:00",
        "last_status": "success",
        "created_at": "2026-10-10T20:00:00+08:00"
      }
    ],
    "total": 1, "page": 1, "page_size": 20
  }
}
```

#### 2.1.2 新建采集源

| 项 | 值 |
| --- | --- |
| 接口名称 | 新建采集源 |
| 请求方式 | `POST` |
| URL 路径 | `/api/v1/sources` |

**请求参数 (Body)**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | string | 是 | 采集源名称，唯一 |
| `type` | string | 是 | 采集器标识：`pansou_api` / `telegram` / `qqguild_scan` / `rss` / `manual` |
| `enabled` | bool | 否 | 默认 `true` |
| `config` | object | 是 | 采集器专属配置（凭证、关键词、频道等） |
| `cron` | string | 否 | 调度表达式，默认 `0 */2 * * *` |

**响应示例**

```json
{ "code": 0, "msg": "ok", "data": { "id": 2 } }
```

#### 2.1.3 更新 / 删除采集源

| 接口名称 | 方式 | 路径 |
| --- | --- | --- |
| 更新采集源 | `PATCH` | `/api/v1/sources/{source_id}` |
| 删除采集源 | `DELETE` | `/api/v1/sources/{source_id}` |

---

### 2.2 采集任务与日志

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 手动触发采集 | `POST` | `/api/v1/sources/{source_id}/run` | 立即执行一次，返回 `log_id` |
| 获取采集日志 | `GET` | `/api/v1/collect-logs` | Query: `source_id`, `status`, `page`, `page_size` |
| 获取原始条目 | `GET` | `/api/v1/raw-items` | 查看采集层产出，用于排查 |

**手动触发采集 - 响应示例**

```json
{ "code": 0, "msg": "ok", "data": { "log_id": 1024, "status": "running" } }
```

---

### 2.3 资源库 Resource

#### 2.3.1 查询资源列表

| 项 | 值 |
| --- | --- |
| 接口名称 | 查询资源列表 |
| 请求方式 | `GET` |
| URL 路径 | `/api/v1/resources` |

**请求参数 (Query)**

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `kw` | string | 否 | 按标题模糊搜索 |
| `category` | string | 否 | 分类过滤 |
| `pan_type` | string | 否 | 网盘类型过滤，逗号分隔 |
| `status` | string | 否 | `active` / `invalid` / `archived` |
| `min_score` | int | 否 | 最低质量评分 |
| `page` / `page_size` | int | 否 | 分页 |

**响应示例**

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "items": [
      {
        "id": 1001,
        "title": "示例资源 4K 全集",
        "title_norm": "示例资源 4k 全集",
        "category": "剧集",
        "pan_type": "quark",
        "score": 85,
        "status": "active",
        "links": [
          {
            "pan_type": "quark",
            "url": "https://pan.quark.cn/s/xxxxxxxx",
            "password": "1234",
            "alive": 1,
            "checked_at": "2026-10-10T22:00:00+08:00"
          }
        ],
        "collected_at": "2026-10-10T21:30:00+08:00",
        "source_name": "pansou_api"
      }
    ],
    "total": 1, "page": 1, "page_size": 20
  }
}
```

#### 2.3.2 其他资源操作

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 获取资源详情 | `GET` | `/api/v1/resources/{resource_id}` | |
| 手工创建资源 | `POST` | `/api/v1/resources` | Body: `title`, `links[]` |
| 更新资源 | `PATCH` | `/api/v1/resources/{resource_id}` | 可改分类/评分/状态 |
| 删除资源 | `DELETE` | `/api/v1/resources/{resource_id}` | |
| 批量检测链接 | `POST` | `/api/v1/resources/check-links` | Body: `resource_ids[]`，异步执行 |
| 单条资源发布 | `POST` | `/api/v1/resources/{resource_id}/publish` | Body: `target_ids[]`，创建发布任务 |

**单条资源发布 - 请求/响应**

```json
// 请求
{ "target_ids": [1, 2] }
// 响应
{ "code": 0, "msg": "ok", "data": { "task_ids": [5001, 5002] } }
```

---

### 2.4 发布目标 PublishTarget

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 获取发布目标列表 | `GET` | `/api/v1/publish-targets` | |
| 新建发布目标 | `POST` | `/api/v1/publish-targets` | 见下 |
| 更新发布目标 | `PATCH` | `/api/v1/publish-targets/{target_id}` | |
| 删除发布目标 | `DELETE` | `/api/v1/publish-targets/{target_id}` | |
| 获取目标当日配额使用 | `GET` | `/api/v1/publish-targets/{target_id}/quota` | 返回已用/剩余 |

**新建发布目标 - 请求参数**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `guild_id` | string | 是 | 频道 ID |
| `channel_id` | string | 是 | 子频道 ID，**必须是话题子频道** |
| `mode` | string | 是 | `thread`（发帖，主通道） / `message`（发消息，补充） |
| `template` | string | 否 | 模板名，默认 `thread_resource.md.j2` |
| `daily_limit` | int | 否 | 每日本地配额上限 |
| `enabled` | bool | 否 | 默认 `true` |

**响应示例**

```json
{ "code": 0, "msg": "ok", "data": { "id": 3 } }
```

**配额查询 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "target_id": 3,
    "date": "2026-10-10",
    "daily_limit": 5,
    "used": 2,
    "remaining": 3,
    "channel_type": "forum",
    "channel_valid": true
  }
}
```

---

### 2.5 发布任务 PublishTask

#### 2.5.1 查询发布任务

| 项 | 值 |
| --- | --- |
| 接口名称 | 查询发布任务 |
| 请求方式 | `GET` |
| URL 路径 | `/api/v1/publish-tasks` |

**请求参数 (Query)**：`status`、`target_id`、`resource_id`、`page`、`page_size`

**响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "items": [
      {
        "id": 5001,
        "resource_id": 1001,
        "target_id": 3,
        "status": "published",
        "title": "示例资源 4K 全集",
        "remote_task_id": "1645413752912602306",
        "remote_thread_id": "B_59101362700301001441152186803328090X60-1645416537",
        "retry_count": 0,
        "error_msg": null,
        "created_at": "2026-10-10T21:40:00+08:00",
        "published_at": "2026-10-10T21:41:20+08:00"
      }
    ],
    "total": 1, "page": 1, "page_size": 20
  }
}
```

**`status` 状态枚举**：`pending` / `rendering` / `publishing` / `auditing` / `published` / `rejected` / `failed`

#### 2.5.2 其他发布操作

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 重试发布任务 | `POST` | `/api/v1/publish-tasks/{task_id}/retry` | 仅 `failed` / `rejected` 可重试 |
| 撤回发布任务 | `POST` | `/api/v1/publish-tasks/{task_id}/revoke` | 调用 `DELETE /threads/{thread_id}` |
| 获取发布日志 | `GET` | `/api/v1/publish-tasks/{task_id}/logs` | |

---

### 2.6 系统配置与统计

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 获取仪表盘统计 | `GET` | `/api/v1/stats/dashboard` | 采集/入库/发布/审核通过率 |
| 获取审核失败原因聚类 | `GET` | `/api/v1/stats/audit-failures` | 按原因聚合 |
| 获取系统配置 | `GET` | `/api/v1/config` | 敏感项脱敏 |
| 更新系统配置 | `PATCH` | `/api/v1/config` | |
| 机器人健康检查 | `GET` | `/api/v1/health/qqbot` | WebSocket 在线状态、权限、私域 |

**仪表盘统计 - 响应示例**

```json
{
  "code": 0, "msg": "ok",
  "data": {
    "collected_today": 320,
    "stored_today": 128,
    "published_today": 4,
    "audit_pass_rate": 0.75,
    "pending_tasks": 12,
    "failed_tasks": 3
  }
}
```

---

### 2.7 鉴权

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 登录 | `POST` | `/api/v1/auth/login` | Body: `username`, `password` |
| 校验令牌 | `POST` | `/api/v1/auth/verify` | |
| 登出 | `POST` | `/api/v1/auth/logout` | |

**登录 - 响应示例**

```json
{ "code": 0, "msg": "ok", "data": { "token": "eyJhbGciOi...", "expires_in": 86400 } }
```

---

## 三、对接 QQ 开放平台接口

> 来源：[bot-docs](https://github.com/tencent-connect/bot-docs)（官方）。此处仅列本项目实际使用的接口。

### 3.1 鉴权

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 获取 AppAccessToken | `POST` | `/app/getAppAccessToken` | Body: `appId`, `clientSecret` |

### 3.2 发布（核心）

#### 3.2.1 发表帖子

| 项 | 值 |
| --- | --- |
| 接口名称 | 发表帖子 |
| 请求方式 | `PUT` |
| URL 路径 | `/channels/{channel_id}/threads` |
| 权限 | **`PrivateDomain`（私域机器人可用）** |
| Content-Type | `application/json` |

**请求参数 (Body)**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `title` | string | 是 | 帖子标题 |
| `content` | string | 是 | 帖子内容 |
| `format` | uint32 | 是 | `1` 文本 / `2` HTML / `3` Markdown / `4` JSON(RichText) |

**请求示例**

```json
{
  "title": "示例资源 4K 全集",
  "content": "**夸克网盘**：https://pan.quark.cn/s/xxxxxxxx （提取码：1234）",
  "format": 3
}
```

**响应示例**

```json
{ "task_id": "1645413752912602306", "create_time": "1645503180" }
```

> ⚠️ 返回 `task_id` **不等于发布成功**，需等待审核事件。

#### 3.2.2 获取帖子列表

| 项 | 值 |
| --- | --- |
| 接口名称 | 获取帖子列表 |
| 请求方式 | `GET` |
| URL 路径 | `/channels/{channel_id}/threads` |
| 用途 | 审核超时兜底核对、`qqguild_scan` 采集器 |

**响应示例**

```json
{
  "threads": [
    {
      "guild_id": "75827011639035987",
      "channel_id": "2324603",
      "author_id": "144115218680332809",
      "thread_info": {
        "thread_id": "B_59101362700301001441152186803328090X60-1645416537",
        "title": "帖子标题1",
        "content": "{...RichText JSON...}",
        "date_time": "2026-02-21T12:08:57+08:00"
      }
    }
  ],
  "is_finish": 1
}
```

#### 3.2.3 获取 / 删除帖子

| 接口名称 | 方式 | 路径 |
| --- | --- | --- |
| 获取帖子详情 | `GET` | `/channels/{channel_id}/threads/{thread_id}` |
| 删除帖子 | `DELETE` | `/channels/{channel_id}/threads/{thread_id}` |

### 3.3 发消息（补充通道，受配额限制）

| 项 | 值 |
| --- | --- |
| 接口名称 | 发送子频道消息 |
| 请求方式 | `POST` |
| URL 路径 | `/channels/{channel_id}/messages` |

**请求参数 (Body)**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `content` | string | 否 | 文本内容，支持内嵌格式 |
| `msg_id` | string | 否 | 回复的消息 ID，**填了即为被动消息** |
| `event_id` | string | 否 | 回复的事件 ID |
| `image` | string | 否 | 图片 URL |
| `markdown` | object | 否 | Markdown 消息对象 |
| `ark` / `embed` | object | 否 | 卡片消息 |

> `content`、`embed`、`ark`、`image`、`markdown` **至少填一个**。
> **配额**：主动消息 20 条/天/子频道，2 子频道/天，5 条/秒/子频道。

### 3.4 权限与信息

| 接口名称 | 方式 | 路径 | 说明 |
| --- | --- | --- | --- |
| 获取当前机器人信息 | `GET` | `/users/@me` | |
| 获取频道列表 | `GET` | `/users/@me/guilds` | |
| 获取子频道列表 | `GET` | `/guilds/{guild_id}/channels` | 用于校验目标是否为话题子频道 |
| 获取接口权限 | `GET` | `/guilds/{guild_id}/api_permission` | `auth_status=1` 表示已授权 |
| 申请接口权限 | `POST` | `/guilds/{guild_id}/api_permission/demand` | 引导频道主授权 |

### 3.5 事件（WebSocket 推送）

| 事件 | Intents | 用途 |
| --- | --- | --- |
| `FORUM_THREAD_CREATE` | `FORUM_EVENT` | 回填 `remote_thread_id` |
| `FORUM_THREAD_UPDATE` / `FORUM_THREAD_DELETE` | `FORUM_EVENT` | 状态同步 |
| `FORUM_PUBLISH_AUDIT_RESULT` | `MESSAGE_AUDIT` | **发帖审核结果，落终态** |
| `MESSAGE_AUDIT` | `MESSAGE_AUDIT` | 消息主动推送审核结果 |

**审核事件示例**

```json
{
  "guild_id": "47129941624960822",
  "channel_id": "1661124",
  "author_id": "144115218182563108",
  "type": 1,
  "result": 0,
  "err_msg": "",
  "thread_id": "B_8914b26116bb03001441152181867088220X60"
}
```

---

## 四、对接 PanSou 接口

> 来源：[fish2018/pansou](https://github.com/fish2018/pansou)。本项目**消费**其能力，不自建。

### 4.1 搜索资源

| 项 | 值 |
| --- | --- |
| 接口名称 | 网盘资源聚合搜索 |
| 请求方式 | `POST` / `GET` |
| URL 路径 | `/api/search` |
| 鉴权 | 取决于 `AUTH_ENABLED`，启用时携带 `Authorization: Bearer <token>` |

**请求参数 (Body)**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `kw` | string | 是 | 搜索关键词 |
| `channels` | string[] | 否 | 搜索的 TG 频道列表 |
| `plugins` | string[] | 否 | 指定插件 |
| `res` | string | 否 | `all` / `results` / `merge`（默认 `merge`） |
| `src` | string | 否 | `all` / `tg` / `plugin` |
| `cloud_types` | string[] | 否 | `baidu` `aliyun` `quark` `guangya` `tianyi` `uc` `mobile` `115` `pikpak` `xunlei` `123` `magnet` `ed2k` |
| `filter` | object | 否 | `{ "include": [...], "exclude": [...] }` |
| `refresh` | bool | 否 | 强制刷新，跳过缓存 |

**请求示例**

```json
{
  "kw": "示例资源",
  "src": "all",
  "res": "merge",
  "cloud_types": ["quark", "baidu"],
  "filter": { "include": ["全集", "合集"], "exclude": ["预告"] }
}
```

### 4.2 链接有效性检测

| 项 | 值 |
| --- | --- |
| 接口名称 | 批量链接有效性检测 |
| 请求方式 | `POST` |
| URL 路径 | `/api/check/links` |

**请求参数 (Body)**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `items` | object[] | 是 | 待检测链接数组 |
| `items[].disk_type` | string | 是 | `baidu` `aliyun` `quark` `tianyi` `uc` `mobile` `115` `xunlei` `123` |
| `items[].url` | string | 是 | 完整分享链接 |
| `items[].password` | string | 否 | 提取码 |
| `proxy_url` | string | 否 | 本次检测使用的代理，支持 `http(s)://`、`socks5(h)://` |
| `view_token` | string | 否 | 检测批次标识 |

**请求示例**

```json
{
  "items": [
    { "disk_type": "quark", "url": "https://pan.quark.cn/s/abcdefg", "password": "1234" }
  ],
  "proxy_url": "socks5://127.0.0.1:1080",
  "view_token": "quark-1710000000000"
}
```

> **注意**：代理仅影响当前请求；使用代理时检测缓存按代理地址隔离。

---

## 五、错误码

### 5.1 本系统错误码

| code | 说明 |
| --- | --- |
| `0` | 成功 |
| `40001` | 参数校验失败 |
| `40100` | 未认证 |
| `40300` | 无权限 |
| `40400` | 资源不存在 |
| `40900` | 资源冲突（如重复采集源名称） |
| `42200` | 业务规则拒绝（如非话题子频道、未过质量阈值） |
| `42900` | **触发配额限制**（本地护栏或平台限频） |
| `50000` | 服务内部错误 |
| `50200` | 外部依赖异常（QQ API / PanSou / 检测服务） |

### 5.2 QQ 开放平台错误

详见官方错误码文档：[openapi/error/error.md](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/openapi/error/error.md)

**本项目重点关注的错误**

| 场景 | 处理 |
| --- | --- |
| 主动消息失败 / 无权限 | 该通道不可用，改走发帖通道 |
| 接口未授权（`auth_status != 1`） | 触发权限申请引导并告警 |
| 频率限制 | 任务回退 `pending`，按退避策略延后 |
| URL 未在白名单 | 发布前拦截，标记不可发布 |

---

## 六、变更记录

| 版本 | 日期 | 变更点 |
| --- | --- | --- |
| v0.1.0 | 2026-10-10 | 初稿：定义本系统 REST 接口、QQ 开放平台发帖/发消息接口对接清单、PanSou 搜索与检测接口对接清单 |
