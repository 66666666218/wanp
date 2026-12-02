# mp 后台接口备忘（查阅型，不必每次注入）

> 从 `.workbuddy/memory/MEMORY.md` 拆出。这里放"接口长什么样、怎么重抓"，MEMORY.md 只留决策与铁律。

## 模块分工
- `publishers/mp_session.py` —— 扫码登录全流程 + Fernet 加密存储（`MP_ENC_KEY`）+ 登录态探测 +
  cookie 导入（`main.py mpimport`）+ 保活（`mpkeepalive`）。每步失败带原始响应片段和下一步提示。
- `publishers/mp_draft.py` —— `operate_appmsg` 建草稿（三套字段方案逐个试）、查草稿箱、删、传图。
  失败留档 `logs/mp_debug_*.txt`。
- `publishers/mp_store.py` + `core/db.py` 的 `mp_accounts` 表（登录态）；`accounts` 表存官方 API 凭证。
- CLI：`mplogin`（扫码，`--fast` 纯 HTTP）/ `mpls [--probe]` / `mpimport` / `mpkeepalive` / `mpprobe` /
  `mpdraft <html>` / `mpdel`。测试 `tests/test_mp_session.py` + `test_mp_draft.py` 全离线。

## 🔴 导入 cookie ≠ 一定能建草稿（必须验证编辑器）
- **读**走 `appmsg?t=media/list`，**写**走 `operate_appmsg?sub=create`，两者的会话校验不同。
- 实测号C（`mpimport` 导入）：`probe` 读列表 ✅ 有效；编辑器页 `appmsg_edit_v2` 返回
  **"请重新登录"**（15KB 登录页，而扫码号是 218KB 编辑器页）；建草稿 `ret=200003 invalid session`。
- 所以 `mp_session.probe()` 只证"能读"，`can_edit()` 才证"能写"：
  - `mpls --probe` / `mpprobe` 现在输出 **读有效 · 写可用/不可用**；
  - `mpimport` 会调 `can_edit()`，只读 cookie 落库时 `note='cookie(只读)'` 并明确提示。
- 修法：`mplogin --account N` 用**该号管理员/有图文编辑权限的运营者**扫码；或从**该号自己的**
  浏览器登录态重新导出完整 cookie。只读 cookie 无法通过改代码"提权"，是服务端会话/权限限制。
- 反例：号C 的 cookie 比扫码号多出 30 个分析类 cookie、少一个 `uuid`；实测"完整/精简/补 uuid"
  三种组合全部 200003 ⇒ 不是缺某个 cookie，是编辑器会话本身不被接受。

## 扫码登录硬事实
- `bizlogin?action=startlogin` **必须 POST 表单**（`login_type=3` + `sessionid=毫秒`）。
- uuid 在响应 JSON 里。
- 二维码 `scanloginqrcode?action=getqrcode&random=毫秒`（**不带 uuid**）。
- **轮询走 WebSocket 不走 XHR**（实测 42s 零请求）→ 最终用 Playwright 方案。
  选择器 `img.login__type__container__scan__qrcode`，`device_scale_factor=3`。
- **token 最可靠来源** = 登录响应 `redirect_url` 里的 `token=`（`token_from_redirect()`）。
- Playwright 用 `.status` 不是 `.status_code`；`headless=False` 才能让用户看到二维码窗口。

## 建草稿（2026-10-21 彻底打通，端到端实测通过）
```
POST /cgi-bin/operate_appmsg?t=ajax-response&sub=create&type=77&token=..&lang=zh_CN
```
- 🔴 **必须 multipart/form-data** —— 之前三套 urlencoded 方案返回 200040/200002，
  不是字段错，是**服务端一个字段都收不到**。
- 字段 127 个，见 `publishers/mp_create_fields.py`（自动生成，勿手改）；每次只换 10 个：
  `token / random / AppMsgId / title0 / author0 / digest0 / content0 / compose_info0 /
  copyright_img_list0 / req`。
- ★ 两个派生字段必须清空，否则带上上一篇的旧文本旧图。
- `type=77` 才是草稿（`type=10` 列表返回 0 条）。
- 列表：`/cgi-bin/appmsg?type=77&action=list&begin=0&count=N&f=json`（旧的 `t=media/list` 会返 HTML）。
- 删除：`operate_appmsg?sub=del&t=ajax-response` + `AppMsgId`。
- `create_draft` 先走 http（1-2 秒），失败自动切浏览器（约 20 秒）。
- ★ **浏览器兜底不认 `cover_url`**（2026-10-27 实盘事故）：`create_draft_browser` 只填标题/正文，
  所以 HTTP 失败一次，草稿就会「建成功但没有封面」。现在 `create_draft` 在两条路线成功后都会
  复查 `cdn_235_1_url`（`_draft_cover_state`），为空就用同一张封面 `sub=update` 回写；
  仍为空才借同号已有封面。实测修复草稿 `100000163` / `100000147`。

## 接口再变时怎么重抓（方法论）
`tools/probe_editor.py`（看页面结构）→ `tools/probe_editable.py`（区分两个编辑器）→
`tools/capture_save.py --go`（点保存抓包）→ `tools/gen_create_fields.py`（生成模板）→
`tools/try_replay.py`（纯 HTTP 复现）→ `tools/verify_draft.py`（浏览器核对标题/正文/配图）。

## 🔴 两个 ProseMirror 都没有 id 且 class 相同
`querySelector('.ProseMirror')` 永远拿到**标题**那个 → 整篇正文灌进标题框，界面只报
"标题长度不能超过64字"，极难排查。
- 标题 = `.title-editor__input .ProseMirror`
- 正文 = `.rich_media_content .ProseMirror`
- 标题必须用 `keyboard.insert_text` 真实输入；`textarea#title` 只是隐藏镜像，改它会被覆盖。

## 草稿封面回填（2026-10-26 打通）
- **查封面**：`GET /cgi-bin/appmsg?type=77&action=list&begin=0&count=50&f=json`
  返回 `app_msg_info.item[].img_url`（空串 = 没封面）和 `multi_item[].cdn_1_1_url`。
  ⚠️ 单页最多 50 条，必须用 `begin` 翻页，否则第 51 篇以后永远查不到。
- **取草稿原文**：`POST /cgi-bin/operate_appmsg?t=ajax-response&sub=edit&type=77`
  （form: `AppMsgId=<id>`），返回 `AppMsgItemList[0]` 的
  `Title/Content/Digest/Author/ImgURL`。库里没有对应成稿记录时用它取原文。
- **更新已有草稿**：`POST /cgi-bin/operate_appmsg?t=ajax-response&sub=update&type=77`
  （multipart，form 里 `AppMsgId=<id>` + 其余 126 个字段同 create）。
  `sub=create` 即使带 AppMsgId 也会**新建一篇**，别用错。
- 正文图直接当封面可能返回 `ret=420001`；换一张 `mmbiz.qlogo.cn` 的借来封面即可。
- HTML 首图 URL 里的 `&amp;` 必须反转义成 `&`，否则 `ret=0` 但封面仍为空。
- CLI：`python main.py cover-fix [--account N] [--dry-run]`（只改草稿，不发布）。

## 已发表文章的互动数据（2026-11-23 打通，只有 SSR 页面，没有 JSON 接口）

**结论：点赞 / 在看 / 分享 / 留言这四项，微信后台只提供 HTML 页面，没有 JSON 接口。**

| 接口 | 形态 | 能拿到 |
|---|---|---|
| `/misc/appmsganalysis?action=get_article_list` | JSON | 阅读数 `total_read_uv`（按渠道各一条），**没有互动数** |
| `/misc/appmsganalysis?action=detailpage&msgid=<id>_<idx>&publish_date=YYYY-MM-DD&type=int&pageVersion=1` | **SSR HTML**（实测约 125KB） | 互动数 + 单篇每日阅读序列 |

`detailpage` 的数据埋在 `window.wx.cgiData` 里。这是一个 **JS 对象字面量**（key 不带引号，
整体不是合法 JSON），但**每个值都是严格 JSON**，所以按 `名字:` 定位 + 括号配平后
单独 `json.loads` 即可（实现见 `publishers/mp_stats._json_block_after`）：

