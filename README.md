# qqguild-drive · 腾讯频道网盘资源 Agent

一个**智能体（Agent）**，采集腾讯频道里的网盘资源帖子，并**分析别人是怎么发帖的**，为后续自动生成与发布打基础。

> 当前状态：**M1 通道层已落地** —— 已能用自己写的客户端真实采集腾讯频道帖子；
> 分析与 Agent 编排尚在设计中。

---

## 快速开始

```bash
# 1. 安装官方 CLI（提供通道能力）
npm install -g tencent-channel-cli

# 2. 扫码登录（一次性）
tencent-channel-cli login --json
tencent-channel-cli login poll-token --json

# 3. 安装本项目
pip install -e .

# 4. 连通性自检
CHANNEL_TRANSPORT=cli python -m qqdrive probe

# 5. 真实采集一个公开频道
CHANNEL_TRANSPORT=cli python -m qqdrive feeds --guild-id 627586724049914461 --count 20
```

配置项见 [.env.example](./.env.example)。两种通道：

| 通道 | 说明 | 是否需要 Token |
| --- | --- | --- |
| `mcp` | **纯协议**直连 MCP 网关（主） | 需要 |
| `cli` | 调 `tencent-channel-cli` 子进程（降级） | 不需要（CLI 自管鉴权） |

```bash
python -m pytest tests/ -q     # 19 项单测
```

---

## ⚠️ 四个关键约束

1. **不需要机器人**：官方 CLI 用的是**当前账号自身的权限**。但需求方目前是**普通成员**，因此
   ❌ 不能用「作者身份」全局发帖，❌ 不能加精/置顶/移帖，❌ 不能删别人的帖。
2. **未加入也能采集公开频道**（已实测）——Phase 1 无需加入任何频道。
3. **网盘链接几乎不以明文 URL 出现**（实测仅 9%，且全是频道自有短链）。
   真实承载方式是**网盘口令 `/~xxx~/`**、**内联超链接**、**汉字替换混淆**。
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
3. **网盘链接几乎不以明文 URL 出现**（实测仅 9%，且全是频道自有短链）。
   真实承载方式是**网盘口令 `/~xxx~/`**、**内联超链接**、**汉字替换混淆**。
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
