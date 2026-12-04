# vendor/ — 从 redian 搬运的可复用模块

来源项目：`D:\code\redian`（多租户热点监测 + 网盘资源变现平台）

---

## 1. 使用纪律（三条，别违反）

1. **本目录只做"去耦"，不写业务。** 业务逻辑一律写进 `app/services/`。
   vendor 里的代码保持"能被独立 import、能被上游覆盖"的状态。
2. **上游修 bug 时，重新跑抽取脚本覆盖，不要手抄修复。**
   ```
   python tools/_extract_vendor.py
   git diff vendor/     # 差异应该只出现在我们主动改的那几行
   ```
   手抄会丢失上游后续所有改动，而且 diff 会变得没法看。
3. **vendor 不允许 import `app.*` 或 `config.*`。**
   抽取脚本末尾会做残留检查，有残留直接退出码 2。

---

## 2. 模块清单

| 文件 | 来源（redian 路径） | 行数 | 改动级别 | 说明 |
|---|---|---|---|---|
| `_compat.py` | 本仓新建 | — | **新建** | 去耦垫片：`get_logger` / `run_async` 的替身 |
| `pan_urls.py` | `wechat/_text.py:157` + `baidupan_transfer.py:72/84` + `quark_transfer.py:50` | 90 | **重组** | 盘链提取单一事实源 + 新增 `kind_of()` |
| `tieba_search.py` | `app/services/tieba_search.py` | 188 | 轻改 | 贴吧纯协议搜索（匿名，12s/轮） |
| `tieba_metrics.py` | `app/services/tieba_metrics.py` | 122 | 轻改 | 取首楼全文 + 点赞数（盘链只在全文里） |
| `weibo_search.py` | `app/services/weibo_search.py` | ~170 | **中改** | 微博纯协议搜索（新增抽链） |
| `zhihu_search.py` | `cross_accounts.py:204` `_search_zhihu` | 175 | **重抽** | 知乎纯协议搜索（从 858 行的 cross_accounts 里单独抽出） |
| `quark_transfer.py` | `app/services/quark_transfer.py` | 776 | 逐字 | 夸克转存 + 二次分享 |
| `baidupan_transfer.py` | `app/services/baidupan_transfer.py` | 385 | 微改 | 百度转存 + 提取码解析 |
| `xunlei_transfer.py` | `app/services/xunlei_transfer.py` | ~1250 | **中改** | 迅雷转存 + 分享（凭据/续期/captcha/settings 四点改挂钩，见下） |
| `llm_client.py` | `app/services/llm_client.py:166/217` | 180 | **重改** | AI 仿写（prompt 全部重写） |

---

## 3. 逐模块改动点

### `_compat.py`（新建）
替换 redian 的 `app.utils.get_logger` 与 `app.utils.asyncrun.run_async`。

★ `run_async` 保留上游的**关键语义**：**超时要抛，不要静默返回 None**。
静默 None 会让"接口超时"被上层读成"没有数据"——这是假阴性，redian 栽过。
实现上放在独立线程跑 `asyncio.run`，避免"已在事件循环中"的报错。

另外两个本仓自建的小工具（**不是**上游 API）：
- `aiotieba_proxy(url)`：`aiotieba.Client(proxy=…)` 的参数构造，空串 → `False`。
- `get_logger` 的 `vendor.` 前缀规则：只给 vendor 模块加，
  `app.*` / `tools.*` / `tests.*` 复用本工厂时不加（否则日志会出现 `vendor.app.xxx`）。

### `pan_urls.py`（重组）
- 上游函数叫 `_extract_pan_urls`（私有命名），本项目它是跨模块公共入口，去掉下划线。
  调用点已同步（见 `tieba_search.py`）。
- 上游在 `wechat/_text.py` 里 import 两个 transfer 模块 —— 本项目反过来，
  把两个 extract 汇聚到本文件，**避免循环导入**。
- **新增 `kind_of()`**：按域名判盘型（上游 `pan_discovery._kind_of` 是私有函数）。
- **新增 `extract_pan_urls_deep()`**：抽链 + 兜底 unquote 再抽一次。

### `tieba_search.py`（轻改）
只改了 import 和一个 settings 依赖：
```python
# 原:从 config.settings 读 tieba_detail_limit
# 现:直接用模块常量 DEFAULT_DETAIL_LIMIT,由调用方按需传入
```
★ 逻辑一行没动，包括那条**纪律**：接口报错一律抛 `TiebaSearchError`，
**绝不返回空列表** —— 否则"贴吧今天挂了"会被读成"今天没人发资源"。

新增可选 `proxy_url`（★ 本项目专有，上游没有）：透传给
`aiotieba.Client(proxy=…)` 与 `fetch_posts_detail`。不传 = `False`（aiotieba 默认），
**上游调用行为完全不变**。用途是"一号一 IP"——见 `app/services/egress.py`。

### `tieba_metrics.py`（轻改）
只改 import。保留关键实现：`contents`（不是 `content`！）才是首楼全文的富文本片段。
同样加了可选 `proxy_url`（同上）。

### `weibo_search.py`（中改）
1. **登录态改成参数传入**：删掉上游 `_cookie(session, user_id, settings)`（依赖
   `config.settings` + `cookie_store` 加密库）。本项目凭据由 `AccountHub` 统一管理，
   这里只吃一个 `cookie` 字符串，**不碰存储**。
