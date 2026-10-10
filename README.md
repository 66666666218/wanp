# qqguild-drive · QQ频道网盘资源采集与自动发帖系统

从多个来源**自动采集网盘资源**，经过去重、有效性校验与质量评分后，**自动发布为 QQ 频道的帖子**。

> 当前状态：**立项阶段**，仅有设计与调研文档，尚无代码实现。

---

## 文档

| 文档 | 内容 |
| --- | --- |
| [doc/开发文档.md](./doc/开发文档.md) | 需求、平台约束、架构设计、模块设计、数据库设计、开发计划 |
| [doc/参考项目调研.md](./doc/参考项目调研.md) | GitHub 开源项目调研总结与选型建议 |
| [doc/API.md](./doc/API.md) | 本系统 REST 接口 + 对接 QQ 开放平台 / PanSou 接口清单 |
| [CHANGELOG](./CHANGELOG) | 变更记录 |

---

## 核心链路

```
采集 Collect → 解析 Parse → 治理 Curate → 入库 Store → 发布 Publish → QQ 频道帖子
```

---

## ⚠️ 先读这一条

**QQ 机器人的「主动消息推送」能力已于 2025-04-21 起下线。**

因此本项目**不能**设计成"机器人定时主动往子频道推消息"。发布走的是官方**发帖（forum/thread）**通道：

```http
PUT /channels/{channel_id}/threads
{ "title": "...", "content": "...", "format": 3 }
```

该接口要求机器人类型为**私域（PrivateDomain）**，且发布后需等待**审核**结果异步返回。

其余硬性约束（消息配额、URL 白名单、话题子频道、权限申请等）详见 [doc/开发文档.md 第 2 章](./doc/开发文档.md#2-平台硬性约束先读这章)。

---

## 技术栈（规划）

| 层 | 选型 |
| --- | --- |
| 后端 | Python 3.11 · FastAPI · SQLAlchemy 2.x（async） |
| 存储 | PostgreSQL 15 · Redis 7 |
| 调度 | APScheduler |
| QQ 频道 | qq-botpy + 官方 OpenAPI |
| 采集 | 插件化 Collector（PanSou API / Telethon / 官方频道帖子 / RSS / 手工） |
| 前端 | Vue 3 · TypeScript · Vite · Pinia |
| 部署 | Docker Compose |

---

## 合规声明

- 一期**仅使用** QQ 开放平台官方接口作为发布通道。
- 不推荐、不默认启用任何第三方协议（NapCat / Lagrange）或 Cookie 方式；如部署方自行启用，风险自负。
- 本项目为技术方案文档，不鼓励任何侵犯版权的内容分发行为。

---

## 许可

待定。