```js
window.wx.cgiData = {
  articleData:        { "title":"…", "article_data_new": {
                          "like_cnt":1, "zaikan_cnt":0, "comment_cnt":0,
                          "share_uv":8, "read_uv":105, "collection_uv":3,
                          "follow_after_read_uv":2, "praise_money":0,
                          "avg_article_read_time":38, "finished_read_pv_ratio":0.733 } },
  articleSummaryData: { "list": [ {"ref_date":"2026-10-23","scene":9999,
                                   "read_user":20,"share_user":4}, … ] },
  detailData:         { "ages":[…], "genders":[…], "regions":[…] },
}
```

要点：

- **`scene=9999` 是"全部渠道"汇总行**，和各来源行（0/1/2/5/6/7）**重复计数**。
  求每日总量时只能取 9999，否则会翻倍。
- `articleSummaryData.list` 是**单篇的每日序列**，一次请求就得到完整衰减曲线，
  不用按天反复采样——这是目前唯一能低成本拿到"文章第 N 天还有多少阅读"的途径。
  2026-11-23 起这份序列经 `aggregate_daily()` 压缩后**落库到 `read_snapshots.daily_reads`**
  （JSON 列），`stats --report` 用 `decay_profile()` 聚合出「发布后第 N 天中位阅读」的分布。
- `article_data_new.read_uv` 与列表接口的 `total_read_uv` **口径不同**
  （前者单篇详情口径，后者各渠道 UV 之和），两套数各自存，不要互相覆盖。
- 这个接口比列表接口重得多，且**有频控**：逐篇 2 秒间隔是实测安全值，
  命中 `200013` 必须立刻停（`fetch_article_interactions` 已内置）。
- 微信改版兜底：字段解析不出来时用 `python main.py stats --probe` 存原始 HTML 再改解析器；
  历史数据有 `interaction_raw` 可离线回填。

### 自动补采的调度口径（2026-11-23 接入 cron）

- 入口：`mp_stats.maybe_interactions(days, limit, min_interval, max_age_h)`
- cron 位置：`main.py` `cmd_auto`，**紧跟 `maybe_import` 之后**（先拿阅读列表，再按列表挑篇目拉互动）
- 频率：距 `last_interactions` 不足 `max_age_h`（默认 20h）直接返回 `None`，一次请求都不打
- 时间窗口：只看 `ref_date >= today - MP_INTERACTIONS_DAYS`（默认 3 天），
  因为峰值在发布后第 2 天，全量拉必触发频控
- 去重：`read_snapshots.like_cnt IS NOT NULL` 即"今天采过"，数据库本身就是状态，
  不用额外文件（`MP_INTERACTIONS_LIMIT` 可再限每号篇数，0=不限）
- 失败：单号失败只跳过该号；**一个号都没成功时不写 `last_interactions`**，下轮自动重试

## 自动发表 / 群发（2026-11-26 新增，自研调度 + Playwright 点按钮）

微信后台**没有**「文章定时」字段；官方 `freepublish/submit` 也**没有时间参数**，且要 AppSecret。
`pre_timesend_set` 是**直播间预约**字段，不是文章定时（`set_time.vue` 文案写着「群发直播」）。
所以只能在本地调度到点、再去点编辑器里的真实按钮。

### 两个按钮（证据：`logs/appmsg_edit_v2_gray_fe.js`）

| 动作 | 选择器 | 特性 |
|---|---|---|
| 发表（进推荐流、不推粉丝、不占额度） | `#js_publish_freely` | 响应留在原页 |
| 群发（推全部粉丝；频率以账号实际权限为准，本机实测每号每天一次） | `#js_send button.mass_send` | 点后弹「发表」确认窗（群发通知/定时发表）→「未开启群发通知…继续发表」复核窗 → `POST /cgi-bin/masssend?t=ajax-response&is_release_publish_page=1` **真正提交**；成功后平台才出现「发表成功」/跳群发页 |

`#js_send` 比保存多三道：头像昵称完整性校验（`showProfileCompleteDialog`）→ 法务自检 →
首次 `setprotocolsign`。任一弹窗出现都不要硬点，记文案后中止。

### 预检（不开浏览器就能判能不能发）

```
POST /cgi-bin/masssend?t=ajax-response&for_check=1&is_release_publish_page=1
form: appmsgid=<id>
```

- `ret=0` **只代表「可以发」**，不等于已发。响应 URL 带 `for_check=1` 的必须排除，
  不能当成发表结果（`mp_publish._is_for_check`）。
- `ret!=0` 时一定还没点过提交 → 可以安全重试。

### 编辑器地址

```
/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&isMul=0&appmsgid=<id>&token=..&lang=zh_CN
```

### 全稿只读快照与逐篇校验

`mp_editor_snapshot.py` 把 `wx.version` 当作 mpres 的**静态构建号**：只要求是 6–12 位纯数字，
且页面里有 `https://res.wx.qq.com/mpres/zh_CN/htmledition/` 下文件名包含
`/media/appmsg_edit_v2_gray_fe.` 的脚本（hash 随灰度变化，不比对整个文件名）。
2026-11-30 实测同一批号上并存 79944763 / 20638040 / 33266387 三个构建号（按灰度分支各自发版），
所以不再维护版本白名单 —— 追不上新构建号；只拦空值、非纯数字、脚本缺失，未记录的构建号
仅记一行日志。查询参数除既有的 `t/action/type/isMul/appmsgid/token/lang` 外，还允许
**恰好一个** `timestamp`（2026-11-30 实测：新版编辑器导航后由脚本 `replaceState` 补上，
不是重定向）；重复或其它参数一律拦截。
在同页核对 `wx.cgiData` 的账号、草稿 ID、`data_seq`；将 `appmsg_data.multi_item`、目录
`#js_appmsg_preview .js_appmsg_item` 和目录元素上的 `article.data.getData()` 模型一一对应，
按实际篇序检查。当前篇还要与标题/正文 ProseMirror、摘要、作者、阅读原文和当前编辑器视图一致。
只调用只读 getter；`article.getData()`、`flush()`、`getEditorData()` 都不是只读，不能用。
只读核验需要 Playwright 1.48 或更新版本及对应 Chromium，以拦截 WebSocket 和其他非白名单请求。
编辑器核验阶段只取指定文档和微信静态资源，不跟随重定向、不保存、不切篇。
`dry_run=True` 不发起发表预检请求、不调用云端发布授权、也不点击；探针仅核对编辑器结构。

#### 2026-11-30 实测：新编辑器加载与渲染层（9 条合并告警的根因）

- **静态资源直接放行（`route.continue_()`），不再 `fetch()+fulfill()`**。旧写法在带认证
  代理的号上连接数翻倍、频繁 `net::ERR_FAILED`，编辑器停在空壳。文档与子账号列表仍用
  「不跟随重定向」的取回，拿不到原样页面就中止。
- **只放行一次子账号列表**：新版初始化必调
  `GET https://mp.weixin.qq.com/cgi-bin/switchacct?action=get_acct_list&f=json&lang=zh_CN&token=<本号token>`。
  拦掉后 `ProseMirror` 不出现。只认这个 GET、这个 action、当前账号 token，其它
  `switchacct`（含 `action=switch`）仍拦截。
- **Playwright 不支持带认证的 socks5**：`launch(proxy={server:'socks5://…', username, password})`
  直接抛 `Browser does not support socks5 proxy authentication`。号续的 `socks5h://` 端口同时
  接受 HTTP CONNECT，所以 `chromium_proxy()` 对有认证的 socks 改成 `http://host:port` 并保留
  账号密码；无认证仍保持 socks5。HTTP 请求层照旧用 socks5h。
- **HTML5 容器**：编辑器正文用 `<section>/<article>/<header>/<footer>/<figure>` 等排版，
  libxml2 严格模式报 `Tag X invalid`。只放过标签名落在已知安全集合里的
  `HTML_UNKNOWN_TAG`；未知标签、错嵌套、重复属性、DOCTYPE/PI 照旧拦截。
