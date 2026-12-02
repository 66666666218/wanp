# gzhzdfw API 文档

> 基址：`http://<API_HOST>:<API_PORT>/api`（默认 `127.0.0.1:8787`）
> 交互式文档（自动生成，字段最全）：`/api/docs`
>
> **鉴权**：按以下顺序判定
> 1. 没有设置 `API_TOKEN` 且数据库里还没有团队账号 = 本机自用，全部放行；
> 2. 请求头带 `Authorization: Bearer <API_TOKEN>` 且与 `.env` 一致 = 放行；
> 3. 团队账号的会话令牌有效 = 放行（`viewer` 只读，非 GET 返回 403）；
> 4. 否则当 `API_TOKEN` 已设置或已有团队账号时，返回 401。
>
> **角色边界**：`operator` 可做日常业务写（登录/续期/导入/投草稿/建备份/处理告警）；
> **恢复/删除备份、激活/注销授权、删除 mp 账号/代理、团队成员管理**仅 `admin`。
> 本机自用（无团队账号）或使用 `API_TOKEN` 时视为管理员。
>
> `/health`、`/docs`、`/auth/status`、`/auth/login`、`/team/bootstrap` 永远放行。
>
> **安全响应头（2026-11-01 起）**：所有 HTML 响应带 CSP（`script-src 'self'`，
> 禁内联脚本）、`X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`、
> `Referrer-Policy`、`Permissions-Policy`；HTTPS 下加 HSTS。
> `GET /api/preview/...` 额外带 `Content-Security-Policy: sandbox; ...`，文章 HTML
> 里的 `<script>` 不会执行（防存储型 XSS 偷登录令牌）。
>
> **公网部署**：`API_HOST` 非回环且没有 `API_TOKEN`/团队账号时后端拒绝启动；
> 接口文档默认关闭（`API_DOCS_ENABLED=1` 才开）；首个管理员需 `BOOTSTRAP_TOKEN`。
>
> **错误格式**：业务错误统一返回 `{"detail": "人话错误原因"}`，HTTP 状态码 4xx/5xx。

## 端点总览

| 接口名称 | 方法 | 路径 | 说明 |
|---|---|---|---|
| 概览 | GET | `/stats` | 候选/成稿/草稿/配额/成本聚合 |
| 健康 | GET | `/health` | 版本、前端产物、鉴权状态 |
| 额度 | GET | `/quota` | 外部请求计量（不联网） |
| 配置 | GET | `/config` | 非敏感运行配置 |
| 自检 | POST | `/check` | 数据源/投放能力/内容红线/链接/出口 IP |
| 数据源体检 | GET | `/source/health` | redian 与外部源新鲜度 |
| 出口 IP | GET | `/wx/outbound-ip` | 配公众号 IP 白名单用 |
| 候选列表 | GET | `/candidates` | 已换链、未处理的候选 |
| 决策评估 | GET | `/decisions` | 八因子打分 + 结论 + 配额 |
| 按决策出稿 | POST | `/decisions/apply` | 后台任务；可选出稿后投草稿 |
| 决策流水 | GET | `/decisions/history` | 复盘"当时为什么发/没发" |
| 成稿列表 | GET | `/tasks` | 按文章分组，含多版与质量字段 |
| 成稿详情 | GET | `/tasks/{aid}` | 单篇全部版本 |
| 选定版本 | POST | `/tasks/{aid}/pick` | body: `{"variant": 1}` |
| 投草稿 | POST | `/tasks/{aid}/push` | body: `{"variant": 1, "account_id": null}` |
| 批量投草稿 | POST | `/tasks/push-all` | body: `{"only_safe": true, "account_id": null}` |
| 删除成稿记录 | DELETE | `/tasks/{aid}` | 不删 outputs 文件 |
| 重扫质量 | POST | `/tasks/rescan` | 用当前规则重算合规/文风/原创度 |
| 手机预览 | GET | `/preview/{aid}/{variant}` | 返回 HTML 预览页 |
| 取成稿文件 | GET | `/files/{aid}/{variant}/{kind}` | `kind=html|md` |
| 洗稿 | POST | `/rewrite` | 后台任务；指定 ids 或按候选顺序 |
| 养号状态 | GET | `/nurture` | 到期判断 + 历史 + `push_quota` |
| 生成养号稿 | POST | `/nurture` | 后台任务 |
| 慢投积压养号稿 | POST | `/nurture/push-backlog` | 按每日额度推进草稿箱（同步） |
| 养号稿单发状态 | GET | `/nurture/publish-status` | 开关 / 时间点 / 上次结果 |
| 立即跑养号稿单发 | POST | `/nurture/publish-run?force=false` | 异步 job；`force=true` 忽略时间点 |
| 账号列表 | GET | `/accounts` | 官方 API 账号 |
| 新增账号 | POST | `/accounts` | AppID/AppSecret |
| 修改账号 | POST | `/accounts/{aid}` | 留空的 secret 不改 |
| 删除账号 | DELETE | `/accounts/{aid}` | |
| 设默认账号 | POST | `/accounts/{aid}/default` | |
| 探测账号 | GET | `/accounts/probe` | 只读验证凭证 |
| 任务列表 | GET | `/jobs` | 后台任务状态 |
| 任务详情 | GET | `/jobs/{job_id}` | 进度与结果 |
| mp 账号列表 | GET | `/mp/accounts` | 登录态、身份、最近续期 |
| 进后台发帖登录态 | GET | `/mp/accounts/{aid}/web-session` | 仅本机；返回 cookie/token 给 Electron 主进程 |
| 启用/停用 mp 账号 | POST | `/mp/accounts/{aid}/enable` | body: `{"enabled": true, "note": ""}` |
| 账号标签 | POST | `/mp/accounts/{aid}/tags` | body: `{"tags": "项目A,重点"}` |
| 批量账号操作 | POST | `/mp/accounts/bulk` | 启停 / 加标签 / 去标签 |
| 标签列表 | GET | `/mp/tags` | 标签及账号数 |
| 多号防关联 | GET | `/mp/isolation` | 两两重合评分与处理建议 |
| 删除 mp 账号 | DELETE | `/mp/accounts/{aid}` | 只删登录态 |
| 导入 Cookie | POST | `/mp/import` | 同步验证并续期 |
| 扫码登录 | POST | `/mp/login` | 长任务，返回 `job_id` |
| 扫码任务状态 | GET | `/mp/jobs/{job_id}` | 状态/日志/结果 |
| 扫码二维码 | GET | `/mp/jobs/{job_id}/qr` | PNG |
| 身份体检 | GET | `/mp/identity` | UA/指纹/代理/屏幕 |
| 刷新指纹 | POST | `/mp/refresh-profile` | 需重新登录 |
| 手动续期 switch | POST | `/mp/renew/switch` | 默认不 switch，手动触发 |
| 续期报告 | GET | `/mp/renew/report` | 成功率/寿命/原因 |
| 自动续期状态 | GET | `/mp/scheduler` | 开关/间隔/上次/下次/结果 |
| 立即续期检查 | POST | `/mp/scheduler/run` | 后台线程跑一轮 |
| 代理列表 | GET | `/mp/proxies` | 掩码显示 |
| 新增代理 | POST | `/mp/proxies` | 手动填写 |
| 批量导入代理 | POST | `/mp/proxies/import` | 文本/CSV/JSON，逐行校验 |
| 更新代理信息 | PATCH | `/mp/proxies/{pid}` | 到期日 / 提取链接 / 备注 |
| 删除代理 | DELETE | `/mp/proxies/{pid}` | |
| 代理体检 | POST | `/mp/proxies/check` | 空 ids = 全部 |
| 绑定代理 | POST | `/mp/proxies/assign` | 号固定出口 |
| mp 健康 | GET | `/mp/health` | 账号/代理/续期 + Playwright driver/浏览器检查 |
| 授权状态 | GET | `/license` | 版本/机器码/额度 |
| 激活授权 | POST | `/license/activate` | body: `{"key": "..."}` |
| 注销授权 | DELETE | `/license` | 回到试用额度 |
| 云端卡密状态 | GET | `/cloud/license` | 卡密/机器码/到期/签名校验 |
| 激活云端卡密 | POST | `/cloud/license/activate` | body: `{"card_key": "..."}` |
| 云端卡密心跳 | POST | `/cloud/license/heartbeat` | 续签并检测禁用/过期 |
| 清除云端卡密 | DELETE | `/cloud/license` | 只清本机缓存 |
| 出稿引擎状态 | GET | `/llm/engine` | 当前引擎与 `locked`（发行版强制云端）；Key 只回掩码 |
| 切换出稿引擎 | POST | `/llm/engine` | 发行版 `mode=self` 被拒；开发模式可写 .env 热生效 |
| 出稿引擎测试 | POST | `/llm/test` | 最小补全验证连通性，Key 不落盘 |
| 购买套餐列表 | GET | `/cloud/pay/plans` | 三档价格与支付通道状态（公开） |
| 创建购买订单 | POST | `/cloud/pay/order` | body: `{"plan": "monthly", "pay_type": "alipay"}`，返回收银台 URL |
| 轮询订单状态 | GET | `/cloud/pay/order/{no}` | paid 时返回卡密并自动激活（公开，订单号含随机） |
| 登录状态 | GET | `/auth/status` | 公开；前端登录门用 |
| 团队登录 | POST | `/auth/login` | 用户名密码换会话令牌 |
| 退出登录 | POST | `/auth/logout` | 失效当前令牌 |
| 当前用户 | GET | `/auth/me` | |
| 初始化管理员 | POST | `/team/bootstrap` | 仅本机且未初始化 |
| 成员列表 | GET | `/team/users` | admin |
| 添加成员 | POST | `/team/users` | admin |
| 修改成员 | PATCH | `/team/users/{id}` | 角色/启停/改密 |
| 删除成员 | DELETE | `/team/users/{id}` | admin |
| 审计日志 | GET | `/team/audit` | admin；`?limit=&action=` |
| 备份列表 | GET | `/backups` | |
| 创建备份 | POST | `/backups` | body: `{"reason": "manual"}` |
| 恢复备份 | POST | `/backups/{name}/restore` | 必须 `confirm=true` |
| 删除备份 | DELETE | `/backups/{name}` | |
| 下载备份 | GET | `/backups/{name}/download` | zip |
| 告警列表 | GET | `/alerts` | 先同步再返回；`status/level/limit` |
| 同步告警 | POST | `/alerts/sync` | 从账号/续期/代理/授权派生 |
| 确认告警 | POST | `/alerts/{id}/ack` | 条件仍存在也不会重复打开 |
| 解决告警 | POST | `/alerts/{id}/resolve` | |
| 静默告警 | POST | `/alerts/{id}/mute` | body: `{"hours": 12}` |
| 定时发表状态 | GET | `/publish/status` | 双开关 / 调度线程 / 累计已群发 |
| 定时任务列表 | GET | `/publish/schedules` | `?status=&account_id=&limit=&offset=` |
| 建定时任务 | POST | `/publish/schedules` | 开关关闭 409；mass 需二把钥匙 + confirm |
| 取消定时任务 | POST | `/publish/schedules/{id}/cancel` | 仅 pending 可取消 |
| 立即执行 | POST | `/publish/schedules/{id}/now` | **会真的发出去**，同步返回 verdict |
| 合并状态 | GET | `/publish/merge/status` | 开关 / 07:30 / 08:00 / 今日统计 / `untagged_accounts` |
| 合并批次 | GET | `/publish/merge/batches` | `?date=&status=&limit=`，含 `titles` |
| 立即合并 | POST | `/publish/merge/run` | 异步 job；**会建草稿+删原稿+排定时** |
| 自动流水线开关 | GET | `/switches` | 五个开关 + 各调度线程真实状态 |
| 切换自动流水线 | POST | `/switches` | 写 .env + 热生效 + 起停线程；危险项需 `confirm=true` |
| 出稿调度状态 | GET | `/generation/status` | 开关 / 06:00 / 上次结果 |
| 立即出稿 | POST | `/generation/run` | 异步 job；`?force=true` 忽略到点与今日已跑 |

