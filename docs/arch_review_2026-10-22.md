# 项目架构审查报告（2026-10-22）

审查对象：`D:\code\zidongfatieyanghao`（贴吧/知乎/微博 自动养号 + 网盘资源矩阵）。
方法：`tools/arch_audit.py`（AST 静态体检，可复跑）+ 人工核实每一条可疑结论。
原始数据见 `docs/arch_audit.md`。

---

## 0. 一句话结论

**业务闭环是通的、调度框架那层做得挺好；真正拖后腿的不是"没功能"，而是
"同一个判据写好几份 + 层与层之间互相伸手"。** 具体说：

- 规模：71 个模块 / 17,370 行，最大的 5 个类占了近 3,000 行（不致命，但已难改）。
- 依赖：**模块级没有真环**，但那是因为有 26 处"函数内 import"把环藏起来了 ——
  环还在，只是从"启动即炸"变成了"以后谁动谁知道"。
- 最该先修的是**判据漂移**（同一个"什么算可用盘链"写了 3 份）和
  **db 反向依赖 adapters**（最底层去够最上层）。两条都很小，却决定数字可不可信。

---

## 1. 体检数据（真实数字）

| 指标 | 数值 |
|---|---|
| 模块数 / 总行数 | 71 / 17,370 |
| 上帝文件 | `vendor.quark_transfer` 789、`app.adapters.zhihu` 686、`app.services.pan_bridge` 655、`app.services.strategist` 655、`app.adapters.tieba` 654 |
| adapters → services（越层） | **26 处**（base 2 / tieba 5 / weibo 7 / zhihu 12） |
| services → adapters（正常方向） | 4 处 |
| db → adapters（**反向**） | 1 处（`app/db/database.py:187`） |
| API 层直接写查询 | **20 处**（system 13 / views 5 / accounts 2） |
| 零引用定义 | 19 处 |
| Settings 字段 | 74 个，没人读的 0（`pan_*` 那几个是 `getattr` 动态读，属假阳性，已排除） |

---

## 2. 缺陷清单（按优先级）

### P0-1 判据没有单一来源：同一个"可用盘链"写了 3 份 ★最该修

证据：

- `app/services/pan_bridge.py:227` — `USABLE_STATUSES = ("done", "reused")`（唯一像样的常量）
- `app/api/system.py:127` — `PanLink.status.in_(("done", "reused"))`（页面计数又写一遍）
- `app/services/pan_health.py:73` — `by_status.get("done",0) + by_status.get("reused",0)`（自检又写一遍）

同类还有"存活帖"计数：`api/system.py:137`、`services/strategist.py:572`、`services/survival.py:173` 各写一份。

为什么是问题：以后只要新增一个状态（比如 `space_short` 清完空间也算可用），
改一处漏两处，**页面显示 750 条可用、自检却报警"一条都没转成"**，两边互相打脸，
而查错的人会以为是接口坏了。这正是项目纪律里"两处判据不许飘"的反例。

修法：状态口径集中到一个模块（`app/services/pan_status.py`：常量 + 计数函数），
三处改为调用它；`alive` 计数同理抽 `count_alive()`。
代价：小（改 3 个调用点 + 补断言）。

### P0-2 db 层反向依赖 adapters（且是为绕开循环）

证据：`app/db/database.py:187`

```python
# ★ 延迟导入:adapters 依赖 services,而 services 又依赖本模块 ——
#   放函数内避免模块级循环导入。
from app.adapters.zhihu import _web_url
```

迁移里要用知乎的 URL 规范化规则，于是最底层去够最上层。
连带后果：同一文件 214-225 行的"title 回填"因为不敢再引业务函数，把
`harvester._row_title` 的规则**用 SQL 抄了一遍**（`substr(snippet,1,64)`）——
规则从此有两份，其中一份还固化在迁移里。

修法：URL 规范化下沉到 `app/utils/urls.py`（或 `vendor/pan_urls.py`），
`adapters.zhihu` 与 `db.database` 都从那里取；顺手让迁移只依赖 utils。
代价：小（移动一个纯函数 + 改 2 处 import）。

### P1-1 adapters ↔ services 相互依赖（26 处靠函数内 import 藏环）

证据：`adapters/*` 里 26 处 `from app.services.{http,egress,credentials,browser}`；
反向 `services/{harvester,publisher,survival,warmer}` 4 处 `from app.adapters.base`。

