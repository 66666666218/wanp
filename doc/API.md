# gzhzdfw API 文档

> 基址：`http://<API_HOST>:<API_PORT>/api`（默认 `127.0.0.1:8787`）
> 交互式文档（自动生成，字段最全）：`/api/docs`
>
> **鉴权**：`.env` 里 `API_TOKEN` 为空时本机免登录；设置后所有 `/api` 请求必须带
> `Authorization: Bearer <token>`。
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
| 养号状态 | GET | `/nurture` | 到期判断 + 历史 |
| 生成养号稿 | POST | `/nurture` | 后台任务 |
| 账号列表 | GET | `/accounts` | 官方 API 账号 |
| 新增账号 | POST | `/accounts` | AppID/AppSecret |
| 修改账号 | POST | `/accounts/{aid}` | 留空的 secret 不改 |
| 删除账号 | DELETE | `/accounts/{aid}` | |
| 设默认账号 | POST | `/accounts/{aid}/default` | |
| 探测账号 | GET | `/accounts/probe` | 只读验证凭证 |
| 任务列表 | GET | `/jobs` | 后台任务状态 |
| 任务详情 | GET | `/jobs/{job_id}` | 进度与结果 |

---

## 关键接口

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
- **只建草稿，绝不群发。**

### POST `/tasks/push-all` — 批量投草稿

```json
{"only_safe": true, "account_id": null}
```

- 每篇自动挑"合规 clean + 原创度最高 + 图最多"的一版；有 `picked` 版本时优先投选定版。
- **自动跳过内容红线标题**（源标题或成稿新标题命中影视/短剧/文档搬运都算）。
- 返回 `{"job_id": "...", "total": 26}`，进度查 `/api/jobs/{job_id}`。
- `only_safe=false` 时也会投 `review` 版本（不建议）。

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

---

## 约定与安全边界

1. **只建草稿**：全项目没有 `freepublish` / `masssend` 调用；`WX_ALLOW_FREEPUBLISH` 默认 0。
2. **链接审计在路由之前**：无论官方 API 还是 mp 后台，标题+摘要+正文出现非我方网盘链一律拒绝投放。
3. **账号不许退回默认**：指定了 `account_id` 而该号没有凭证/登录态时直接报错，不会投到别的号。
4. **防重复投**：按 `rewrite_tasks.pushed_accounts` 判断；`push-all` 也会跳过已投号。
5. **重任务异步**：`/rewrite`、`/decisions/apply`、`/nurture`、`/tasks/push-all` 返回 `job_id`，
   轮询 `/jobs/{id}` 获取进度。