---

## 关键接口

### GET `/config` — 按号配额（2026-10-29 变更）

`?account_id=` 指定时，`agent.daily_quota` 返回该号的**生效值**：命中
`DAILY_QUOTA_OVERRIDES`（如 `5:3,6:3`）则用覆盖值，否则用全局 `DAILY_QUOTA`。
响应新增 `agent.daily_quota_overrides`（`{"5": 3, "6": 3}`）。`GET /stats` 的
`quota_cap`、`GET /decisions` 的配额汇总同口径。

> **2026-11-19 变更**：配额可以设成 `0` 表示该号停铺（例
> `DAILY_QUOTA_OVERRIDES=5:3,6:3,9:0,10:0,12:0,13:0`）。`agent.daily_quota`
> 会返回 `0`，`GET /stats` 的 `quota_cap=0`，`GET /decisions` 里该号名额恒为 0。

`agent.max_accounts_per_res`（2026-11-17 新增）：同一资源每天最多铺到几个号，
来自 `DECIDE_MAX_ACCOUNTS_PER_RES`（默认 8，0 = 不限）。超出的号在
`GET /decisions` 里表现为 `action=hold` 且 note 含「该资源今天已铺 N 个号」。

### GET `/tasks` — 成稿列表

**Query**

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `limit` | int | 300 | 1–2000，最多取多少条任务 |
| `kind` | str | `resource` | `resource` / `nurture` / `all` |
| `account_id` | int? | 空 | 只看某个号 |

**响应（节选）**

```json
{
  "items": [
    {
      "article_id": 3167,
      "src_title": "200+规格证件照，手机离线就能做",
      "best_variant": 1,
      "drafted": true,
      "count": 3,
      "account_id": 1,
      "account_name": "号A",
      "variants": [
        {
          "variant_no": 1,
          "new_title": "4款手机证件照工具，200+规格免费做",
          "digest": "手机离线就能做，200+规格可选。",
          "word_count": 1180,
          "image_count": 3,
          "src_chars": 1460,
          "src_kind": "mp",
          "facts": [],
          "facts_missing": ["200套"],
          "orig_score": 97,
          "orig_level": "safe",
          "flavor_score": 100,
          "compliance": "clean",
          "status": "drafted",
          "picked": true,
          "pushed_accounts": ["1:100000051"],
          "link": {"mine": 1, "foreign": 0, "ok": true, "note": "链接全部是我方"},
          "preview_url": "/api/preview/3167/1",
          "html_url": "/api/files/3167/1/html"
        }
      ]
    }
  ],
  "total_articles": 39,
  "total_versions": 100,
  "kind": "resource",
  "account_id": null
}
```

**质量字段说明（本版新增）**

| 字段 | 含义 | 用途 |
|---|---|---|
| `src_chars` | 原创度基准的原文长度（0 = 无原文/不可比） | 判断"拿全文还是拿摘要洗的" |
| `src_kind` | `mp` / `redian` / `redian缓存` / `douyin` 等 | 同上；只有 mp 全文才允许自动投放 |
| `facts` | 成稿有、原文没有的硬事实（规格/书名/提取码） | 投递前人工确认，防编造 |
| `facts_missing` | 原文有、成稿没提的硬事实 | 提示信息可能不完整 |

> `facts` / `facts_missing` 仅在原文为 mp 全文时核对；摘要/外站素材不做，避免误报。

### POST `/tasks/{aid}/push` — 投草稿

**Body**

```json
{"variant": 1, "account_id": 1}
```

- `variant` 必填；不传时 CLI 会取 `picked=1` 的版本。
- `account_id` 为空 = 该任务记录的目标号。
- 成功返回 `{"ok": true, "media_id": "...", "account_name": "...", "message": "草稿已创建"}`。
- 同一号重复投会被拒绝；确需再建一份走 CLI `--force`。
- **只建草稿**。到点自动发表/群发是另一条链路（`/publish/*`，默认关闭），不在这里做。

### POST `/tasks/push-all` — 批量投草稿

```json
{"only_safe": true, "account_id": null}
```

- 每篇自动挑最优的一版，排序与调度器 `scheduler.rank_key` **完全一致**：合规 clean → 事实干净 → **文风分(flavor_score)** → 原创度 → 图数；有 `picked` 版本时优先投选定版。
- **AI 味闸**：与调度器同一道 `AUTO_PUSH_MIN_FLAVOR`（默认 60）。某篇所有版本文风分都低于阈值 → 整篇跳过，原因写进返回的 `excluded`，不会被悄悄投出。
- **自动跳过内容红线标题**（源标题或成稿新标题命中影视/短剧/文档搬运都算）。
- 返回 `{"job_id": "...", "total": 26, "excluded": [{"article_id":…, "reason":"全部版本 AI 味偏重(文风分 < 60)"}]}`，进度查 `/api/jobs/{job_id}`。
- `only_safe=false` 时也会投 `review` 版本（不建议）。
- 全部候选都不可投时返回 400，detail 里写明门槛（含文风分阈值）。

### GET `/decisions` — 智能决策

**Query**：`days`（1–90，默认 7）、`pool`（0–300，0 = 配置值）、`account_id`（0 = 默认号）。

**响应（节选）**

```json
{
  "items": [
    {
      "article_id": 2817,
      "title": "……",
      "score": 69.8,
      "action": "publish",
      "grade": "B",
      "factors": [
        {"key": "demand", "label": "需求强度", "score": 62, "weight": 0.26, "note": "……", "conf": 1.0}
      ],
      "blocks": [],
      "notes": [],
      "variants": 3,
      "style": "practical",
      "cat": "模板素材"
    }
  ],
  "summary": {"total": 258, "publish": 0, "hold": 90, "skip": 168, "qualified": 11},
  "quota": {"used": 7, "cap": 6, "full": true},
  "sources": [
    {"key": "xianyu", "label": "闲鱼在售", "enabled": false, "rows": 0, "stale": false}
  ]
}
```