- **ProseMirror 渲染标记归一化**（只用于比较，不改审查规则）：图外包无属性 `<span>`、
  img 的 `contenteditable="false"`、`rich_pages wxw-img`、`list-paddingleft-*`、
  `ProseMirror-separator` 占位图（空 alt 且无 src）、`ProseMirror-trailingBreak` 占位 br、
  `data-src` 镜像成 `src`、`<li>`/`<blockquote>` 内容再包一层无属性 `<section>`、
  图片标签后的纯空白换行。任何一处不符（占位图带真 src、span 里有文字、未知 class）都原样保留，
  仍会被逐字节比较拦下。原始结构审查（`LinkAudit.body`）先跑，归一化只影响比较结果。
- **目录标题的 `&nbsp;` 是渲染差异**：目录 `.js_appmsg_title` 会把模型里的普通空格
  显示成 `&nbsp;`（2026-12-01 实测 6 号 `100000685`：
  `王者荣耀周年回忆入口&nbsp;附链接【自取】` vs 模型里的普通空格）。比对时把 NBSP 与
  空白归一化，归一化后仍逐字相等才放行；模型标题和建稿用的标题保持原样。
- **构建号 97475096 的新渲染标记（2026-12-01 实测 7 号 `100000238`）**：
  ①模型正文把每段文字包进 `<span leaf="">文字</span>`、图片也会用
  `<span leaf=""><img/></span>` 壳；编辑区侧是裸文字/裸图（`_READ_JS` 读取时只剥掉空
  `leaf` 属性再摊平纯文字 span）。`_strip_pm_markers()` 做同样的事，并把图片壳的
  白名单从「无属性」放宽到「除空 `leaf` 外无其它属性」。`leaf` 只认空值，其它值拦。
  ②模型末尾有一个只含 `<mp-style-type data-value="0"></mp-style-type>` 的空段
  `<p style="text-align:center">`，编辑器渲染时整段消失。`mp-style-type` 纳入被动标签，
  `data-value` 只认 1–4 位纯数字；纯样式空段（`<p>` 且只有 `style` 属性、无文字无子节点）
  在比较侧整块丢弃。带其它属性、非数字值或含内容的块仍会留下差异并被拦下。
  只读预检：7/9/10/11/12/13/15 号七篇目标稿全部通过 `read_draft_snapshot`。
- **构建号 29252160 的列表续行包裹（2026-12-02 实测 7 号 `100000247`、16 号 `100000162`）**：
  新编辑器在列表项里把「一段行内内容」再包进**同级**的无属性 `<section>`，模型侧没有这层。
  实测两种形态：
  ① `<li><strong>要点</strong><section>续行文字</section></li>` —— 模型侧「续行文字」是
  `strong` 的 tail；
  ② `<li><section>适合<strong>…</strong>的人，也适合…</section></li>` —— 模型侧开头文字是
  父节点文字（编辑器渲染成 `<span leaf="">适合</span>`），粗体在中间。
  `_strip_pm_markers()` 拆壳时**按左侧兄弟选接法**：左侧已有元素就把开头文字接到它的 tail，
  左侧是裸文字就留在父节点文字里（与 span 壳摊平后的模型侧一致）；子节点按原位置插回，
  末尾文字接最后一个子节点的 tail（无子节点时接前兄弟 tail 或父节点文字）。只剥
  「`li`/`blockquote` 直接子节点、零属性、内容是纯文字 + 行内元素（`_INLINE_TAGS`，不含
  `a`/`img`）」这一种；上一版「唯一子节点无属性 section」也不再吞含行内子元素的 section，
  交给这条新规则。带属性、含块级/图片、出现在其它容器里的 section 原样保留，仍会拦。
  正文审查在归一化之前跑（`LinkAudit.body` 用原始 HTML），壳里的外链照旧会被拦。
- **清理原稿与同步群发的竞态（2026-12-02 实测 7/13/16 号补跑）**：手动补跑的
  `send_due_of_today()` 在 08:00 已过后只把 `due_at` 顺延 5 分钟，而清理原稿要逐篇回读
  （每篇几十秒，7 篇要 8–12 分钟）。群发调度线程按 5 秒扫描、常在这时领取排程 → 旧
  `merge_cleanup_ready()` 要求 `status='pending'` 且 `clicked_at=0`，一被领取就中止清理并写
  「原稿归属或合并排程已变化」，而内容其实已经真发出去了（`ret=0` + `msgid`），原稿还在草稿箱。
  实测时间线：7 号排程 10:38:12 建、10:42:02 点击；13 号 10:43:03 建、10:43:53 点击；16 号
  10:45:18 建、10:46:30 点击。现改为 `pending`/`posted` 两态都允许清理（`posted` 时不取消、
  不改排程状态），绑定对不上时仍整批中止。
  只读预演：16/7/13 号分别 7/7/5 篇通过 `read_draft_snapshot`。
- **批次状态跟随发表结果（2026-12-02）**：此前 `merge_batches.status` 建好后就永远停在
  `scheduled`，今天 9 条全如此，`/publish/merge/status` 的「仅合并」恒为 0 ——
  `finish_schedule()` 只更新 `publish_schedules`，没人推进批次。现在同一写事务里由
  `_follow_merge_batch()` 跟随：只认 `created_by='merge_scheduler'`，且必须同号、同合并稿
  （`merged_appmsgid`）、批次正指向本条排程、批次仍是 `scheduled`；只跟随终态
  `sent`/`failed`/`unknown`，可重试的失败保持 `scheduled`（排程自己退避重跑）。批次跟随成
  `unknown` 后 `create_resend_schedule` 仍认它（条件从 `== 'scheduled'` 放宽为
  `in ('scheduled','unknown')`，补建后把批次改指新排程、状态不动）；已发出的 `sent` 批次
  也允许 `merge_cleanup_ready` 的 posted 分支继续删原稿。`merge_stats()` 新增 `sent` 计数。
- **已知空壳跳转字段放行**：真实编辑器把未使用的字段填成 `more_read_info={"article_list":[]}`、
  `rumor_refutation={"extra_rumor":[]}`、`advert_info={"back_transition":""}` 等；只要求整个结构
  递归为空，出现任何非空内容（尤其地址）仍拦截；未知跳转字段名由前端正则单独拦。

#### 2026-11-30 实测：平台已删的草稿返回「系统错误(320003)」

同一账号下个别草稿已从平台草稿箱消失，但本地 `rewrite_tasks` 仍是 `status='drafted'`。
打开它的编辑页只得到一张静态 500 错误页：

```
<body class="page_error page_500">
<h2>系统错误(320003)，请点击<a href="/">返回首页</a></h2>
<script>handleModifyAfterSendRet('320003' * 1)</script>
```

该页只加载 `error.*.css` 和 `layout/error_fe.*.js`，`window.wx` 不存在、`.ProseMirror`
永不出现；`read_draft_snapshot` 因此只能超时并报「无法加载指定草稿的只读编辑器」。
320003 不落在 `handleModifyAfterSendRet` 的任何分支上，没有 `errmsg`、`ret`、`appmsgid`
等可读字段 —— 无法从错误页恢复任何信息。

**识别手段：草稿列表接口**（`GET /cgi-bin/appmsg?type=77&action=list&begin=…&count=…&f=json`），
与编辑页无关、不读正文、无副作用；已删的 id 不会出现在列表里。与之对照，
`mp_draft.py` 建稿前的封面探测本来就用这个接口，注释里早记着「编辑页对个别坏草稿会返回 320003」。
`collect_candidates()` 的本地查询看不见平台侧删除，所以这类稿会变成「毒丸候选」：
每天合并都 failed 并推飞书，直到它滑出 `PUBLISH_MERGE_WINDOW_DAYS` 窗口为止。

**处置**：`mp_merge._live_candidates()` 在逐篇读快照前先取一次完整列表，
把不在列表里的候选标进 `MergeResult.stale_drafts` 并跳过（只记草稿 id，不改本地状态）。
列表读不到、或没翻到底（列表单页最多 50 条，`mp_draft.list_draft_ids()` 返回
`complete=False`）时**一条候选都不筛**——证明不了「已删除」就不能丢稿。
全部候选都已过期时返回 `skipped` 而不是 `failed`，不建批次、不排定时、不删原稿。