为什么是问题：adapters 本该是"平台知识的终点"，services 是"业务编排"。
现在适配器要发请求/取凭据/开浏览器就得回头找 services，而这些（http、egress、
credentials、browser、proxy_bridge）其实是**横切基础设施**，不是业务。
结果就是谁都能 import 谁，新人看依赖图判断不出"改这个会不会影响那个"。

修法：抽出 `app/infra/` 层（放 http / egress / credentials / browser /
proxy_bridge / identity / ratelimit / circuit），依赖变成严格单向：

```
api → services → adapters → infra → (config, vendor)
db  → models / utils / config
```

`PlatformAdapter.ctx()` 已经是"取上下文唯一入口"的好契约，这次是把它
落到结构上：适配器只见 infra，不再见业务。
代价：中（机械移动 + 全量回归；要先把所有 import 点改干净，否则就是假接线）。

### P1-2 业务逻辑写在 API 层，调度器和告警复用不到

证据：`app/api/system.py` 13 处、`app/api/views.py` 5 处、`app/api/accounts.py` 2 处
直接 `db.query(...)`。例如 `dashboard()` 自己拼 10 个 count。

为什么是问题：这些口径只有 HTTP 这一条路能拿到。调度器想按"待转存 > N"报警、
`tools/doctor.py` 想体检，都只能各写一份 → 又是判据漂移。
（反例做得好的：`pan_health.tick()` 被 API 和调度器共用，同判据 —— 保持这个路子。）

修法：抽 `app/services/overview.py` 提供 `counts()` / `dashboard()`，
API 只做参数校验 + 调 service + 序列化。
代价：中。

### P2-1 上帝类：最大的 5 个类占了近 3,000 行

`QuarkTransfer` 705 行、`ZhihuAdapter` 580、`TiebaAdapter` 528、
`BaiduPanClient` 450、`Strategist` 307、`BrowserSession` 254。

修法（按性价比排序）：三个适配器先按职责拆 mixin
（`_collect` / `_publish` / `_warm` / `_probe`），vendor 两个网盘客户端保持"禁改"
（改动走上游同步），只把"解析响应"那一层抽出来。
代价：大，建议放在 P0/P1 做完、回归稳定之后。

### P2-2 19 处零引用定义：逐条判"接线 or 删除"

其中**最危险的一条**是并行副本：

- `app/services/pan_codes.py:67` `codes_for_links`（复数）与正在用的
  `code_for_link`（单数）并存 —— 取码规则两处，改一处就漂。

其余（`find_share_anywhere` / `find_share_by_url` / `free_bytes` /
`current_rpm` / `pairwise_min_distance` / `persona_for` / `reset_db` /
`reset_circuit` / `pan_peek` / `list_accounts` 等）属于"写好了没接上"：
要么接进 smoke/doctor（当运维入口用），要么删掉。**留着不动是最差选项** ——
它们会在某次重构里被当成"已有能力"误用。

代价：小，但每条都要先确认是不是有意的运维/测试入口。

### P2-3 工具脚本体量

`tools/doctor.py:36 main` 357 行、`tools/login_capture.py` 643 行。
建议改成命令分派（`doctor.py <子命令>`），每个检查项一个函数。
代价：小。

---

## 3. 目标分层（改完之后）

```
┌─────────────────────────────────────────────┐
│ api        FastAPI 路由：校验 + 调 service + 序列化   │
├─────────────────────────────────────────────┤
│ services   业务编排：harvester / publisher / warmer / │
│            strategist / survival / pan_* / overview  │
├─────────────────────────────────────────────┤
│ adapters   平台知识：tieba / zhihu / weibo（只谈平台）│
├─────────────────────────────────────────────┤
│ infra      横切：http / egress / credentials /        │
│            browser / proxy_bridge / ratelimit        │
├─────────────────────────────────────────────┤
│ db          models / session / 迁移（只依赖 utils）    │
├─────────────────────────────────────────────┤
│ utils / config / vendor（vendor 禁改）                │
└─────────────────────────────────────────────┘
```

配一条可自动化的护栏：`tools/arch_audit.py` 的"越层调用"部分加进冒烟，
出现新的越层 import 直接判红 —— 否则这次理清了，下次又会长回去。

---

## 4. 分阶段路线