> `actions`：`publish`（值得发）/ `hold`（先存着）/ `skip`（不值得发）。
> `blocks` 是硬拦截；`notes` 是"能发但有提醒"（配额满、类目扎堆、破例放出）。
> `sources[].enabled` 表示该需求源是否参与打分（`DEMAND_XIANYU=0` 时闲鱼为 false）。

### POST `/decisions/apply` — 按决策出稿

```json
{"days": 7, "push": false, "force": false, "limit": 0, "variants": 0, "account_id": 1}
```

- 后台任务，返回 `{"job_id": "...", "state": "running"}`。
- 出稿后会自动选定"原创度 safe 且分最高"的一版；`push=true` 时再投草稿箱。
- `force=true` 忽略每日配额（人工确认要发时用）。

### POST `/rewrite` — 手工洗稿

```json
{
  "ids": [3167, 3369],
  "variants": 3,
  "style": "auto",
  "theme": "auto",
  "instruction": "",
  "push": false,
  "days": 7,
  "limit": 3,
  "mode": "auto",
  "account_id": 1
}
```

- `ids` 为空时按候选顺序取 `limit` 篇。
- `mode`：`auto`（≥800 字改写 / <800 字扩写）/ `rewrite` / `expand`。

### POST `/nurture/push-backlog` — 慢投积压养号稿（2026-11-30 新增）

**用户口径**：养号稿一次投太多会被风控。所以**不跟资源稿的 `AUTO_PUSH` 走**，
按「每号每天 N 篇」慢慢推进草稿箱（`NURTURE_PUSH_PER_DAY`，默认 1）。

请求（全部可省略）：

```json
{"account_id": 0, "limit": 0, "force": false}
```

- `account_id=0` → 默认号的真实 id（与 `dispatch._target_id` 同口径）。
- `limit=0` → 取今日剩余额度；给了值也会被截断到 `NURTURE_PUSH_PER_DAY`。
- `force=true` → 只免「今天已投过 N 篇」的扣减，**不突破每日上限**（排障用）。

响应：

```json
{
  "pushed": 1,
  "titles": ["把一件小事做十九年"],
  "account_id": 1,
  "quota": {"per_day": 1, "used_today": 1},
  "message": "已投 1 篇"
}
```

额度用完不是错误，返回 `pushed=0` 并给出原因：

```json
{"pushed": 0, "titles": [], "message": "今天这个号已经投了 1/1 篇，明天再投下一篇"}
```

规则：

- 只取 `status='rewritten'` 的积压稿，**从最早一篇**开始投（老稿先消化）。
- 投前正文再过一遍 `nurture.check_clean()`（规则收紧前生成的稿可能带链接）；
  命中禁项的直接跳过。
- 投成功才 `mark_pushed`（写 `drafted_at`）；失败的留在 `rewritten` 等下次，
  不会被误记为已投。
- 每日额度按 `drafted_at` 计数，**重复登记不会刷新它**。

`GET /nurture` 同时返回额度面板：

```json
{"push_quota": {"per_day": 1, "used_today": 1, "left_today": 0, "backlog": 113}}
```

CLI：`python main.py nurture --status` 看额度/积压；`nurture --push-backlog` 手动慢投。

### GET `/nurture/publish-status` — 养号稿单发调度器状态（2026-11-30 新增）

```json
{
  "enabled": true,
  "nurture_publish_enabled": true,
  "allow_freepublish": true,
  "auto_tag": "全自动发表",
  "publish_at": "09:00",
  "scan_sec": 60,
  "thread_alive": true,
  "running": false,
  "last_run": 1764027600.0,
  "last_error": "",
  "last_results": [{"account_id": 9, "appmsgid": "100000xxx",
                    "ok": true, "verdict": "sent", "step": "结果判定"}],
  "note": "养号稿每日单发已开启：09:00 后每个「全自动发表」号从草稿箱挑一篇养号稿单发…"
}
```

### POST `/nurture/publish-run?force=false` — 立即跑一轮养号稿单发（2026-11-30 新增）

异步 job，返回 `{"job_id": ..., "status": {...}}`。

- 正常节奏由服务端 `NURTURE_PUBLISH_AT`（默认 09:00）到点自动跑，本接口只给排障用。
- `force=false` 且还没到时间点 → `400`（提示加 `force=true`）。
- 开关未开（`NURTURE_PUBLISH_ENABLED=0` 或 `WX_ALLOW_FREEPUBLISH=0`）→ `409`。
- **幂等**：每天每号最多排一条（`publish_schedules` 里 `created_by='nurture_scheduler'`
  且 `due_at` 落在当天、未取消）；某篇养号稿只要被自动排过一次（任意结果），
  后续不再挑它 —— 发成功的不会再发，被拦截的转人工，不会每天卡在同一篇。
- 发表走 `server/publish_scheduler.py` 同一套逐篇链接校验：养号稿零链接，
  正文出现任何外链都会被拦下（`status=failed`、`clicked_at=0`）。

`GET /nurture` 现在额外返回简要状态：

```json
{"publish_scheduler": {"enabled": true, "publish_at": "09:00",
                       "thread_alive": true, "last_error": ""}}
```

CLI：`python main.py nurture --publish-status` 看状态；`nurture --publish [--force]` 立即跑一轮。

---

## mp 账号 / 续期 / 代理

### POST `/mp/import` — 导入 Cookie（同步）

```json
{
  "cookie": "slave_sid=...; slave_user=...; bizuin=...",
  "name": "顺心漫笔",
  "group": "组A",
  "ua": "",
  "proxy": "socks5://user:pass@1.2.3.4:1080",
  "dry_run": false,
  "require_permit": true
}
```

```json
{
  "ok": true,
  "account": {"id": 3, "name": "顺心漫笔", "has_fingerprint": true, "proxy": "socks5://***@1.2.3.4:1080"},
  "permit": true,
  "write_ok": true,
  "require_permit_ok": true,
  "reason": "ok",
  "message": "permit=1 · 写可用"
}
```

- `dry_run=true` 只验证不落库。
- Cookie 等同账号控制权：接口**不回显** Cookie，日志脱敏。

### POST `/mp/login` — 扫码登录（异步任务）

```json
{
  "account_id": 0,
  "name": "",
  "group": "组A",
  "ua": "",
  "proxy": "",
  "timeout": 300,
  "require_permit": true
}
```

```json
{"job_id": "mp-7f3c2a", "state": "waiting_scan"}
```

轮询 `GET /mp/jobs/{job_id}`；二维码图片 `GET /mp/jobs/{job_id}/qr`。
任务状态：`queued / running / waiting_scan / done / error`。

### GET `/mp/accounts` — 账号与续期概览

```json
{
  "items": [{
    "id": 3, "name": "顺心漫笔", "nickname": "顺心漫笔", "enabled": true,
    "has_fingerprint": true, "proxy": "socks5://***@1.2.3.4:1080",
    "proxy_group": "组A", "profile": {"viewport": "1920x1080", "hardware_concurrency": 8},
    "last": {"ret": 0, "reason": "ok", "days_left": 2.1, "created_at": 1793200000.0},
    "last_probe": {"ret": 0, "reason": "ok", "permit": 1, "write_ok": 1,
                   "days_left": 2.1, "created_at": 1793200000.0},
    "next_action": "2.1 天后自动续期", "consecutive_fail": 0
  }],
  "count": 1
}
```

> **`last` vs `last_probe`（2026-11-24 新增）**：`last` 是最近一行流水，
> 但退避期间写的那行 `reason="backoff"` **没有真正发请求**，`permit/write_ok`
> 是默认 `False`。判断"能不能写/能不能续"必须读 `last_probe`（最近一次真实
> 探测），`last` 只用于展示最近发生了什么（含退避原因）。
> 退避行不计入 `attempts` / `consecutive_fail`。

### GET `/mp/accounts/{aid}/web-session` — 桌面端「进后台发帖」登录态（2026-11-10 新增）

仅允许**本机 127.0.0.1 / ::1** 调用（其它来源 403）。返回解码后的 cookie 与 token，
由 Electron 主进程读取后注入独立 session 打开 `mp.weixin.qq.com` 后台，
**不经过前端页面**，避免登录态暴露给渲染层。

```json
{
  "account_id": 16,
  "label": "岁月感怀Ly03",
  "token": "53291067",
  "cookies": {"slave_sid": "<...>", "slave_user": "gh_xxx", "bizuin": "<...>"},
  "ua": "Mozilla/5.0 ... Chrome/142.0.0.0 Safari/537.36",
  "proxy": "socks5h://user:pass@host:port",
  "home_url": "https://mp.weixin.qq.com/cgi-bin/home?t=home/index&lang=zh_CN&token=...",
  "editor_url": "https://mp.weixin.qq.com/cgi-bin/appmsg?t=media_appmsg_edit_v2..."
}
```