任一篇缺少正文、跳转字段或可信绑定，或编辑器版本、组件、跳转目标无法确认，就不点击提交。
链接对比保留实际目标的协议、主机、路径、分享码大小写与查询含义；不访问链接、不自动替换。
普通图片资源不是读者跳转；图片外层的链接仍须校验。同一账号、同一草稿被多个任务认领时全部拦截，
不能按调用方选中的任务取白名单。合并稿必须有核实过的有序逐篇绑定，不能给旧批次用当前内容补造证据。
安装版仅在整稿通过后按真实内容逐篇授权，授权后同页再次核对快照和来源。

现有真机只读证据是该版本的单篇结构，多篇和迁移用离线样本回归。现场不兼容就拦截；
不覆盖手工在微信后台发表、图内二维码、平台动态增加内容，也不依赖最后核验和提交之间的原子性。

### 三态判定表

| 情况 | verdict | 自动重试 |
|---|---|---|
| 预检 / 按钮失败，**未点击且可重试** | `failed` | 可（≤ `PUBLISH_MAX_ATTEMPTS`） |
| 未点击，编辑器快照、逐篇校验、标题或授权未通过 | `blocked`（任务状态 `failed`） | 否 |
| 已点击，取得发表成功证据 | `sent` | 否 |
| 已点击，明确错误码 | publish → `failed`；mass → `unknown` | 否 |
| 已点击，发表后跳到 `appmsgpublish` | `sent` | 否 |
| 已点击，**群发**跳到 `masssendpage` | 不再因跳转直接判 `unknown`：继续在结果窗口内等提交响应（见下条） | — |
| 已点击，群发拿到 `POST /cgi-bin/masssend?t=ajax-response&is_release_publish_page=1` 的 `ret=0`（带 `msgid`） | `sent` | 否 |
| 已点击，群发等不到上述提交响应 | `unknown` | **否，转人工** |
| 已点击，超时 / 断网 / 崩溃 / 看不懂的弹窗 | `unknown` | **否，转人工 + 告警** |

### 幂等（比准时重要得多）

- 网页、CLI、定时扫描都先用数据库原子抢占，只有有效租约能在点提交**之前**写 `clicked_at`；
  写标记的同一事务再核对本篇可信来源，来源或归属变了就不标记、不点击。写不进去也不点；已有标记不能再领。
- 崩溃遗留的 `running` 一律落 `unknown`（`recover_stale`），**绝不重排**；旧租约不能再标记提交或覆盖结果。
- 只有未点击且可重试的失败才按 `300s × 已尝试次数` 退避重试；逐篇校验拦截不重试。

### 进程内每日出稿与自动开关（2026-12-01）

安装版没有 CLI、也没有 Windows 计划任务，原先「出稿」只在
`python main.py cron --once --all-accounts --push` 里发生 —— 客户端必须人工点
「按方案出稿」，否则下游的合并/发表/养号全部无稿可发。补了两块：

- `server/generation_scheduler.py`：进程内线程，到 `GENERATION_AT`（默认 06:00）
  每天跑一轮，参数取 `AUTO_LIMIT`/`AUTO_VARIANTS`/`AUTO_PUSH`，账号按
  `rotation_targets(True, 0)`（全部启用号轮转）。与 CLI cron 用同一把
  `pipeline.scheduler.acquire_lock()`，抢不到就让路且**不记当日完成**，等 CLI 跑完
  后再由线程补跑。当天幂等落在库旁 `data/generation_state.json`（不建表、不动
  `user_version`，与 `mp_stats._read_state()` 同一做法）。
- `server/routers/switches.py`：`GET/POST /api/switches`，把
  `WX_ALLOW_FREEPUBLISH` / `PUBLISH_ALLOW_MASS` / `PUBLISH_AUTO_MERGE` /
  `NURTURE_PUBLISH_ENABLED` / `GENERATION_AUTO` 五项写进 `GZH_HOME/.env`
  （`core.envfile.upsert_env`），同步 `settings.*` 热生效并起停对应调度线程 ——
  **改完不需要重启**。打开总闸/群发要 `confirm=true`；群发开关不能脱离总闸单独开。
- 自动标签引导：`merge_scheduler.status()` 与 `nurture_publish_scheduler.status()`
  新增 `untagged_accounts`（启用但没打 `PUBLISH_AUTO_TAG` 的号），前端
  「定时发表 / 每日合并」卡片据此提示并可一键
  `POST /mp/accounts/bulk {add_tags: "全自动发表"}`。新号扫码接入后标签默认为空，
  不补标就会**静默**被合并器/养号器跳过（日志只有一句「跳过 N 个非…标签的号」）。

### 只读探针

```bash
python tools/probe_publish.py --account 1 --appmsgid <id> --headless
```

只输出核实的总篇数、当前篇号或固定错误。不点击、不授权、不保存、不记录正文和凭证；
以前会先点按钮的 `--go` 和 `--click-and-probe` 已禁用。这里仅核验快照结构，不判定链接归属。

### 「群发通知」确认窗（2026-11-27 真机实锤，全部结论已验证）

`--click-and-probe` 真机抓到的确认窗（`logs/confirm2_*.json`）：

| 项 | 实测结论 |
|---|---|
| 控件 | `label.weui-desktop-switch`（`aria/on` 判断 `weui-desktop-switch__checked` class）—— 与 `_NOTIFY_JS` 候选一致 |
| 文案 | 邻近文本就是「群发通知」，另有「分组通知」「定时发表」两个开关同窗 |
| **额度** | 窗里明示「**今天还有1次通知次数**」—— 是**每日通知额度**，不是群发次数额度；`_NOTIFY_JS` 见「还有0次」不点只落 hint |
| 弹窗按钮 | `发表` / `取消`（`CONFIRM_WORDS` 已覆盖） |

发表流程实测还有两道关卡（均已处理）：

1. **每篇必须有封面图**：无封面时发表按钮置灰、底部红字「必须插入一张图片」。
   `mp_merge._attach_covers` 已兜底；手工探测前先给草稿补封面。
2. **创作来源声明窗**：预检 `ret=67010`，弹窗文案「…需对创作来源进行声明…」
   按钮 `无需声明并发表 / 去声明`。用户决策（2026-11-27）：**一律自动点「无需声明并发表」**
   （`mp_publish._DECLINE_JS`，只在弹窗含「创作来源」时点，绝不盲点含「发表」字样的按钮）。

**发表按钮已改版**（2026-11-27 实测）：`#js_publish_freely` 已消失，
「发表」= `#js_send` 内层 `<button class="mass_send">`（文案=发表）。
`mp_publish.PUBLISH_SELECTORS` 按候选序列兜底（旧 selector 保留兼容灰度）。

**附带发现（未验证，不要直接用）**：确认窗里有「**定时发表**」开关 —— 微信已有
原生文章定时功能。若验证可用，可替代「本地调度到点 + Playwright 点按钮」整套方案，
可靠性大幅提升。待下一轮探测其交互形态（点开后是否出现时间选择器、提交端点）。

以上是历史观察。现在的只读探针不打开确认窗，也不测试「群发通知」。

## 多图文草稿（2026-11-26 新增；2026-11-27 真机验证通过）

一条草稿里含多篇图文（multi-appmsg）。**依据是编辑器源码，不是抓包**：

`logs/appmsg_edit_v2_gray_fe.js` @2961214 `getPostData`（编辑器自己拼保存表单的地方）：

```js
var Ln={AppMsgId:..., count:cn.length, articlenum:cn.length, ...}
$.each(cn, function(Gr, qr){ ... ii[Fi+Gr]=Si ... });   // 字段名 + 文章序号
Ln.req=JSON.stringify({idx_infos:mn, appmsg_id:Ln.AppMsgId*1, ...});
// 有文章的槽位 mn.push(完整对象); 空槽位 mn.push({save_old:1})
```

即：

| 项 | 规则 |
|---|---|
| 篇数 | 顶层 `count` = `articlenum` = 篇数 |
| 每篇字段 | `字段名 + 序号`（`title0/title1/…`、`content0/content1/…`） |
| `req.idx_infos` | 每篇一项；真实文章槽位放完整对象 |
| 提交 | 仍是 multipart 到 `operate_appmsg`，复用 `mp_draft._submit_form` |

单篇模板 127 字段 = **18 全局**（`token/lang/f/ajax/fingerprint/random/AppMsgId/count/
data_seq/operate_from/isnew/articlenum/pre_timesend_set/req/remind_flag/
is_auto_type_setting/save_type/isneedsave`）+ **109 每篇**（全部以 `0` 结尾）。
`publishers/mp_draft_multi.py` 就是按「末尾是 0 → 按篇展开」这条规则拼表单的。

