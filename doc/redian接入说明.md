# 怎么接入 redian（监控项目）

**结论：零改造。** 不碰 redian 一行代码、不加接口、不改配置 —— 直接**只读它的 SQLite**。
redian 写入后，本系统下一次查询就能看到，天然是"实时"的。

---

## 一、数据流

```
redian（你的监控项目，正在跑）
  ├─ 公众号监听 21+ 对标号 → wechat_articles（标题/正文/阅读/趋势）
  ├─ 网盘链接识别 + 转存 → wechat_pan_links + wechat_articles.my_pan_urls
  └─ 需求侧采集 → xianyu_items / xunlei_group_shares / hot_source_items
                          │
                          │  file:...?mode=ro   （只读，不写、不加锁）
                          ▼
本系统 sources/redian_source.py
  ├─ list_candidates()   挑"已换链"的文章 → 洗稿候选
  ├─ title_repost_map()  同一标题被几个对标号发过 → 供给侧验证强度
  ├─ resource_map()      同一网盘资源被几篇文章引用 → 资源热度
  ├─ counts()            已换链 / 待转存 / 合计
  ├─ health()            接上了没有 / 数据新不新（新）
  └─ sources/demand.py   三张需求表 → 关键词需求信号
```

一条数据库连接，两个项目，**单向只读**。

## 二、为什么用文件而不是 HTTP API

redian 自己是有 Web API 的（`app/api/`），但那是给它的前端用的，要登录、要 token、有会话。
本系统选文件级读取，理由：

| 维度 | 只读 SQLite（现在） | 调 redian 的 HTTP API |
|---|---|---|
| 需要改 redian | 否 | 可能需要加专用接口 + 鉴权 |
| 实时性 | 写入即可见 | 写入即可见（一样） |
| 鉴权 | 无 | 要维护用户/token/过期 |
| 失败面 | 文件不在 / 被锁 | 网络、登录态、接口变更、限流 |
| 对 redian 的影响 | `mode=ro`，不加写锁、不修改任何数据 | 占它的请求配额 |
| 跨机器 | 不行（需要文件） | 可以 |

两个项目在同一台机器、同一块盘上，文件读取是**最短路径**。等以后 redian 要跑在别的机器/容器里，
再换 HTTP 也不迟（见第八节）。

## 三、配置

默认路径已经能跑，不用配：

```python
# config/settings.py
REDIAN_ROOT = D:\code\redian
REDIAN_DB   = D:\code\redian\data\platform.db      # ← 就是它在读
```

要改就在 `.env` 里覆盖任意一个：

```ini
REDIAN_ROOT=D:\code\redian
REDIAN_DB=D:\code\redian\data\platform.db   # 直接指定文件，优先级最高
REDIAN_USER_ID=1                            # 多租户场景下按用户过滤（目前未参与查询）
```

顺带：如果 redian 的 `.env` 里有 `DEEPSEEK_API_KEY` / 网盘凭证，本系统会**自动复用**
（`settings._get` 的查找顺序：环境变量 → 本项目 `.env` → redian `.env`），少配一遍。

## 四、真实数据（2026-10-18 17:30 实测）

```
库文件    D:\code\redian\data\platform.db   47.8 MB   16 分钟前改动
文章      合计 2158 篇 · 近 7 天 535 篇 · 今天 30 篇
最新一篇  2026-10-18 14:04（3.5 小时前）
换链      近 7 天已换 146 篇 · 待转存 389 篇
供给侧    237 个对标号 · 1074 个不同网盘资源
需求信号  闲鱼 4203 条（10 分钟前）· 迅雷 4655 条（6 分钟前）· B站 1102 条（1 小时前）
```

这说明三件事：**接上了、数据是活的、可吃的量够**（近 7 天 146 篇已换链）。

## 五、字段映射（redian 的哪个字段被用来干什么）