- 账号无 cookie → 409；账号不存在 → 404。
- 桌面端入口：账号页每行的「进后台发帖」→ IPC `open-mp-editor` → 主进程用
  `session.fromPartition("persist:mp-<id>")` 注入 cookie/UA/代理后打开后台窗口。

### POST `/mp/accounts/{aid}/tags` — 账号标签

```json
{"tags": "项目A,重点"}
```

```json
{"ok": true, "tags": "项目A,重点", "tags_list": ["项目A", "重点"]}
```

- 逗号/顿号/分号分隔，自动去重；**空串 = 清空**；单标签 ≤20 字、最多 12 个。
- `GET /mp/accounts?tag=项目A` 按标签精确筛选；`GET /mp/tags` 返回标签及账号数。

### POST `/mp/accounts/bulk` — 批量启停/标签

```json
{"ids": [1, 2, 3], "enabled": false, "add_tags": "矩阵1", "remove_tags": "重点"}
```

```json
{"ok": true, "changed": 3}
```

### GET `/mp/isolation` — 多号防关联评分

```json
{
  "items": [{
    "id": 1, "label": "演示一号", "score": 100, "level": "high",
    "issues": ["登录指纹相同", "代理出口相同", "浏览器指纹档案相同", "UA 相同"],
    "conflicts_with": [2]
  }],
  "pairs": [{
    "a_id": 1, "b_id": 2, "a_label": "演示一号", "b_label": "演示二号",
    "score": 100, "level": "high",
    "issues": ["登录指纹相同", "代理出口相同"]
  }],
  "summary": {"high": 2, "medium": 1, "low": 0, "clear": 0, "accounts": 3, "pairs": 3}
}
```

- 维度权重：登录指纹 40 / 代理 30 / exit IP 25 / 浏览器档案 20 / UA 10 / 地理 10；
  本机 IP 10、无指纹 8。
- ≥60 高关联、≥30 中关联；默认排除停用号，`?include_disabled=true` 可纳入。

### POST `/mp/proxies/import` — 批量导入代理

```json
{"text": "上海,socks5://u:p@1.2.3.4:1080,项目A,2026-12-31\nhttp://2.2.2.2:8080", "group": "项目A"}
```

```json
{"ok": true, "created": 2, "updated": 0, "skipped": 0, "count": 2, "errors": []}
```

- 行格式：`url` / `标签,url,分组[,到期日[,备注]]`（逗号、Tab、`|` 均可）；
  也接受 JSON 数组；重复 URL 按更新处理。
- 到期日必须是 `YYYY-MM-DD`；已过期代理不会被 `pick_proxy` 分配。

### PATCH `/mp/proxies/{pid}` — 到期/提取链接

```json
{"expires_on": "2026-12-31", "extract_url": "https://provider.example/extract?token=..."}
```

```json
{"ok": true, "days_left": 63}
```

- `extract_url` 只落库、列表只返回 `has_extract_url`，不会回显明文。
- `expires_on=""` 清空到期日；`extract_url=""` 清空链接。

### GET `/mp/scheduler` — 进程内自动续期

```json
{
  "enabled": true, "thread_alive": true, "running": false,
  "interval_min": 60, "last_finished": 1793230722.5,
  "next_run": 1793234322.5,
  "last_results": [{
    "account_id": 1, "label": "演示一号", "ok": true, "reason": "ok",
    "text": "今日已续期", "switched": false, "days_left": 2.5
  }],
  "note": "自动续期已开启：按检查间隔逐号判断，已续/未到期/退避中的号会跳过。"
}
```

- 桌面安装版启动后端时设 `GZH_AUTO_RENEW=1`（默认 60 分钟一轮）；
  开发/CLI 默认关闭，避免误动开发库。
- `POST /mp/scheduler/run` 立即在后台线程跑一轮，不阻塞请求。
- 只处理 `enabled=1` 且 `renew_owner=self` 的号；每日一次/退避/无指纹拒绝由
  `mp_renew.renew` 自己判断。

### POST `/mp/renew/switch` — 手动续期（会切换会话）
```json
{"account_id": 3, "force": true}
```

```json
{
  "ok": true, "reason": "ok", "text": "续期成功", "permit": true,
  "write_ok": true, "switched": true, "ret": 0, "notes": []
}
```

> 默认续期流程**不 switch**（保留写会话）；只有手动调用或 `force` 才切换。

### POST `/mp/proxies` — 手动添加代理

```json
{"label": "组A-01", "url": "socks5://user:pass@1.2.3.4:1080", "group": "组A", "note": ""}
```

```json
{"ok": true, "id": 5}
```

> 代理 URL 在列表/界面一律掩码；仅写库与出站连接时使用明文。

---

## 授权 / 团队 / 备份

### GET `/license` — 授权状态

```json
{
  "activated": true, "valid": true, "edition": "personal", "edition_name": "个人版",
  "issued_to": "张三", "expires": "", "days_left": null,
  "machine": "UMD6Y-JUKYZ-LA55V-N", "machine_ok": true,
  "limits": {"max_accounts": 10, "max_users": 1, "team": false},
  "enforced": false, "error": "", "summary": "个人版 · 永久"
}
```

### POST `/license/activate` — 激活

```json
{"key": "<payload>.<signature>"}
```

- Ed25519 离线验签；`machine` 不为 `*` 时必须与本机机器码一致。
- 授权只限制账号/团队席位；`LICENSE_ENFORCE=1` 才硬拦截，默认只提示。

### 云端卡密 `/cloud/license`（复用 license_server）

服务端在 `https://wanp.tian1she.xyz`（`/opt/license_server`），协议：

| 接口 | 方法 | 说明 |
|---|---|---|
| `/activate` | POST | `{card_key, machine_code}` → `{expires_at, ts, sig}`，首绑机器 |
| `/heartbeat` | POST | 同上；禁用/过期/换机返回 `ok=false` |
| `/action_token` | POST | `{card_key, machine_code, action}` → 短时动作令牌 |
| `/llm/chat/completions` | POST | `Authorization: Bearer <卡密>\|<机器码>`，OpenAI 兼容 |

本地接口：

```json
GET /api/cloud/license
{
  "ok": true,
  "status": {"active": true, "valid": true, "product": "gzhzdfw",
             "card_tail": "6cc3", "machine_code": "UMD6Y-...",
             "expires_at": "2026-11-03 09:42:29", "days_left": 1.0,
             "reason": "", "last_check": 1793583868.1},
  "server": "https://wanp.tian1she.xyz", "product": "gzhzdfw"
}
```

- `POST /api/cloud/license/activate`：body `{"card_key": "20位十六进制"}`；
- `POST /api/cloud/license/heartbeat`：续签并检测禁用；
- `DELETE /api/cloud/license`：只清本机缓存，不释放服务端绑定；
- `LICENSE_ENFORCE=1` 时，未激活/失效会拦 `/rewrite`、`/decisions/apply`、
  `/tasks/*/push`、`/mp/login`、`/mp/import`、`/mp/renew/switch`、
  `POST /nurture`（含 `/nurture/push-backlog`，按前缀匹配）；
- `LLM_VIA_LICENSE_SERVER=1` 时洗稿走 `/llm/chat/completions`，客户端不再需要上游 Key。

### 出稿引擎 `/llm/engine`（2026-11-09 新增；**2026-11-19 改为统一云端**）

> **变更（2026-11-19）**：取消「自配 Key」，发行版所有出稿统一走云端 AI，用户充值卡密后直接使用，
> 不持有上游 Key。`mode=self` 仅在 `LICENSE_ENFORCE=0` 的开发模式下保留。

引擎语义（切换只接管 **LLM 出稿环节**，授权/候选池/打分本就云端）：

- `cloud`（发行版唯一）：洗稿走 license-server 代理，prompt 服务端组装，客户端不落上游 Key；
- `self`（仅开发模式）：自配 DeepSeek Key 直连，走本地 `prompts/rewrite.py`（与服务端同源）。

```json
GET /api/llm/engine
{"mode": "cloud", "locked": true, "provider": "deepseek", "model": "deepseek-chat",
 "base_url": "https://api.deepseek.com", "api_key_set": true,
 "api_key_masked": "sk-e****fe29", "cost_per_article": "≈¥0.006"}
```

- `locked`：发行版（`LICENSE_ENFORCE=1`）为 `true`，出稿强制云端，前端据此隐藏自配 Key 入口；
- `POST /api/llm/engine`：body `{"mode": "cloud"|"self", "api_key": "", "base_url": "", "model": ""}`；
  发行版传 `mode=self` 直接返回 `{"ok": false, "error": "发行版出稿统一走云端代理…"}`，不写 .env；
  开发模式 `self` 时 `api_key` 必填（除非此前已配过）；写入 `GZH_HOME/.env`
  （`LLM_VIA_LICENSE_SERVER` / `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`，
  经 `core/envfile.upsert_env` 保持键唯一）并热更新运行时 settings，**立即生效无需重启**；
- `POST /api/llm/test`：body 同上可选，发一个 8-token 最小补全验证连通（401/402/429 有友好提示）；
  传入的 Key 只用于本次测试，**不落盘**；