**单条最多几篇**：现有 JS 里**没有直接证据**（`maxMsgLength` 是发表选择框的可选数，
不是草稿条数）。所以由 `PUBLISH_MERGE_MAX`（默认 8）在上层截断，本模块不静默截断。

**先验证再上线**（人工一次，不发表、不删任何东西）：

```bash
python tools/probe_merge.py --account 1 --limit 2           # 只看表单摘要
python tools/probe_merge.py --account 1 --limit 2 --go      # 真建一条 2 篇草稿
```

`--go` 成功后**立刻去公众号后台草稿箱人工核对**：是否一条草稿里有 2 篇、
标题/正文/封面是否正确。**核对通过之前不要开 `PUBLISH_AUTO_MERGE=1`**
——合并会删原单篇草稿，删了不可逆。

**2026-11-27 真机验证结论（号 1 实测）**：`probe_merge --go` 一次 `create(count=2)`
即成功 —— 草稿箱 UI 显示头图=第 1 篇标题 + 摘要行=第 2 篇标题（标准双图文卡片）。
⚠️ **验证篇数不要用 `operate_appmsg?sub=edit`**：它的 `Count`/`AppMsgItemList`
**只返回第 1 篇**。草稿箱列表 UI 可人工确认篇数，但不能证明全文一致。现在程序用上文的只读编辑器快照逐篇回读；
篇数、内容或顺序对不上，或无法登记逐篇绑定和排程时，均保留原稿。登记前在同一写事务查原稿的唯一归属、文章 ID 和白名单；
清理前及继续清理前再查整批归属，并在每次删除前紧邻重读合并稿和原单篇；合并稿变化或绑定失效时
不再删未删的原稿，绑定失效还会取消尚待执行且未标记提交的合并任务。

**原创声明周配额**（用户指令 2026-11-27：每周随机两天发原创）：
`mp_merge.ori_today(bizuin, date)` 用「号+年+周号」做稳定种子随机挑
`PUBLISH_ORI_PER_WEEK`（默认 2）天 —— 同一周内结果一致，命中才给**首篇**置
`applyori=1`（经 `MultiItem.extra` 覆盖模板 `applyori{i}`）。

**作品不重复**（用户指令 2026-11-28）：`orig_declarations` 以成稿 `task_id` 为主键，
全库全局唯一。同一成稿即使投到多个号，也只有第一个号能声明原创；后合并到它时跳过，
不会出现同一作品两次原创。

**群发频率**（用户指令 2026-11-28：每天第一次都可以）：每个号每天只能群发一次
（本机实测；平台规则以账号实际权限为准）。
`PUBLISH_MERGE_MODE=mass` 时，自动合并排 `mass` + `confirm_mass=1`；建排程时拒绝
同号同本地日的第二条群发，合并前也会先查当天是否已有群发任务。

**补发口径**（用户指令 2026-12-01：「补发」卡在确认页的群发）：
`unknown` 的群发**永不自动重试**（`clicked_at>0`）。只有显式 `python main.py publish --resend <旧任务ID>`
走 `db.create_resend_schedule()` 这条唯一入口，且必须同时满足：
① 旧任务是同号同稿、`mode='mass'`、`status='unknown'` 且已点过提交；
② 该号当天**没有任何** `status='sent'` 的群发（真发出去过就绝不再发）；
③ 该稿仍唯一绑定在一个 `scheduled` 合并批次上，`item_binding` 非空、
`source_task_ids` 与旧任务一致、批次 `schedule_id` 正指向旧任务。
通过后建一条新 `pending` 任务（沿用旧任务的标题/来源/`confirm_mass`），
并把批次 `schedule_id` 改指新任务（旧 `unknown` 行原样保留作为账本）。
不足三条一律返回 0，不建任何行；自动合并、网页与普通 CLI 建任务都**不会**
放宽同号同日群发限制。补发前要先核实平台侧当天确实没有发出该稿；补发后到后台核对发表记录。

**只读核对用哪个接口**（2026-12-01 实测）：`mp_stats.get_article_list` 的
`begin_timestamp/end_timestamp` 按**统计日**返回，今天刚发的稿当天查不到（7 个号当天都是 0 条），
不能拿它判「没发出去」。改用已发表列表
`GET /cgi-bin/appmsgpublish?sub=list&sub_action=list_ex&begin=0&count=30&f=json&ajax=1`
（只读，返回 `publish_page` 里的 `publish_list` → `publish_info` → `appmsgex`，每篇带
`create_time` 与标题）。按 `create_time` 落到**本地日窗口**再比对标题，避免把 11-18 的同名旧稿
算成重复。2026-12-01 补发 19–25 后按此口径核对：七个号当天各命中 **1 次**，无重复；
七篇草稿也都已离开草稿箱（`mp_draft.list_draft_ids` 翻到底 `complete=True`）。

## 错误码
| 码 | 含义 | 处理 |
|---|---|---|
| `ret=-6` | cookie 过期 | 停，提示重扫 |
| 200003 / 45166 / 412 | 登录态类 | 立即停换方案，提示重扫 |
| 200002 / 200040 | 请求形态或字段模板不对 | 先查 multipart |
| 200013 | 频控（freq control） | 停手，隔几小时再试；互动采集要限速 |

本地前置：标题 ≤64 字、摘要 ≤120 字。

## 正文图/封面上传：2026-10-26 起已打通（uploadimg2cdn）

**结论：cookie 路线现在能上传本地图片/裁剪图，正文图和封面都能落地。**

```
POST /cgi-bin/uploadimg2cdn?t=ajax-editor-upload-img&lang=zh_CN&token=..
Content-Type: multipart/form-data
字段: upfile=<图片二进制>
响应: {"errcode":0,"base_resp":{"ret":0,"err_msg":"ok"},
       "url":"https://mmbiz.qlogo.cn/sz_mmbiz_jpg/.../0?wx_fmt=jpeg&from=appmsg"}
```
- 返回的 `url` 可直接用于正文 `<img src>`，也可作为 `cdn_url0` 封面（已实测建草稿并回读）。
- 老接口 `uploadimg2img` 仍然 **404**，别再试；`filetransfer` 只给素材库 file_id，不给 URL。
- 同一端点还支持远端抓图（UEditor catcher）：`?lang=..&token=..` + `imgurl=<远程URL>`。
- 封面建议 **2.35:1**（编辑器会校验）；`core.cover.make_cover` 已改成 900×383。
- 本项目封装：`mp_draft.upload_cdn_image()` / `pipeline/image_pick.py`
  （下载 → 去水印裁边 → 2.35:1 裁切 → 上传）。

**runner 现在的配图顺序**：
1. 原文自带 CDN 图；
2. 原文 0 图 → 从同资源/同类高阅读文章借 1~2 张（过滤二维码、裁掉底部/边缘水印）→ 上传；
3. 借不到 → 生成本地内容速览卡 → 上传；
4. 封面同理：原文封面 → 正文图裁 2.35:1 → 借同类封面 → 本地生成 2.35:1 封面 → 上传。
5. 投放层最后还有兜底：借同号草稿箱已有封面，保证不出现无封面草稿。

## 已接号矩阵
| id | 名字 | bizuin | 说明 |
|---|---|---|---|
| 1 | 号A | 3695468883 | 测试/自用 |
| 2 | 号B | 3703303206 | **生产号**，草稿箱已有 20+ 条"XX直达链接入口"类历史稿 |

实测同一篇 `id=64` 成稿：号A → 100000051，号B → 100000847，两号各自 875 字 / 6 图。

## 多号踩过的 3 个坑
1. 🔴 **防重复投必须按号判断**：一篇投多号是正常需求。真相在 `rewrite_tasks.pushed_accounts`
   （格式 `号id:草稿id,...`），`draft_media_id` 单字段只能存最后一次。
2. 🔴 **`fingerprint` 必须按号派生**：`md5("gzhzdfw:"+bizuin)`，同号稳定/异号不同；
   模板里不留死指纹（多号共用一个 = 主动暴露"同一台设备"）。`MP_FINGERPRINT` 可覆盖。