2. ★ **`pan_link` 上游恒为空串**。原因：上游是给"找网盘推广号"用的，关心**谁在发**；
   本项目关心**发了什么**。所以补上 `extract_pan_urls_deep`，并额外带出
   `pan_links` 全量 + `metrics`（转发/评论/点赞）+ 真实 `url`。
3. 沿用上游的三态错误分类：`login_expired` / `risk` / `network`。
   ★ 别让"文案措辞"决定告警说什么——上游就是被一条含糊措辞的错误文案引向了错的修法。
4. ★ 新增可选 `ua` / `proxies`。带登录态的请求必须与该号的指纹、出口同源
   （见 `app/services/egress.py` 的 `RequestContext`）。不传即退回上游默认行为。

### `zhihu_search.py`（重抽）
从 858 行的 `cross_accounts.py` 里单独抽出 `_search_zhihu`（204–253 行）。
1. **返回内容 url，不返回作者主页**：上游 `url` 是 `zhihu.com/people/<token>`（找号用），
   本项目要内容本体（`obj.url`），作者 token 挪到 `uid`。
2. **补抽盘链**（上游只从 snippet 抽一次，本项目用 deep 版 + 带出 `pan_links`）。
3. **登录态改成参数传入**，不依赖 `config.settings`。
4. 新增 `platform` 字段（固定 `"zhihu"`），三平台记录进同一张表时用它区分。
5. metrics 沿用上游口径：**缺失的键不放进去**（填 0 会被读成"真的没人看"）。
6. ★ 新增可选 `ua` / `proxies`（同 `weibo_search`）。

### `quark_transfer.py` / `baidupan_transfer.py`
`quark_transfer.py` **逐字复制**，只改了一行 import。
`baidupan_transfer.py` 改了一行 import，**并补了 `logger` 定义**——
上游原文件用了 `logger` 却没有 import 它（上游的小疏漏，直接搬过来会 `NameError`）。

### `xunlei_transfer.py`（中改，2026-10-25 抽取）
上游是 1285 行的完整实现（签名=MD5 盐值纯函数，移植自 ctwj/urldb 的 Go 版）。
**协议核心逐字保留**，只有四个点从"直接读写 redian 自家存储"改成**挂钩**
（`wire(load=, save=, renew_captcha=, settings_getter=)`，宿主启动时注入；
不注入 = 读凭据恒空，等于"没配凭据"，不会半死不活）：

| 挂钩 | 上游行为 | 本项目实现 |
|---|---|---|
| `load(cookie_key)` | 查 cookie_store（User 表 + 加密 JSON） | `pan_accounts` 池行（按 `xunlei#<row_id>` 寻址）+ `.env` 兜底 |
| `save(patch, cookie_key)` | 写回 cookie_store | 写回池行（**refresh_token 轮换必须写回**，否则 12h 后全挂） |
| `renew_captcha(cookie_key)` | `xunlei_captcha.refresh`（浏览器铸 captcha） | 未接（captcha 靠扫码那份 + 自取兜底） |
| `settings_getter()` | `config.settings` 直读 | 我们的 Settings 垫片（`xunlei_transfer_parent*` 两个落点字段） |

★ `_credentials` 里的**自洽闸门逐字保留**（库里的 `sub` 与 JWT `sub` 不一致 ⇒ 拒用）——
那是"全程不报错地用了别人的身份"的实测教训。
★ `_cookie_key` 约定：池行 = `xunlei#<row.id>`（行删了就没了），`.env` = `xunlei#env`。
★ 落点目录：走 `pan_xunlei_transfer_parent(_id)` 设置（默认空 = 落根目录）。

### `llm_client.py`（重改）
请求编排沿用，但 **prompt 全部重写**：
- 上游是公众号场景，还带"文末引导回复关键词"那套微信 SEO 规则 —— 本项目不适用。
- 改为三平台场景：`platform` 参数驱动差异化约束（贴吧口语短句 / 知乎结构化 / 微博带话题）。
- 新增 **6 种人格预设**（`PERSONAS`）。人格不是文风偏好，是**反识别手段**：
  同号长期同一风格会被平台打标。
- 去掉 `wechat_seo` 分支与 `_record_usage`（后者写 redian 的用量表）。

---

## 4. 上游同步策略

| 情况 | 动作 |
|---|---|
| redian 修了 vendor 里某个模块的 bug | 重跑 `tools/_extract_vendor.py`，diff 确认差异只在已知改动行，然后把我们手写的补丁重新打上 |
| redian 新增了能力（如新盘型） | 评估后决定是否抽；**本项目盘型只做三家**（百度/夸克/迅雷），不跟随扩展 |
| 上游重构导致抽取脚本未命中 | 脚本会打印 `[warn] 未命中`，需人工看差异后更新规则 |

⚠️ **手写的四个文件不在自动抽取范围内**（`pan_urls.py` / `zhihu_search.py` /
`llm_client.py` / `_compat.py`，以及 `weibo_search.py` 的手改部分）。
上游变更时这些需要人工比对。

---

## 5. 验证

```bash
python tools/probe_collect.py --platform tieba --keyword "考研资料 网盘"
```

贴吧采集**匿名可用**，不需要任何凭据，是唯一能立刻验证的链路。
知乎/微博需要 cookie，转存需要网盘 cookie —— 那几步留到 M1/M2。