- 桌面安装版：Electron 启动时**不再读取** `.env` 的 `LLM_VIA_LICENSE_SERVER`（防止用户改写绕开云端），
  非开发模式一律强制 `LLM_VIA_LICENSE_SERVER=1`；`pipeline/rewriter.call_llm` 亦在
  `license_enforce` 时强制云端，双保险。其余强制项（`LICENSE_ENFORCE` / `DECIDE_VIA_LICENSE_SERVER` /
  `CLOUD_CANDIDATES`）不变。

### 自助购买 `/cloud/pay/*`（2026-11-09 新增，dulupay OpenAPI 自动发卡）

本地后端透传 `license-server`（`https://wanp.tian1she.xyz`）的支付接口，前端不直连云端（避免跨域、
机器码由本地注入）。license-server 侧协议（2026-11-09 由易支付兼容接口纠偏为嘟噜 OpenAPI）：

| 端点 | 方法 | 说明 |
|---|---|---|
| `/plans` | GET | 套餐三档（月 ¥19.9/30天、季 ¥49.9/90天、年 ¥169/365天），`enabled` 标识支付通道是否已配置 |
| `/pay/order` | POST | `{plan, pay_type, machine_code}` → `{order_no, pay_url}`；服务端调 `POST /openapi/v1/pay/cashier`（JSON 正文 + RSA 头签名）取 `cashier_url` |
| `/pay/notify` | POST | 嘟噜 OpenAPI 异步通知（JSON POST）：`DULUPAY-NOTIFY-V1` RSA 验签 → event/user_no/订单号/金额核对 → 原子占位 → 锁外发卡；应答正文恰为 `success` |
| `/pay/order/{no}` | GET | 轮询：`pending/paid/expired`，paid 才回 `card_key`；订单 2h 未付惰性过期 |
| `/pay/return` | GET | 支付完成浏览器落点（纯提示页） |
| `/pay/health` | GET | **管理端自检**（Header `X-Admin-Key`）：与商户后台 OpenAPI 凭据逐项核对（2026-11-10 新增） |

`GET /pay/health` 响应示例（不回显私钥/平台公钥）：

```json
{
  "ok": true,
  "gateway": "https://api.dulupay.com",
  "user_no": "204394473784",
  "key_id": "adadc68721d6475d0a509ad035e58496",
  "plat_kid": "c7413b45da683aa818072babb1daae2b",
  "plat_kid_src": "config",
  "plat_kid_derived": "c7413b45da683aa818072babb1daae2b",
  "plat_kid_match": true,
  "private_key_loaded": true,
  "platform_key_loaded": true
}
```

客户端流程：`payOrder` → `window.open(pay_url)`（Electron 转系统浏览器）→ 3s 轮询 →
paid 后自动调用现有 `/cloud/license/activate` → 到期时间**续费顺延**
（服务端 `/activate`：同机器码已有同产品有效卡时，新卡到期 = max(旧卡到期, now) + 天数；
reset 冻结的 fixed 卡不参与顺延，2026-11-02 防刷周期防线不受影响）。

支付商户参数在服务器 `/opt/license_server/.pay_config`（600，实时读取无需重启）：
`EPAY_USER_NO`（用户号）/ `EPAY_KEY_ID`（商户密钥编号）/
`EPAY_PLATFORM_KEY_ID`（平台密钥编号，后台展示值原样填，缺省回退公钥 DER 摘要）/
`EPAY_PRIVATE_KEY`（商户私钥单行 base64）/ `EPAY_PLATFORM_PUBLIC_KEY`（平台公钥单行 base64）/
`EPAY_GATEWAY`（默认 `https://api.dulupay.com`）。
`/pay/notify` 安全：平台公钥 RSA-2048/SHA-256 头验签、回调 user_no/订单号/金额与本地订单比对（防改单）、
订单号幂等（防重复发卡）、发卡失败回退订单状态由平台重试；域名需在 dulupay 后台过白。
`plat_kid` 以配置值为准，与公钥推导值不一致时仅打 `[pay] plat_kid_mismatch` 日志。

### POST `/auth/login` — 团队登录

```json
{"username": "admin", "password": "********"}
```

```json
{
  "ok": true,
  "token": "wmIJoYJFx3PzXvV_5LIf-ISdMkqRoUb7_3xHVuJVfdA",
  "user": {"id": 1, "username": "admin", "role": "admin", "role_name": "管理员"}
}
```

- 令牌 30 天有效，服务端只存 SHA-256；密码 **scrypt**（老 PBKDF2 记录登录后自动升级）。
- 连续 5 次失败锁定 10 分钟（按 IP + 用户名）；同一 IP 累计 30 次失败也会锁定 10 分钟。

### POST `/team/bootstrap` — 创建首个管理员

```json
{"username": "admin", "password": "至少8位", "display_name": "管理员", "token": "BOOTSTRAP_TOKEN"}
```

响应同 `/auth/login`。仅在**没有任何团队账号**时允许：
- 本机回环：可不带 `token`；
- 对外监听 / 反代后面：必须带 `token`，且与服务端 `BOOTSTRAP_TOKEN` 完全一致。

### POST `/team/users` — 添加成员（admin）

```json
{"username": "op1", "password": "至少8位", "role": "operator", "display_name": "运营一号"}
```

```json
{"ok": true, "user": {"id": 2, "username": "op1", "role": "operator", "enabled": true}}
```

角色：`admin`（全部）/ `operator`（业务写）/ `viewer`（只读）。

### GET `/team/audit` — 审计日志（admin）

```json
{
  "items": [{
    "id": 12, "actor": "admin", "action": "backup.create",
    "target": "gzhzdfw-backup-20261029-001556-manual.zip", "detail": "",
    "ip": "127.0.0.1", "created_at": 1793204156.75
  }]
}
```

### POST `/backups` — 创建备份

```json
{"reason": "manual"}
```

```json
{
  "ok": true,
  "item": {
    "name": "gzhzdfw-backup-20261029-001556-manual.zip",
    "size": 5011, "created_at": 1793204156.75, "reason": "manual",
    "counts": {"accounts": 3, "mp_accounts": 2, "rewrite_tasks": 120},
    "files": ["gzhzdfw.db"],
    "download_url": "/api/backups/gzhzdfw-backup-20261029-001556-manual.zip/download"
  }
}
```

- 备份包只含 `data/gzhzdfw.db`、`data/memory.db` 与 `manifest.json`；
  **不含** `.env` 与 Cookie 加密密钥。Cookie 与代理 URL 在库里是 Fernet 密文，
  换机器恢复后需要重新扫码/重新填写代理（密钥不同无法解密）。
- 目录：`%GZH_HOME%/backups`，自动清理最近 20 份之外的本项目自动备份。

### POST `/backups/{name}/restore` — 恢复（必须确认）

```json
{"confirm": true}
```

```json
{
  "ok": true,
  "restored": ["gzhzdfw.db"],
  "safety_backup": "gzhzdfw-backup-20261029-002001-pre-restore.zip",
  "counts": {"accounts": 3, "mp_accounts": 2},
  "note": "当前连接不需要重启；刷新页面即可看到恢复后的数据。"
}
```

> 恢复前自动创建 `pre-restore` 备份；恢复后正在执行的洗稿/续期任务建议先等结束。

### GET `/alerts` — 告警中心

```json
{
  "items": [{
    "id": 3, "level": "err", "kind": "proxy", "status": "open",
    "title": "代理失败：坏代理", "detail": "该代理不会被分配；请检查账号密码/端口或更换。",
    "account_id": 0, "proxy_id": 1, "updated_at": 1793230538.13,
    "muted_until": 0, "acked_by": ""
  }],
  "count": 1,
  "summary": {"err": 1, "warn": 2, "info": 0, "open": 3, "acked": 0, "active": 3},
  "sync": {"created": 3, "updated": 0, "resolved": 0, "suppressed": 0, "active": 3}
}
```

- 每次 GET 先做一次幂等同步：账号缺指纹/无代理、续期 dead/switch_failed/permit=0/即将到期、
  代理 failed/slow/过期/3 天内到期、代理池为空、授权失效都会生成告警。
- 同一问题 `dedupe_key` 稳定；条件消失自动 `resolved`，再出现时新建一条。
- 手动「解决」后若条件仍在，后续同步只更新 `last_seen`、不会重开；等条件消失后再出现才新建。
- `status`：`active`（默认，open+acked）/ `open` / `acked` / `resolved` / `all`。
- 已确认的告警不会被后续同步重新打开；`mute` 只影响展示与计数。

---

## 定时发表 `/publish/*`（2026-11-26 新增）

> ★ 这是全项目唯一会**真的把内容发出去**的链路。默认关闭，三层约束：
> ① 总开关 `WX_ALLOW_FREEPUBLISH=1`；② 群发第二把钥匙 `PUBLISH_ALLOW_MASS=1`
> 且每条任务 `confirm_mass=true`；③ 安装版在 `_license_block` 里 `/api/publish` 走卡密校验。