3. `_draft_row()` 的路径兜底要用 basename 比较，**入参可能是 str 不是 Path**。

## 登录态续期（2026-10-27 更正：keepalive 不续期，必须 switch 或扫码）
### 实测事实（推翻 10-26 的“cookie 滚动续签”结论）
- 服务端确实会在每次已登录请求里重发 `slave_sid` / `data_ticket`，并把**客户端 cookie**
  的 `Expires` 重签到 now+4d；但这只是浏览器侧的过期时间，**服务端会话没有跟着延长**。
- 实测号 4/5：登录 `10-22 22:45` → `mpkeepalive` 每 4h 成功到 `10-26 20:48` →
  `10-27 00:00` 起 `ret=200003 invalid session`。失效点正好是
  **`last_login_time` + 4 天**，期间一次请求都没漏。
- 所以判断“还能活多久”必须看服务端 `last_login_time`，
  不能看 keepalive 输出的「会话剩余 4.0 天」（那是客户端 jar 的 Expires）。
- 号C 是另一类问题：扫码后写会话 14 小时内丢失（只读），与续期机制无关。

### 商业工具「号续」怎么做到 12 天不扫码（观察 `%APPDATA%/haoxu/renew-logs`）
每个号每天一次，三步：
```
GET  /cgi-bin/switchacct?action=get_acct_list&fingerprint=..&token=..&lang=zh_CN&f=json&ajax=1
POST /cgi-bin/switchacct?action=switch
     form: f=json&username=gh_xxx&fingerprint=..&token=..&lang=zh_CN&ajax=1
GET  /cgi-bin/home?t=home/index&lang=zh_CN&token=..
```
- `get_acct_list` 返回 `biz_list[].username`（`gh_xxx`）、`last_login_time`、
  以及 `scan_login_ctx.account_switch_permit`。
- `switch` 成功后服务端重签 `slave_sid/data_ticket`，并把 `last_login_time` 刷成此刻。
- 号续 9 个号 10-14 登录（`last_login_time`=10-14），每天 00:0x 续一次，
  10-26 的 `last_login_time` = 10-23 00:00 —— 与续期日志完全对应。
- 号续设置项 `autoRenewInterval=5m` 是**检查间隔**，实际按"距上次续期 > 24h"触发。

### 号续主进程里的实现（明文/字符串证据，不是猜的）
- 步骤名（`out/main/index.jsc.strings.txt`）：
  `getOrCreateSession → baselineCookie → flushSessionCookie → baselineKnown → patchKeys
   → fetchOfficialAcctList → postOfficialSwitchAcct
   →（小程序号）fetchMiniWxaList / postMiniSwitchAccount
   → fetchMpHomeAfterRenew → probeNotify → finishRenewDbState
   → tokenUpdated / lastRenewTimeUpdated / cookiePatchKeys`
- 失败/跳过原因码：
  `not_permitted`（permit=0）、`switch_off`（账号未开续期）、`already_renewed_today`、
  `no_fingerprint`（缺设备指纹）、`no_appid`（小程序缺 AppID）、`home_sync_failed`、
  `stale_recovery`、`AccountRenewFetchTimeoutError`、`AccountRenewSuspendedError`。
- 两个请求的通用参数：`_aid=temp&f=json&userlang=zh_CN&lang=zh_CN&ajax=1`；
  switch 用 `Content-Type: application/x-www-form-urlencoded; charset=UTF-8`。
- switch 之后必须再 GET `https://mp.weixin.qq.com/cgi-bin/home?t=home/index`
  （带重定向、带会话 cookie），失败记 `home_sync_failed`，本次续期不算成功。
- 每个号每天只续一次（`already_renewed_today`），成功后写 `last_renew_time` 并回写
  token / cookie patch；列表页用"今日已延续 / 今日未延续"展示。
- 小程序走 `/wxamp/cgi/getWxaList` + `/wxamp/cgi/switchAccount`；本项目只做公众号，不需要。

### switchacct 是唯一全自动续期路径
- 号续每天 `get_acct_list → switch → home`；switch 成功后服务端重签会话，
  并把 `last_login_time` 刷成此刻 —— 这才是真正的续期。
- 本项目账号实测 `permit=0`，POST switch 返回 `ret=201501`（不破坏会话）。
  `permit` 与 fingerprint / 是否 admin 无关，是**扫码登录上下文**里的一个开关。
- 要拿到 permit=1：**扫码时在手机确认页勾选**
  「登录后，免扫码切换我的公众号、服务号、小程序」。勾上后本项目每 20h 自动 switch，
  真正长期免扫码。
- `permit=0` 时微信没有提供任何服务端续期接口，**只能重新扫码**。
- ⚠️ 不要用官方后台的「切换账号」UI 手动切号；本项目的 switch 是切回同一个 username。

### permit=1 到底由什么决定（2026-10-27 实盘对照）
- 号续 `%APPDATA%/haoxu/renew-logs` 里 **27 次续期全部 `account_switch_permit=1`**；
  它的每个号 `biz_list=1 + wxa_list=2`（1 个公众号 + 2 个小程序）。
- 本项目 1/2 号：`biz_list=1 + wxa_list=0`（只绑定 1 个公众号）→ `permit=0`。
- 换 10 种 `fingerprint`（当前/md5(uuid)/md5(ua)/随机/空）重放 `get_acct_list`，
  permit 始终为 0 ⇒ **不是指纹问题，也不是 cookie 格式问题**。
- 易微信官方指南与实测一致：**扫码微信必须绑定 ≥2 个公众号/服务号/小程序**
  （任意组合），微信确认页才会出现「登录后，免扫码切换我的公众号、服务号、小程序」；
  只绑 1 个则永远不会出现该选项。
- 解法：
  1. 用**绑定了 ≥2 个账号**的微信扫码，并在手机确认页勾选该选项 → permit=1；
     之后每 20h 自动 switch，纯 cookie 续期，和号续一样。
  2. 如果这几个号已经登进号续，直接导入号续的 permit=1 cookie：
     ```bash
     python main.py mpimport-haoxu --list          # 看号续里有哪些号
     python main.py mpimport-haoxu --dry-run       # 看能匹配上哪些
     python main.py mpimport-haoxu --renew         # 导入并立即验证 switch
     ```
     号续账号表存在 `%APPDATA%/haoxu/haoxu.db`，本项目只读，不修改号续数据。

### 让现有 5 个号也做到“号续式”自动续（2026-10-27 验证）
- 号续没有微信登录，它存的也是 cookie；实测把它的 cookie 单独拿出来，
  `get_acct_list` 仍返回 `permit=1 + wxa_list=2` —— **permit 是 cookie 自带的**。
- 所以现有 5 个号要自动续，唯一条件是拿到 **permit=1 的 cookie**：
  用号续同源的登录上下文（能看到 2 个小程序测试号的那个微信/浏览器）
  分别登录这 5 个号，导出完整 cookie。
- 批量先验证再写库：
  ```bash
  python main.py mpimport --batch 5个号.json --dry-run   # 只探测 permit，不写库
  python main.py mpimport --batch 5个号.json --renew     # 写库并立即 switch 验证
  ```
  JSON 格式（数组或 `{名字: cookie}` 都行）：
  ```json
  [
    {"name":"号A","nickname":"只想安稳睡个觉","bizuin":"3695468883","cookie":"bizuin=...; slave_sid=..."},
    {"name":"号D","nickname":"顺心漫笔","bizuin":"3688433245","cookie":"..."}
  ]
  ```
- 导入后 `mpkeepalive` 每 4h 检查、每 20h `switchacct`，和号续完全同一套机制。
- permit=0 的 cookie 没有任何代码办法变成 permit=1；`switch` 固定返回 201501。

### 只允许扫一次 / 只给一次 cookie（2026-10-28）
这是最苛刻的约束，结论先说死：
- **一次扫码只能接管一个公众号**，除非扫码微信本身能看到多个公众号。
  `get_acct_list` 的 `biz_list` 有几项，`mpadopt --apply` 就能逐个 `switch`
  并把每个号的 cookie 单独落库；只绑 1 个号时，代码不可能变出第二个号。
- **必须同时满足**：① 扫码微信绑定 ≥2 个公众号/服务号/小程序；
  ② 手机确认页勾选「登录后，免扫码切换…」→ `permit=1`。
  只满足 ① 不勾选，仍是 permit=0；只满足 ② 但只绑 1 个，微信根本不显示该选项。