| redian 字段 | 本系统用途 |
|---|---|
| `wechat_articles.id` | 候选 `article_id`；写进本项目的 `rewrite_tasks` 做去重锚点 |
| `title` / `content` | 洗稿源；`norm_title()` 归一后判断"是不是同一个资源" |
| `url` | 抓原文（抓不到时降级用 redian 存的 `content` 摘要） |
| `author` | 对标号名，用于供给侧的"多少个不同号发过" |
| `benchmark_id` | 对标号 id，比 `author` 更稳的身份标识 |
| `read_num` / `trend_flag` / `quality` | 需求因子打分（热度、苗头/爆、质量） |
| `pan_urls` | 识别资源身份（`resource_key()` 取 share id） |
| `my_pan_urls` | **是否已换链** —— 候选池的第一道门槛；也是换链结果的回填来源 |
| `created_at` | 时间窗口（近 N 天）。★ 本地时间，详见第七节 |
| `pushed_at` | 是否已被推送过 |
| `wechat_pan_links.pan_url` | 资源被多少篇文章引用（供给侧强度） |
| `xianyu_items` / `xunlei_group_shares` / `hot_source_items` | 需求侧关键词池（4-gram + idf 加权） |

## 六、只读是怎么保证的

```python
uri = f"file:{p.as_posix()}?mode=ro"
sqlite3.connect(uri, uri=True)
```

- `mode=ro`：SQLite 层面拒绝任何写操作，不是靠"我们小心点"；
- 不建表、不建索引、不 VACUUM、不 checkpoint —— 不会和 redian 争写锁；
- redian 用的是 **WAL** 模式（`platform.db-wal` 存在），只读连接能从 WAL 读到最新已提交数据，
  实测只读连接与普通连接的 `COUNT(*)` / `MAX(created_at)` **完全一致**；
- 唯一的耦合是**表结构**。redian 改字段名会让我们读到空值 —— 所以有 `health()` 体检，
  以及候选查询里的 `COALESCE` 兜底。

## 七、一个容易踩的坑：时间口径

redian 写库用的是 `datetime.now()`（**本地时间**），而 SQLite 的 `datetime('now')` 返回 **UTC**。
两者差 8 小时。写 `created_at >= datetime('now', '-7 days')` 的实际效果是"7 天 8 小时"窗口，
每天 0:00-8:00 的"今天"统计还会整段错位。

本项目统一用 `core/timeutil.local_cutoff()`（Python 侧算本地边界再传参），全项目已无
`datetime('now')` 参与跨库比较。

## 八、如果以后 redian 搬到别的机器

现在换只需要改一个文件：新增一个 provider，实现同样的 4 个函数
（`list_candidates` / `counts` / `title_repost_map` / `resource_map`），内部改成 HTTP 调用。
上层 pipeline 不用动 —— 因为它只依赖这层返回的 `Candidate` 数据结构。

不建议现在就做：多一层网络就多一层失败面，而你在同一台机器上跑得好好的。

## 九、体检与排障

```bash
python main.py source              # CLI
python main.py source --days 30 --json
```

网页：首页「数据源（redian）」卡片；接口 `GET /api/source/health?days=7`。

| 现象 | 原因 | 处理 |
|---|---|---|
| `找不到 redian 数据库` | 路径不对 | 改 `.env` 的 `REDIAN_DB` |
| `打不开数据库: unable to open` | 权限 / 文件被独占 | 确认 redian 不是以独占方式打开；重试 |
| `最新一篇是 X 天前` | 监听任务停了 | 去 redian 看公众号监听任务 |
| `有 N 篇新文章但一篇都没换链` | redian 的转存没跑 | 先跑 redian 的转存，否则本项目候选池必然为空 |
| `三个需求源都超过 6 小时没更新` | 采集任务停了 | 需求信号会失真，决策权重不可信 |
| 首页候选 0 但 redian 里文章很多 | 全都洗过了 | 看「只看当前号」是否开着；换号或放宽 `--days` |

## 十、明天接号的完整流程

```bash
# 1. 批量导入（每行 名字,appid,secret[,作者]）
python main.py account --import accounts.txt

# 2. 逐号体检：取 token + 读草稿箱，看哪些号能用、哪些卡在 IP 白名单
python main.py onboard

# 3. 卡在 IP 白名单的号：查本机出口 IP，填进每个号的后台
python main.py ip

# 4. 再体检一次，全绿之后试投
python main.py push 12 --account 1 --test        # 标题带【测试勿发】，不写库
python main.py push 12 --account 2 --test

# 5. 去后台确认草稿出现后删掉；确认无误再走正常投放（去掉 --test）
python main.py push 12 --account 1
```

`--test` 的两个保护：标题加 `【测试勿发】`（后台一眼能认出）、**成功后不写库**
（不会把这篇标成"已发过"，也就不会污染后续的配额与去重判断）。