微信后台没有「文章定时」字段，官方 `freepublish/submit` 也没有时间参数（还需 AppSecret）。
所以是**自研调度到点 + Playwright 点真实按钮**（`publishers/mp_publish.py`）。

### GET `/publish/status` — 调度器状态

```json
{
  "enabled": true, "allow_freepublish": true, "allow_mass": false,
  "thread_alive": true, "running": false, "scan_sec": 60, "max_attempts": 3,
  "last_run": 1793230538.13, "last_finished": 1793230541.02, "last_error": "",
  "last_results": [],
  "stats": {"pending": 1, "running": 0, "sent": 7, "failed": 1, "unknown": 0,
            "canceled": 0, "mass_sent": 2, "next_due": 1793234138.0},
  "note": "定时发表已开启：只执行在网页/CLI 里显式建过的任务。"
}
```

- `stats.mass_sent` 是**累计已群发篇数，不是本月剩余额度**——官方只给累计 `app_msg_sent_cnt`。
- `enabled=false` 时调度线程根本不存在，`start()` 直接返回。

### GET `/publish/schedules` — 任务列表

**Query**：`status`（逗号分隔，空=全部）、`account_id`、`limit`（1–500，默认 100）、`offset`。

```json
{"items": [{
  "id": 4, "account_id": 1, "appmsgid": "1000000123", "task_id": 88, "article_id": 5012,
  "title": "某标题", "mode": "publish", "confirm_mass": false, "due_at": 1793230538.13,
  "status": "pending", "attempts": 0, "next_try_at": 0, "clicked_at": 0, "clicked": false,
  "last_error": "", "result": "", "sent_at": 0, "created_by": "local"
}], "count": 1}
```

### POST `/publish/schedules` — 建定时任务

```json
{"account_id": 1, "appmsgid": "1000000123", "mode": "publish",
 "at": "2026-11-26 20:30", "task_id": 88, "confirm_mass": false}
```

| 字段 | 说明 |
|---|---|
| `appmsgid` | 必填，指定账号草稿箱里的数字草稿 ID |
| `mode` | `publish`（发表，默认） / `mass`（群发） |
| `at` | `YYYY-MM-DD HH:MM`、`YYYY-MM-DD HH:MM:SS`、`YYYY/MM/DD HH:MM`；空 = 1 分钟后 |
| `task_id` | 可选，成稿记录 ID。执行时必须能按账号和草稿 ID 唯一核对到该任务；未关联的独立单篇必须无外链 |
| `confirm_mass` | `mode=mass` 时**必须** `true`，否则 400 |
| `notify` | 发表时在确认窗勾「群发通知」；`mode=mass` 时忽略（群发本身推粉丝）。默认 `false` |

错误：总开关关 → 409；mass 但 `PUBLISH_ALLOW_MASS=0` → 409；草稿不在箱 → 404；
同一草稿已有一条在途 → 409（部分唯一索引 `ux_publish_active`）。
同号同一本地日已有 `mass` 任务 → 409（群发频率限制）。

建任务时检查草稿在箱并记录首篇标题。发表时才从支持的微信编辑器读取实际全稿，不能用建任务时的首篇或 `html_path` 代替。

**补发（2026-12-01）**：本接口**不能**创建同号同日第二条群发。补发只走 CLI
`python main.py publish --resend <旧任务ID>`（`db.create_resend_schedule`），条件是旧任务为
同号同稿 `mass` + `unknown` + 已点过提交、该号当天没有任何 `sent` 群发、草稿仍唯一绑定在
`scheduled` 合并批次上且批次正指向该旧任务。成功时新建一条 `pending` 任务并把批次 `schedule_id`
改指它，旧 `unknown` 行原样保留。补发出来的新任务与普通任务一样用
`POST /publish/schedules/{id}/now` 或 `python main.py publish --now <新ID>` 执行；被编辑器快照
或逐篇链接校验拦下时同样落 `failed` + `verdict=blocked`、`clicked_at=0`，修好后可再执行。
2026-12-01 实测：旧 1–6/16（七个号停在群发确认页的 `unknown`）经 `--resend` 补成 19–25，
逐条 `--now` 后全部 `sent`（六条带 `ret=0` + `msgid`，另 3 条为平台「已发表」页）；
按已发表列表接口按本地日核对，各命中 1 次、无重复，七篇草稿均已离开草稿箱。
详见 `doc/mp后台接口备忘.md` 的「补发口径」。

### POST `/publish/schedules/{id}/cancel` — 取消

仅 `pending` 可取消，其它状态 404。返回 `{"ok": true}`。

### POST `/publish/schedules/{id}/now` — 立即执行

**Body / Query**：无；路径参数 `id` 为定时任务 ID。**同步返回，通过校验会真的发出去。**

**变更（2026-11-27）**：立即执行、CLI 和定时任务共用数据库抢占和逐篇链接校验。提交前读取同页的完整实际草稿，
核对账号、草稿、篇序和逐篇来源，再核对标题、摘要、作者、正文、阅读原文及可识别的跳转组件。
同一账号的同一个草稿只能归属一条成稿任务。链接必须匹配该篇可信记录中的直达分享目标（保留协议、路径、分享码、查询参数），
不使用调用方或其它篇的白名单，也不从本地 HTML 或域名推断归属。整稿通过后，安装版按真实内容逐篇授权；
首次点击前再核对同一快照和来源。

```json
{"ok": true, "id": 4, "verdict": "sent", "step": "结果判定",
 "mode": "publish", "account_id": 1, "title": "某标题"}
```

逐篇校验未通过时返回 HTTP `200`，例如：

```json
{"ok": false, "id": 4, "verdict": "blocked", "step": "逐篇链接校验",
 "error": "第 2 篇：正文：跳转地址：不在本篇我方链接白名单",
 "mode": "publish", "account_id": 1, "title": "某标题"}
```

这条任务记为 `status=failed`，`clicked_at=0`；`last_error` 和告警写入篇号、字段及原因。
校验不访问目标网址，也不自动替换链接；错误原因不带完整链接和凭证。拦截后不自动重试。

| verdict | 含义 | 是否自动重试 |
|---|---|---|
| `sent` | 流程判定已发表或已群发 | 否 |
| `failed` | 预检失败、按钮不可用等明确失败 | 仅未点击且可重试时退避，≤ `PUBLISH_MAX_ATTEMPTS` |
| `unknown` | 已点击但超时/断网/看不懂的弹窗；群发仅在结果窗口内拿不到提交响应（`POST /cgi-bin/masssend?t=ajax-response&is_release_publish_page=1` 的 `ret`/`msgid`）时才算 —— 2026-12-01 起不再因跳到 `masssendpage` 直接判 unknown（实测提交就发生在编辑器页） | **否，转人工** |
| `blocked` | 无法核实实际稿、逐篇校验、开关、卡密或平台验证拦截 | 否；点过提交后被平台拦截仍须人工核对 |

任务不存在返回 HTTP `404`，如 `{"detail": "任务不存在"}`。立即执行可跳过到期和退避时间，
但只允许未标记提交的 `pending` / `failed`。如果抢占冲突（包括同号同稿另有在途任务），或正在执行、
已取消、结果未知、已发出或已标记提交，返回 HTTP `409`，例如 `{"detail": "任务当前是 running，不能重复执行"}`。
数据库不可用返回 HTTP `503`，如 `{"detail": "无法领取定时发表任务"}`。

### 幂等保证（比准时更重要）

- 网页、CLI 和定时任务原子抢占同一任务。定时扫描和抢占时都排除已标记提交的任务，并检查到期与退避。
- 持有有效租约的一方才能在点提交**之前**写 `clicked_at`；写标记的同一事务会再次核对本篇可信来源，
  来源或归属已变化时不标记、不点击。写入失败也不点。已有标记不允许再执行，
  即使浏览器返回了可重试的失败也不会重新排程。标记不等于已发出。
- 进程崩溃遗留的 `running` 一律落 `unknown`（`recover_stale`），绝不重排；旧执行方不能覆盖回收结果。
- 只有未点击且可重试的失败才按 `300s × 已尝试次数` 退避重试；逐篇校验拦截不重试。
- 每条结果写 `alerts`（`kind=publish`）+ `team.audit` + 可选 webhook（飞书/ServerChan）。

### 配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `WX_ALLOW_FREEPUBLISH` | `0` | 总开关；关闭时调度线程不启动、所有写接口 409 |
| `PUBLISH_ALLOW_MASS` | `0` | 群发第二把钥匙 |
| `PUBLISH_SCAN_SEC` | `60` | 扫描间隔（最小 15） |
| `PUBLISH_MAX_ATTEMPTS` | `3` | 未点击失败的重试上限 |

CLI 等价入口：`python main.py publish --status|--list|--run|--add|--now|--cancel`。

---

## 每日合并多图文 `/publish/merge/*`（2026-11-26 新增）