| 阶段 | 内容 | 产出可验证的点 |
|---|---|---|
| **M1（建议先做）** | P0-1 判据归一 + P0-2 URL 规则下沉 | 页面/自检/转存三处数字同源；`db` 不再 import `adapters` |
| **M2** | P1-1 抽 `app/infra/`（依赖单向化） | 越层 import 归零；`arch_audit` 加进冒烟当护栏 |
| **M3** | P1-2 业务下移到 `services/overview.py` | API 层 20 处直接查询 → 0；调度器能复用总览口径 |
| **M4** | P2-2 零引用清理（接线 or 删除） | 19 处归零，无并行副本 |
| **M5** | P2-1 上帝类拆分（适配器先拆） | 单类 ≤ 300 行；冒烟全绿 |

每一阶段结束都要：**全量冒烟 exit=0 + `arch_audit` 的数字必须变好**（不是"改完就算"）。

---

## 5. 值得保留、别动的部分

- **调度器的 `register()` 集中包装**（`app/services/scheduler.py:512`）：
  崩溃→`job_fail` 告警、成功→消警、`finally`→落心跳、cron 加 jitter 打散机器特征。
  这是全项目最像"框架"的一块，新作业只要挂进 `JOBS`/`_HANDLERS` 就自动享有这些能力。
- **`PlatformAdapter.ctx()` 唯一入口**的契约（不许硬编码 UA / 不带代理）。
- **`pan_health.tick()` 被 API 与调度共用**（同判据，不漂移）。
- **vendor 禁改 + `tools/_extract_vendor.py` 抽取**（不手抄上游）。
- **发布前二次验活 + 内容体检**（`pan_bridge.verify`）——防"货不对版"的那道门。

---

## 6. 执行进度（同夜 02:00-02:40 夜间自主轮次补记）

| 阶段 | 内容 | 结果 |
|---|---|---|
| **M1** | P0-1 判据归一 + P0-2 URL 规则下沉 | ✅ 完成。状态字面量只在 `pan_status.py`；`alive_pair` 只有一份；URL 归一在 `app/urls.py`，`db` 不再 import `adapters` |
| **M2** | 抽 `app/infra/` + 护栏 | ✅ 完成。越层 import **0**、循环 **0**；`arch_audit.crossings()` 抽成函数并接进冒烟（含反验：非法边必被判、合法边不误判） |
| **M3** | API 层聚合口径下移 | ✅ 完成。`platform_rows()` 下沉到 `services/overview.py`；**口径做了细分**：只禁 `func.count(` / `.count()`（会漂移的聚合与判断），列表分页接口留在 API 层是刻意的（读一页+序列化，没人要复用）。不为了把"20→0"这个数字做下去而乱搬代码 |
| **M4** | 零引用清理 | ✅ 19 → 13（修了体检不扫 `tests/` 的盲区）→ 9（修了装饰器注册的假红）→ **0**。删 7 处、接线 1 处（跨盘复用）、顺手补 `bridge()` 的 cookie 门 |
| **M5** | 上帝类拆分 | ⏸ 未做（性价比低、风险高，留给下一个夜班） |

### 这一轮的真实数字

- 冒烟 **576 项**，连跑两次 `exit=0`
- 体检：越层 0 / 循环 0 / 零引用 0 / Settings 假配置 0

### 顺手修掉的两个真缺陷（不在原清单里）

1. **`bridge()` 缺 cookie 门**：批量路径 `bridge_pending` 按 `cookie_ready` 过滤盘型，但单条
   `bridge()` 没有 —— 未配 cookie 会走到 `_transfer_*` 返回"未配置 xxx"，被记成 `failed`
   并吃掉一次重试；试满 `pan_retry_max` 后链被判死，等用户真配上 cookie 时它已不在队列里
   （第 ㉗ 条：配置缺失不是业务失败）。门放在 `_reuse` **之后**：判重/复用是只读的，
   没配 cookie 时"我盘里到底有没有"照样能答（和配额门同一条道理）。
2. **知乎 `page` 动作打错 id 形状**（遗留待办⑥）：`pick_thread_ids` 的通用池里回答与专栏
   并存，`_page` 打 `api/v4/answers/{id}/comments`，专栏 id 上去必 404 ⇒ 每轮白丢一个动作。
   修法=按 **URL 路径段**（不是 id 长度 —— 19 位雪花 id 两边都有，第 ㊱ 条）收窄；
   形态要求由适配器 `PAGE_TARGET_PATH` 给，平台知识不写进 Warmer；没有合形态素材时
   **不排** page（不排必失败的动作）。