- 一次性流程（permit=0 会当场失败，返回码 2，不会假装成功）：
  ```bash
  python main.py mplogin --account 1 --require-permit   # 一次扫码 + 当场验证 permit
  python main.py mpadopt --account 1                    # 看这个上下文可见几个号
  python main.py mpadopt --account 1 --apply            # 逐个 switch 接管（实验）
  python main.py mprenew-report                         # 确认每个号 permit/剩余
  ```
- cookie 同理：`mpimport --require-permit --dry-run` 只验不写；
  `mpimport --require-permit --renew` 写入并立即 switch；不是 permit=1 返回 2。
- ⚠ 跨号 `switch` 后旧号的会话是否保留，微信没有公开承诺：`mpadopt --apply`
  会对每个落库的 cookie **再探测一次**，失效的会标出来，不视为已接管。

### 实测（2026-10-28）：同一个微信，不同号的登录上下文可见数不同
- 号 6（有梦的男孩）的 cookie：`get_acct_list` 可见 **4 个账号**
  （1 个公众号 + 3 个小程序）→ 条件满足，只差登录时勾选「免扫码切换」；
- 号 1（只想安稳睡个觉）的 cookie：可见 **1 个账号**（只有公众号本身）→
  微信不会显示该选项，permit **结构性为 0**，这份 cookie 无法升级；
- 两份 cookie 的 `wxuin` 相同（同一微信），说明差别不在微信本身，而在
  **这次登录的上下文/该号的管理权限**。
- ⇒ 只允许扫一次时，必须选一个**登录上下文能看到 ≥2 个账号**的号（本次是号 6）；
  号 1/2 要么换登录上下文，要么先让登录微信绑定第二个公众号/服务号/小程序。

### 号续的“内置浏览器”到底起什么作用（2026-10-28）
- 号续是 Electron 应用（`%APPDATA%/haoxu` 下有 `Cache/GPUCache`），内置浏览器用于
  **扫码登录、抓 cookie、生成设备指纹**；但**每日续期是纯 HTTP**——
  renew-logs 里只有 `fetchOfficialAcctList → postOfficialSwitchAcct → fetchMpHomeAfterRenew`
  三个 API，没有页面点击。
- 它固定的是**三层身份**：
  1. cookie：`slave_sid` / `bizuin` / `slave_user`（会话层）；
  2. fingerprint：UA/时区/分辨率/Canvas 噪声/WebGL 噪声/GPU 等生成的 hash
     （号续库里单独存一列，`get_acct_list`/`switch` 的 `fingerprint` 参数）；
  3. 出口代理：每个号固定 SOCKS5（如广州电信），不随本机网络变化。
- 只带 cookie、但换 IP/UA/fingerprint 时，`switch` 可能被当成异常登录；
  三层一致才会像号续一样稳定。
- 本项目现在补齐了这三层：
  - `MP_PROXY`（留空复用 `WX_PROXY`）—— mp 后台和登录浏览器都走它；
  - `MP_UA`（默认 Chrome 140，自动带匹配的 `sec-ch-ua`）；
  - `MPAccount.fingerprint`（`mplogin` 从登录页 `prelogin/startlogin/ask` 捕获真实值，
    `mpimport-haoxu` 会导入，`_fingerprint()` 优先用它）。
- ★ **登录后不要立刻 switch**：实测扫码登录后马上 switch 会把写会话作废
  （get_acct_list 200003、编辑器打不开）。现在 `mplogin` 默认只验证 permit/写权限、
  保留可写登录态；真正的 switch 由 `mpkeepalive` 每 20h 执行。
  如果 20h 后的 switch 仍导致写不可用，优先改用「号续负责续期 + `mpimport-haoxu --sync`」。
- ★ 但这三层**都不产生 permit=1**：permit 仍来自登录上下文
  “可见 ≥2 个账号 + 勾选免扫码切换”。身份层只保证有 permit 后 switch 不被拒。

### 长效续期的正解：给登录微信补 2 个「小程序测试号」（2026-10-28 实证）
这条把"只允许扫一次"彻底解开了：
- 号续（haoxu）的每个号 `get_acct_list` 都是 `1 个公众号 + 2 个小程序测试号`，
  所以 `permit=1`；从号续库里取**当前**完整 cookie + 配套 token/fingerprint 导入，
  实测 `permit=1`。
- 号续存的是**最小会话**：9~10 个字段
  （`bizuin` / `slave_bizuin` / `slave_sid` / `slave_user` / `ua_id` / `uuid` /
  `xid` / `rand_info` / `mm_lang` / 可选 `wxuin`），token 与 fingerprint 单独存一列。
- 对照实测（2026-10-28）：
  - 用户手里的"最开始"9 字段快照 → `200003 invalid session`，是**会话过期**，
    不是缺 `wxuin`；
  - 当前有效 cookie **去掉 `wxuin`**、仍带 token/fingerprint → `ret=0 / permit=1`
    ⇒ **`wxuin` 不是 permit 的条件**，只影响 `mpimport` 在没有 token 时从根页取 token。
- 结论：cookie 里**没有隐藏的长效字段**；长效来自登录上下文的 `permit=1` +
  每日 `switchacct`。要复刻：
  1. 用登录公众号的那个微信，扫码申请 **小程序测试号**（免费）：
     https://developers.weixin.qq.com/miniprogram/dev/devtools/sandbox.html
     申请成功会得到 1 个小程序 + 1 个小游戏测试号，自动绑到该微信；
  2. 再扫码登录公众号，手机确认页就会出现「登录后，免扫码切换…」，勾上；
  3. `permit=1` 后每 20h 自动 `switchacct`，不再需要扫码。
- 现状：号 6（有梦的男孩）的上下文已经有 3 个小程序，**只差勾选**；
  号 1（只想安稳睡个觉）只有 1 个公众号，需要先补测试号；号 2 同理。
- 号续的时间线佐证：9 个号每天 00:01-00:05 自动续期，27/27 全部成功，
  每次 `last_login_time` 恰好刷新到上一次 switch 的时刻。

### 其它路线的结论（查过，不是解法）
- `kissleo/bypass_wechat_qrcode_scanning`：用微信内置浏览器的 `wap_sid2/pass_ticket`
  模拟扫码，但 README 明确说 `wap_sid2` 约 1 天过期，**做不到永久免扫码**；
  而且它是 `wap/loginauthqrcode` 流程，不是 MP 后台 `bizlogin` 流程。
- `redian` 项目的公众号模块：`app/services/wechat/wemp_client.py` 遇到 200003
  只提示"重新扫码授权"，没有续期实现；redian 的续期是微信读书（weread）的，
  与公众号后台登录态无关。
- 第三方平台 `authorizer_refresh_token` 是官方长期方案，但需要企业主体、
  第三方平台 AppID/Secret、号主授权，属于另一套（官方 API）路线，不是 cookie 路线。

### 模式选择：自研续期优先（不依赖号续会员）
- **自研（默认）**：`mplogin` 登录后由本项目 `mpkeepalive` 每 20h `switchacct`。
  已修复 switch 后新旧 `slave_sid` 混用的问题（见下节）。
- **号续同步（仅备份）**：号已经在号续里登录过时，可用
  `python main.py mpimport-haoxu --sync` 只读同步最新 cookie/token/fingerprint，
  标 `renew_owner=haoxu`，`mpkeepalive` 会跳过这些号。**不作为主路径，不依赖会员。**
- 破解号续 VIP 不做：那是绕过商业软件付费授权；本项目只走自研链路。

### 续期原因码 / 退避 / 每日一次（2026-10-28）
- `RenewResult.reason` 与 `renew_attempts.reason` 结构化记录：
  `ok / dead / suspended / not_permitted / no_fingerprint / already_renewed_today /
   not_due / home_sync_failed / switch_failed / network / token / backoff`。
- switch 后显式 GET home（302/登录页判定）；失败记 `home_sync_failed`，
  新 cookie 仍落库，但本次不算续期成功。
- 退避：网络类 15m → 1h → 4h；终端原因（dead/suspended/no_fingerprint/
  not_permitted）24h 不自动重试；成功清空。