把各号当天产出的多篇单篇草稿**合成一条多图文草稿**，然后排一条定时发表。
合并线程（`server/merge_scheduler.py`）默认不启动，需要两个开关同时为真：
`PUBLISH_AUTO_MERGE=1` **且** `WX_ALLOW_FREEPUBLISH=1`。

**变更（2026-11-28）**：先逐篇只读核对原稿及我方链接，再建多图文。回读核实篇序、内容及跳转目标；
同一事务内确认所有来源未变，才登记逐篇绑定和定时任务。删除前再查整批归属，每次删除前紧邻重读
合并稿和原单篇；合并稿内容变化或绑定失效就停止清理并保留未删原稿。绑定失效时取消仍待执行且
未标记提交的合并任务，将对应批次标记为 `failed`。已被领取的任务仍由发表闸门核对。
原稿内容有变化或读不到时保留该篇。

**变更（2026-12-02）**：清理原稿要逐篇回读（每篇几十秒），而手动补跑时 `send_due_of_today()`
把 `due_at` 只顺延 5 分钟 —— 群发线程常在清理途中就领取了排程。`merge_cleanup_ready()` 现在
返回三态：`pending`（排程未被领取，按原逻辑复核并在绑定失效时取消）、`posted`（已点击/已发出/
在途，逐篇绑定一致时**继续删原稿**，不改排程状态）、`""`（整批中止）。排程已发出但原稿归属
变了时，只把批次 `error` 记为「合并稿已发出，但原稿归属已变化，停止清理」，**不再把已发出的
任务改判 `failed`**。

**变更（2026-12-02，批次状态跟随）**：此前批次建好后永远停在 `scheduled`，
`stats.merged` 恒为 0。现在 `db.finish_schedule()` 在同一写事务里把结果跟随到批次
（`_follow_merge_batch`）：只认 `created_by='merge_scheduler'` 的任务，且必须同号、
同合并稿、批次正指向本条排程、批次仍是 `scheduled`；终态 `sent`/`failed`/`unknown`
才跟随，可重试的失败保持 `scheduled`（排程自己退避）。批次变 `unknown` 后仍可走
`create_resend_schedule` 补发（它同时认 `scheduled` 和 `unknown`）。已发出的批次
（`sent`）也允许合并清理继续删原稿；`merge_cleanup_ready` 的 posted 分支同时认
`scheduled`/`sent` 批次，归属对不上时只追加 `error`，不改判已发出的结果。

**发送方式（2026-11-28）**：`PUBLISH_MERGE_MODE` 控制合并稿排的是 `publish` 还是 `mass`。
默认 `publish`；`mass` 还要求 `PUBLISH_ALLOW_MASS=1`，否则合并直接失败、不建草稿。
群发排程的 `confirm_mass` 由合并器按配置显式置 1；同号同本地日只允许一条未取消的群发任务，
建排程时冲突即回滚，合并前也会先查当天是否已有群发。
原创声明以成稿 `task_id` 全库去重（`orig_declarations`），同一成稿只声明一次，已声明过则跳过。

### GET `/publish/merge/status` — 合并调度器状态

```json
{
  "enabled": true, "auto_merge": true, "allow_freepublish": true,
  "allow_mass": true, "mode": "mass",
  "merge_at": "07:30", "send_at": "08:00",
  "merge_max": 8, "merge_window_days": 14, "notify_first": true,
  "scan_sec": 300, "thread_alive": true, "running": false,
  "started_at": 1793230000.0, "last_run": 0.0, "last_finished": 0.0,
  "last_error": "", "last_results": [],
  "untagged_accounts": [{"id": 2, "name": "号B", "tags": ""}],
  "stats": {"date": "2026-11-26", "accounts": 0, "merged": 0, "sent": 0, "failed": 0,
            "unknown": 0, "pending": 0, "scheduled": 0, "items": 0},
  "note": "每日自动合并已开启：…"
}
```

`stats.sent`（2026-12-02 新增）：排程已真的发出去的批次数（结果由
`finish_schedule` 从 `publish_schedules` 跟随而来）。`merged` 表示合并完成却没排
定时，正常流程不会停在这里。

**`untagged_accounts`（2026-12-01 新增）**：启用但没打 `PUBLISH_AUTO_TAG`
（默认「全自动发表」）的号。合并器会静默跳过它们，前端据此提示并可一键
`POST /mp/accounts/bulk {add_tags: "全自动发表"}`。`PUBLISH_AUTO_TAG` 为空
（=不过滤）时该字段恒为 `[]`。`GET /nurture/publish-status` 同口径返回该字段。

### GET `/switches` — 自动流水线开关状态（2026-12-01 新增）

```json
{
  "switches": {"wx_freepublish": true, "publish_mass": true, "merge": true,
               "nurture_publish": true, "generation": true},
  "threads": {"generation": true, "publish": true, "merge": true, "nurture_publish": true},
  "auto_tag": "全自动发表",
  "dangerous": ["wx_freepublish", "publish_mass"],
  "note": "出稿 06:00 → 合并 07:30 → 群发 08:00 → 养号 09:00（本地时间）。…"
}
```

`threads` 是各调度器**线程真实存活状态**，不等于开关：例如 `merge=true` 而
`wx_freepublish=false` 时 `threads.merge` 为 `false`（线程不存在），前端据此提示
「先开总闸」。

### POST `/switches` — 切换开关（写 .env + 热生效）

```json
{"wx_freepublish": true, "publish_mass": true, "merge": false, "confirm": true}
```

响应：

```json
{
  "ok": true, "changed": ["WX_ALLOW_FREEPUBLISH", "PUBLISH_ALLOW_MASS"],
  "switches": {…同 GET…}, "threads": {…同 GET…},
  "started": {"wx_freepublish": true, "publish_mass": true},
  "stopped": {"merge": true},
  "restart_required": false
}
```

规则（`server/routers/switches.py`）：

| 情况 | 结果 |
| --- | --- |
| 打开 `wx_freepublish` / `publish_mass` 不带 `confirm=true` | `403` |
| 单独打开 `publish_mass` 而总闸未开 | `409`（群发依赖总闸） |
| 关闭任意开关 | 不需要 `confirm` |
| 一个开关都没给 | `422` |
| 安装版（`LICENSE_ENFORCE=1`）无有效卡密 | 中间件 `403`（`/api/switches` 在卡密闸门内） |

实现细节：`core.envfile.upsert_env` 写 `GZH_HOME/.env`（已有键原地改，缺失键追加），
同时同步 `settings.*` 字段使调度器/接口立即读到新值；打开时调各调度器
`start()`（自带幂等），关闭时 `stop()` 让线程退出。**无需重启服务**。
五项开关对应关系：

| 字段 | .env 键 | settings |
| --- | --- | --- |
| `wx_freepublish` | `WX_ALLOW_FREEPUBLISH` | `wx_allow_freepublish` |
| `publish_mass` | `PUBLISH_ALLOW_MASS` | `publish_allow_mass` |
| `merge` | `PUBLISH_AUTO_MERGE` | `publish_auto_merge` |
| `nurture_publish` | `NURTURE_PUBLISH_ENABLED` | `nurture_publish_enabled` |
| `generation` | `GENERATION_AUTO` | `generation_auto` |

### GET `/generation/status` — 每日出稿调度器状态（2026-12-01 新增）

```json
{
  "enabled": true, "generation_at": "06:00", "push": false,
  "limit": 3, "variants": 3, "all_accounts": true,
  "last_day": "2026-12-01",
  "thread_alive": true, "running": false, "started_at": 1793230000.0,
  "last_run": 1793233000.0, "last_finished": 1793233600.0, "last_error": "",
  "last_result": {"day": "2026-12-01", "targets": 9, "tasks": 27, "push": false,
                  "results": [{"account_id": 6, "tasks": 3, "ok": true}]},
  "note": "每日出稿已开启：…"
}
```

### POST `/generation/run` — 立即出稿（异步）

`?force=true` 忽略「还没到 `GENERATION_AT`」和「今日已跑过」。
开关关闭 → `409`；已有其它 job 在跑 → `409`。

```json
{"job_id": "1a2b3c4d5e", "status": {...同上...}}
```

`force=false` 且未到点时 `400`。

**边界**：`kind=generation` 的 job 不写 `generation_state.json` 以外的任何状态；
同一天内 `force` 跑多次也只有 `generation_last_day` 被覆盖成当天，不累积计数。

### GET `/publish/merge/batches` — 批次列表

`?date=YYYY-MM-DD&status=merged,scheduled&limit=50`（参数都可省）。
`status` 可传逗号分隔多值。

```json
{"items": [{
  "id": 1, "account_id": 1, "merge_date": "2026-11-26", "item_count": 3,
  "source_task_ids": "11,12,13", "source_appmsgids": "1000001,1000002,1000003",
  "merged_appmsgid": "1000009", "schedule_id": 7, "status": "scheduled",
  "error": "", "created_at": 1793230000.0, "updated_at": 1793230100.0,
  "titles": ["标题一", "标题二", "标题三"]
}], "count": 1}
```

`status` 取值：`pending` / `merged`（草稿建好但定时没建成）/ `scheduled` /
`sent` / `failed` / `unknown` / `skipped`。

**2026-12-02 起** `scheduled` 不再是终态：到点的发表/群发由
`db.finish_schedule()` 把结果跟随到批次（sent/failed/unknown；可重试失败留在
`scheduled`）。已发出但原稿归属有变的批次为 `sent` + `error` 说明，不再改判。

历史数据可用 `python main.py publish --merge-backfill` 一次对账：只把「批次停在
`scheduled`、且本条排程已 `sent`/`failed`/`unknown`」的批次补正，在途/已取消的
排程不动；幂等，可重复执行。2026-12-02 已在线上补正 18 条（今日 9 条全部 `sent`）。

### POST `/publish/merge/run` — 立即合并（异步）

```json
{"account_id": 1, "dry_run": false}
```

| 字段 | 说明 |
|---|---|
| `account_id` | `0` = 全部启用号；指定则只合并该号 |
| `dry_run` | `true` = 只读预检候选原稿，**不补封面、不建草稿、不删原稿、不排定时** |

返回 `{"job_id": "...", "account_id": 1, "dry_run": false}`，轮询 `/jobs/{id}`。
错误：`WX_ALLOW_FREEPUBLISH=0` 或 `PUBLISH_AUTO_MERGE=0` → 409。

### 幂等与顺序（写进代码的硬约束）

1. `merge_batches` 的 `UNIQUE(account_id, merge_date)` 保证同号同日只登记一个批次。
2. 顺序固定：**只读审原稿 → 建多图文 → 逐篇回读核实 → 原子登记逐篇绑定和排程 → 复核原稿再删**。
   建稿、回读或登记失败都保留原单篇。尝试建稿后、排程前的失败登记为 `failed`，不在当天反复建稿；可能有待人工核对的新草稿。
3. 发表前再核对实际稿与批次的有序逐篇绑定。旧库迁移不会为旧批次补造绑定，缺绑定、篇目变更或顺序变更都拦截。
4. 选稿口径是「最近 `PUBLISH_MERGE_WINDOW_DAYS` 天内、尚未被任何批次合并过」，
   而不是「今天」—— 否则超过 `PUBLISH_MERGE_MAX` 被留下的稿次日再也扫不到。

### 配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `PUBLISH_AUTO_MERGE` | `0` | 合并线程总开关（还需 `WX_ALLOW_FREEPUBLISH=1`） |
| `PUBLISH_MERGE_AT` | `07:30` | 每天几点扫描合并 |
| `PUBLISH_SEND_AT` | `08:00` | 合并出的多图文排到几点发表 |
| `PUBLISH_MERGE_MAX` | `8` | 每号每天最多合并几篇，多的留到次日 |
| `PUBLISH_MERGE_WINDOW_DAYS` | `14` | 只自动合并最近几天的稿（2026-11-30 由 3 扩到 14，让积压草稿重回窗口；逐篇快照校验仍会拦下失效或来源不符的旧稿） |
| `PUBLISH_NOTIFY_FIRST` | `1` | 首条带「群发通知」 |
| `PUBLISH_MERGE_SCAN_SEC` | `300` | 合并扫描间隔（最小 60） |

CLI 等价入口：
`python main.py publish --merge [--dry-run] [--account N]`、`python main.py publish --merge-status`。

---

## 约定与安全边界

1. **默认只建草稿**：`WX_ALLOW_FREEPUBLISH=0`（默认）时全项目不会调用
   `freepublish` / `masssend`，调度线程不启动、`/publish/*` 写接口一律 409，功能等同不存在。
   显式开启后走 `/publish/*` 的定时发表/群发（**双开关 + 群发逐条确认 + 点过提交永不重试**），
   且 `publishers/mp_draft.py` 里依旧不出现上述任何一个接口（`tests/test_mp_publish.py` 有护栏）。
2. **链接审计在路由之前**：无论官方 API 还是 mp 后台，标题+摘要+正文出现非我方网盘链一律拒绝投放。
3. **账号不许退回默认**：指定了 `account_id` 而该号没有凭证/登录态时直接报错，不会投到别的号。
4. **防重复投**：按 `rewrite_tasks.pushed_accounts` 判断；`push-all` 也会跳过已投号。
5. **重任务异步**：`/rewrite`、`/decisions/apply`、`/nurture`、`/tasks/push-all` 返回 `job_id`，
   轮询 `/jobs/{id}` 获取进度。

---

## 云端授权接口（license-server，非本地 /api）

> 基址：`https://wanp.tian1she.xyz`。以下接口由卡密服务端提供，客户端
> 通过 `core/cloud_license.py` 调用；本地 FastAPI 不转发。

| 接口名称 | 方法 | 路径 | 请求参数 | 响应示例 |
|---|---|---|---|---|
| 激活 | POST | `/activate` | `{card_key, machine_code, product}` | `{expires_at, ts, sig}` |
| 心跳 | POST | `/heartbeat` | `{card_key, machine_code}` | `{ok, expires_at, ts, sig}` |
| 动作令牌 | POST | `/action_token` | `{card_key, machine_code, action, product, client_version}` | `{ok, ts, sig, expires_at, hb_sig}`（`hb_sig` 供客户端替代每日心跳，2026-11-04） |
| 内容判定 | POST | `/policy/check` | `{card_key, machine_code, product, action, title, content, client_version}` | `{ok, verdict, reasons, token, content_sha, ts}` |
| 选题打分 | POST | `/decide` | `{card_key, machine_code, product, account_id, client_version, candidates:[{article_id,title,blocks,factors,raw}]}`（2.1.4 的 `raw` 含 `res_key/pan_urls`；2026-11-24 起 `heat` 按**题材**重算，过气题材进 `blocks` 判 skip） | `{items, weights, pass_line, hold_line}` |
| 数据健康 | GET | `/data/health` | 无 | `{redian:{exists,rows,age_hours,size},memory:{...}}` |
| 候选池 | POST | `/data/candidates` | `{card_key,machine_code,product,account_id,days,limit,keyword,min_read,exclude_ids,client_version}` | `{items:[{article_id,title,content,pan_urls,my_pan_urls,res_key,heat,score,...}],data_age_hours,count}` |
| 数据重载 | POST | `/data/reload` | Header `X-Admin-Key` | `{ok:true}` |
| 发布授权 | POST | `/publish/authorize` | `{card_key, machine_code, product, action, article_id, account_id, title, content, client_version}` | `{ok, verdict, reasons, token, content_sha, ts}` |
| 云端生成 | POST | `/llm/generate` | `{card_key, machine_code, product, decision_token, title, content, ...}` | `{content, model, tokens}` |

**候选池配额**：每卡每日按**实际返回条数**计（默认 5000，`CANDIDATE_DAILY_LIMIT`
可调；0 = 不限制），单次最多 50 条、`days` 1~30。旧实现按请求的 `limit` 扣额度，
决策页刷新 4 次就会耗尽 200 的日额度，2026-11-04 已修正。

**候选池热度排序（2026-11-24）**：`score = 材料分 × max(0.15, heat/100)`，
`heat` 为**题材级**热度（0-100，见下）。旧实现完全不用 heat，候选按阅读/质量排，
实测 30 个候选里 14 个是剩余窗口 0% 的尾声，系统一直在吃尾巴。

**题材级热度（2026-11-24）**：`/data/candidates` 与 `/decide` 的 heat 都按
「题材」（标题归一后的资源本体）而不是单条盘链聚合。一个热点被 15 个号追发时，
每个号各用自己的盘链，盘链层 `authors=1` 会让拥挤度惩罚失效（麦穗盘链层判
"加速期"39.4 分，题材层 15 号/101 篇/加速比 0.59 判"衰退期"1.1 分）。
过气判据三条同时满足（`TOPIC_GUARD_AUTHORS=8` / `TOPIC_GUARD_POSTS=20` /
`TOPIC_GUARD_ACCEL=0.7`），命中后 `/decide` 把它写进 `blocks` 直接 skip ——
只降 heat 分不够：权重 0.07 的因子从 39.4 掉到 1.1 只拉低 2.7 分，
被 supply/bench 一顶照样过 62 分线。

**生成令牌的 action**：`/llm/generate` 的 `decision_token` 必须由
`/policy/check` 以 `action="generate"` 申请；用 `action="publish"` 申请的令牌
签名消息不同，服务端会返回 403「内容判定令牌缺失或无效」。

**发布授权签名消息**：`publish|action|card|machine|article_id|content_sha|verdict|ts|nonce`。
客户端用内嵌 Ed25519 公钥验签，并校验 `content_sha` 与本地标题+正文一致。

**最低版本**：服务端设置 `MIN_CLIENT_VERSION` 后，上述云端接口对旧客户端返回
`426`；客户端版本号唯一来源为 `core/version.py`。

**错误格式**：`{"detail": "人话原因"}`；`403` 表示卡密/机器码/内容红线拒绝。