- 每天一次：`last_login_time` 落在本地今天时跳过 switch（`already_renewed_today`）。
- 查看：`python main.py mprenew-report`。

### 代理池与身份体检（2026-10-28）
```bash
python main.py mpproxy list                         # 看池（健康/延迟/exit IP）
python main.py mpproxy add --label 上海 --url socks5://u:p@host:port --group 项目A
python main.py mpproxy check                        # 实测延迟/exit IP，>500ms=slow
python main.py mpproxy assign --account 4 --proxy-id 1  # 每号固定出口（0=清空）
python main.py mpidentity                           # 指纹/UA/代理/屏幕体检
python main.py mprefresh-profile --account 4 --apply --group 项目A  # 换身份（需重登）
```
- `mp_proxies` 表存 label/url/group_name/status/latency/exit_ip/last_check/enabled；
  分配优先 healthy，其次 slow/unknown；**failed 永不分配、不跨组回退**；
  登录/刷新身份时旧代理 failed 或换组会自动在本组重选。
- `mplogin --group 项目A` / `mprefresh-profile --group 项目A` 指定账号所属代理组。
- `browser_profile(seed)` 现在包含 UA 142-138、1920×1080~4096×2304、DPR 1/1.25/1.5、
  CPU 4/8/10/12、内存 4/8/16、电池、地理、Canvas/WebGL/Audio 噪声、WebRTC 禁用。
- `mprefresh-profile` 会清空旧 fingerprint，必须重扫码捕获新指纹。

### 多号不被关联：每号独立身份（2026-10-28）
- 账号级身份字段（加密落库）：`ua` / `proxy` / `browser_profile`。
- `browser_profile(seed)` 按 bizuin/账号名**稳定生成** UA、分辨率、DPR、时区；
  `profile_init_script(seed)` 注入确定性的 Canvas/WebGL 噪声。实测三个 seed 的
  登录页 `fingerprint` 分别为 `34c045f9…` / `dd8dce1c…` / `1dce1e4e…`，互不相同。
- 出口代理：`MP_PROXY_POOL`（逗号分隔）按 bizuin 稳定分配；`MP_PROXY` 全局兜底；
  `mplogin --proxy` / `mpimport --proxy` / 批量 JSON 的 `proxy` 显式优先。
- `session_from(acct)` 用账号自己的 UA/代理；`scan_login_browser` 登录浏览器同样；
  switch/编辑器/probe 全部一致。
- ⚠ 不填代理池时，各号仍共用本机 IP，只是指纹不同；要完全不被关联，
  必须给每个号配独立出口（一个号一个固定代理，不要轮换）。
- 重登同一账号会复用已存的 `browser_profile`；新账号按 bizuin 生成新身份。

### switch 后写会话 200003 的根因（2026-10-28）
- `switchacct` 成功（ret=0）后，cookie jar 里会同时存在：
  - 登录时导入的**无域名旧 `slave_sid`**；
  - 服务端 `Set-Cookie` 下发的 `mp.weixin.qq.com` **新 `slave_sid`**。
- 同一个 session 再发请求会同时带两个值，服务端取到旧的 → `get_acct_list` 200003、
  编辑器打不开，看起来像 switch 失败。实测对照：旧 session 200003，
  用新 cookie 新建 session 立即 `ret=0 / permit=1`。
- 修复：
  1. `_cookies_to_dict()` 域名匹配 `weixin.qq.com` 的 cookie 优先，无域名只补缺；
  2. `switch_account()` 成功后清空 jar，用新值重建；
  3. switch 后重新刷 token 再复读 `get_acct_list`。
- 这也是“号续能续、我们自己 switch 后写不可用”的真正原因，不是 permit/指纹问题。

### 本项目的续期策略（2026-10-28 起：按观测寿命而不是固定 4 天）
- **真实到期** = `last_login_time + 会话寿命`。寿命不是固定 4 天：
  号 4/5 实测 **97h（4.05 天）**，号 6 实测 **54h（2.25 天）**，所以 4 天只是上限。
- **保守估算**：以 `MP_SESSION_FLOOR_DAYS`（默认 **2.25 天**，号 6 实测 54h）为起点；
  `renew_attempts` 出现更短的死亡样本时继续下调，**只向下学、不向上放松**
  （不会因为最近样本都长寿就回到 4 天，否则号 6 这类短寿命会被平均掉）。
  按 4 天算会在号已经死后 18 小时才弹码（号 6 就是这样错过的）。
- **permit=1**：每 20h `switchacct` 一次，成功即刷新 `last_login_time`；全自动。
- **permit=0**：剩余 ≤ `MP_RENEW_QR_BEFORE_HOURS`（默认 24h）时，`mpkeepalive` 自动：
  1. headless 生成二维码（`scan_login_browser`，复用 mplogin 同一条链路）；
  2. `os.startfile` 把二维码弹到电脑桌面（计划任务以交互用户运行）；
  3. 飞书/ServerChan 发提醒（带本地文件路径）；
  4. 等待扫码（默认 180 秒）→ 校验 bizuin → 加密落库。
  每轮最多弹 2 个号（`MP_RENEW_QR_MAX_PER_RUN`），避免超过计划任务 20 分钟上限。
- **续期流水**：每次 probe/switch/扫码写一条 `renew_attempts`（成功、permit、ret、
  登录时间、剩余寿命、耗时）。`python main.py mprenew-report` 可看成功率、观测寿命
  和每个号的下一步；这是后续调策略/判断 permit 瓶颈的数据基础。
- **看门狗**：只有“真正续上”（switch 或扫码成功）才写 `last_ok`；
  keepalive 通但服务端会话将死**不算成功**，避免假成功掩盖告警。
- **退出码**：只要不是所有号都失败，本轮就算任务成功（个别号失效另行告警）。
- 代码：`publishers/mp_renew.py`（`renew` / `qr_renew` / `needs_qr_renew` / `renew_stats`）。

### 命令
```bash
python main.py mpls --probe                 # 读/写/续期能力三合一（会显示 permit）
python main.py mpkeepalive                  # 全部号续期（计划任务每 4h）
python main.py mpkeepalive --account 4      # 只处理一个号
python main.py mpkeepalive --force-switch   # 有 permit 时忽略 20h 间隔立即 switch
python main.py mpkeepalive --qr             # 强制弹二维码（即使还没到期）
python main.py mpkeepalive --no-qr          # 只检测，不自动弹码
python main.py mpkeepalive --account 4 --qr --qr-timeout 300  # 单号扫码续期
python main.py mprenew-report --days 14     # 续期流水: 成功率/观测寿命/下一步
python main.py mplogin --account 1 --require-permit  # 一次扫码必须 permit=1，否则返回 2
python main.py mpadopt --account 1 [--apply]         # 一次登录接管可见的所有公众号（实验）
python main.py mpimport-haoxu --sync                # 号续续期+本项目只同步（不 switch，零冲突）
python main.py mpimport-haoxu --list        # 列出号续里的账号（只读）
python main.py mpimport-haoxu --renew       # 导入匹配的号续 cookie 并验证 switch
python main.py mpexport --account 4 --out 4.json   # 导出 cookie（含 token，仅本机保存）
python main.py mpimport --batch 5个号.json --dry-run  # 只验证 permit，不写库
python main.py mpimport --batch 5个号.json --renew    # 写库并立即 switch
```

## cookie 边界（用户问过，务必答准）
`mpimport` 支持 `k=v; k=v` / 多行 / JSON，落库加密，`mask_cookie()` 日志只显示前 4 位。
- **能做的续期** = permit=1 时自动 `switchacct`；permit=0 时到期前自动弹二维码（需人工扫）。
- **做不到** = permit=0 的**完全无人值守**自动续期（微信没有该接口）；
  已被平台踢下线/强制作废（改密、风控、封号）的会话，只能重新扫码/导入。
- ⚠️ **绝不让用户在聊天里贴 cookie**（等同账号控制权），一律让他本机执行 `mpimport`。

## 参考
`CC1001001/wechat_articles_spider`（接口最全）、CSDN 多平台同步插件逆向
（title0/content0/type=77）、OpenClaw 系教程（token 留空 + type=10 + ret=-6）。
**低星小仓库的 API 记录常比大项目封装更有参考价值。**
