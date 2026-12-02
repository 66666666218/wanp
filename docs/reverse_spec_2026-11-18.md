# 接口逆向规格（2026-11-18）

> 目的：把三平台的**线上真实报文**写成可直接照抄的规格，而不是"代码里大概这么写"。
> 每条都标**证据等级**：
> `实测` = 今天用真号/匿名打过并记录响应；`代码` = 本仓现有实现（曾实发成功）；
> `公开实现` = 在跑的开源实现逐字节核对。

---

## 1. 知乎

### 1.1 通用形态（实测）

| 项 | 值 |
|---|---|
| 域 | 读/回答/评论：`www.zhihu.com`；文章写链：`zhuanlan.zhihu.com` |
| UA | 存档的 PC Chrome UA（勿用默认 python-requests） |
| 必需 cookie | `z_c0`（登录态）、`d_c0`（签名原文必需）、`_xsrf`（zhuanlan 写） |
| XHR 头 | `x-requested-with: fetch`、`Accept: application/json, text/plain, */*` |
| Referer | 回答：`/question/{qid}`；文章：`/write`；读回答：`/answer/{aid}` |

`d_c0` **不由匿名访问发放**（实测匿名首页只给 `_zap` / `_xsrf` / `BEC`），
必须从已登录会话里取。

### 1.2 `x-zse-96` 签名（实测）

```
原文 = [ "101_3_3.0", path?query, d_c0, body(≤4096B), x_zst_81 ].filter(Boolean).join("+")
哈希 = md5(原文)
签名 = "2.0_" + encrypt(哈希)      # encrypt 带随机 IV，同一输入每次结果不同
请求头 = x-zse-93: 101_3_3.0 , x-zse-96: 签名
```

- `path` 含 query（如 `/api/v4/answers/123/voters?limit=1&offset=0`）。
- body 超过 4096 字节**不进原文**。
- 实现：`tools/zhihu_sign.js`（调官方 bundle，Node 内算）；Python 侧 `zhihu_draft.sign()`。
- 服务端是**解密验证**，不是重算比对 —— 所以"确定性重实现"不等价。

实测对照（同一 GET `/api/v4/articles/2104205159370965388`）：

| 条件 | 响应 |
|---|---|
| 有 `d_c0` + 正确签名 | 403 `{"need_login":true,"redirect":".../account/unhuman?type=U4E3Z1"}` |
| 有 `d_c0` + 签名里 `d_c0` 被改 | 同上（unhuman 闸在签名校验之前） |
| 有 `d_c0` + 不带签名 | 403 `{"message":"请求参数异常，请升级客户端后重试。","code":10003}` |
| 完全匿名 | 403 `code=10003` |

⇒ **`10003` = 签名墙；带签名后错误从 `10003` 变成 `unhuman`，说明签名这一层过了**，
后面是账号/身份维度的人机验证闸。

### 1.3 读接口

| 端点 | 签名 | 实测 |
|---|---|---|
| `GET /api/v4/answers/{aid}/voters?limit=1&offset=0` | 免签 | 匿名 200，`paging.totals`=点赞数 |
| `GET /api/v4/answers/{aid}/comments?limit=1&offset=0` | 免签 | 匿名 200，`paging.totals`=评论数 |
| `GET /api/v4/answers/{aid}` | 免签 | 200 |
| `GET /api/v4/search_v3?…` | 免签 | 200 |
| `GET /api/v4/me?include=account_status` | 免签 | 带 `include` 才回 `account_status` |
| `GET /api/v4/articles/{id}` | **需签** | 匿名 `403 code=10003` |

### 1.4 写接口（逐条报文）

**① 建草稿**（`代码`，实发成功）

```
POST https://zhuanlan.zhihu.com/api/articles/drafts
Content-Type: application/json
x-requested-with: fetch
x-xsrftoken: <cookie 里的 _xsrf>
{"title":"…","delta_time":<秒>,"can_reward":false}
→ 200 + {"id":<draft_id>, …}
```

**② 写正文**（`代码`）

```
PATCH https://zhuanlan.zhihu.com/api/articles/{draft_id}/draft
{"content":"<p>…</p>","table_of_contents":false,"delta_time":<秒>,"can_reward":false}
→ 200 + 0 字节（空体=成功，别当失败）
```

**③ 发布草稿**（`代码`）

```
PUT https://zhuanlan.zhihu.com/api/articles/{draft_id}/publish
{}
→ 200 + state/url
```

**④ 发回答**（`代码`，需签名）

```
POST https://www.zhihu.com/api/v4/questions/{qid}/answers
x-zse-93 / x-zse-96（path 参与签名）
{"content":"<p>…</p>","reshipment_settings":"allowed",
 "comment_permission":"all","table_of_contents_enabled":false}
→ 200 + 回答对象；已答过 → duplicate
```
`comment_permission` 只认 `all`，传 `anyone` 直接 400（与文章的 `anyone` 不同域两套值）。

**⑤ 评论 / 顶帖**（`代码`，需签名）

```
POST https://www.zhihu.com/api/v4/comment_v5/{answers|articles}/{aid}/comment
{"content":"…","reply_comment_id":"0"}      ← "0" 必带，否则 400
→ 200 + 评论对象
```

**⑥ 删评论**：`DELETE /api/v4/comments/{cid}` → 204 空体（需签名）
**⑦ 改自己的回答**：`PUT /api/v4/answers/{aid}` → 200 空体（需签名）

### 1.5 失败码语义

| 码 | 含义 | 处置 |
|---|---|---|
| `10003` | 缺签名/签名不合法 | 补签名，不是账号问题 |
| `40352` | 接口级降权（unhuman） | 账号维度，退避 + 人工 |
| `40353` | App 域未登录 | App 域无匿名通道 |
| `4041 ResourceNotFoundException` | 资源不存在（草稿/文章 id 错） | 判据正常，不是风控 |
| `2015` | content/publish 在签名校验前就拒 | 该口不可用，已弃 |

### 1.6 unhuman 的边界（今日新增，重要）

用不存在的 draft id 打 `PUT zhuanlan.zhihu.com/api/articles/9999999999999999/publish`：

```
#5 cookie → HTTP 404 {"error":{"message":"文章未找到","code":4041,
                          "name":"ResourceNotFoundException"}}
```

而同一个号打 `www.zhihu.com/api/v4/articles/{id}`（带签名）是
`403 unhuman?type=Q8J2L3`。

⇒ **unhuman 作用于 `www` 域 v4 接口，`zhuanlan` 域写路由没有被拦**
（至少没有在边缘就 403）。这条一直没人验证过，而它决定了"文章链还能不能用"。
注意 404 也可能发生在鉴权之前，所以它证明的是"没被 unhuman 拒在门口"，
不等于"一定发得出去"——真要确认得建一次草稿（有副作用，未做）。

---

## 2. 贴吧

### 2.1 传输与签名

```
POST https://tiebac.baidu.com/c/c/thread/add?cmd=309730&format=protobuf   # 主题帖
POST https://tiebac.baidu.com/c/c/post/add?cmd=309731&format=protobuf     # 回帖
Content-Type: application/x-www-form-urlencoded（body 为 protobuf 二进制）
User-Agent: bdtb for Android 22.12.1.0
```

- `tbs`：`client._init_tbs()` 拿（本机实测 26 字符）。
- `sign`：参数按 name 排序拼 `k=v` + 盐 `tiebaclient!!!` 后 md5，由 aiotieba 的
  `pack_proto_request` 算；我们只负责组 protobuf。
- `_BSK` **只属于网页端** `add_pc`，App 协议全程不要。
- `cuid / cuid_galaxy2 / c3_aid / client_id`：设备标识，aiotieba 账号对象里带。

### 2.2 `CommonReq` 真实字段表（`公开实现`，逐条核对）

`1 ClientType(int) · 2 ClientVersion · 3 ClientId · 5 PhoneImei · 6 from ·
7 cuid · 9 model · 10 BDUSS · 11 tbs · 12 netType(int) · 23 sign ·
24 pversion · 25 OsVersion · 26 brand · 30 stoken · 31 zId ·
32 cuidGalaxy2 · 35 c3Aid · 54 androidId · 62 userAgent`

我们现在只发 `1/2/3/7/9/10/11/25/32/35`。缺 `5/6/12/24/26/31` —— 主题帖能过，
但形态上不是一台完整的 App 设备，属于可补项而非阻断项。

### 2.3 `309730` 主题帖（`代码`，实发成功 tid=11189458738）

```
DataReq{
  common=1(msg), tbs=4, anonymous=6("0"), content=19, fid=26(string),
  kw=27, is_hide=29("0"), title=38, is_ntitle=41("1"/"0")
}
外层 = AddThreadReqIdl{ data=1 }
```

### 2.4 `309731` 回帖 —— **本次逆向打通**（`实测`）

**字段表**（`Dilettante258/tieba.js` @db48716 `src/generated/AddPostReqIdl.ts` 逐字节核对）

| 号 | 字段 | 号 | 字段 |
|---|---|---|---|
| 1 | common(msg) | 30 | **kw** |
| 6 | anonymous | 31 | isBarrage |
| 7 | canNoForum | 32 | barrageTime |
| 8 | isFeedback | 44 | **fromFourmId** |
| 9 | takephotoNum | 45 | **tid** |
| 10 | entranceType | 51 | isAd |
| 16 | vcodeTag | 55 | postFrom |
| 18 | newVcode | 58 | nameShow |
| 19 | content | 60 | isPictxt |
| 26 | fid | 64 | showCustomFigure(varint) |
| 28 / 29 | vFid / vFname | 67 | isShowBless(varint) |

**原来的错**：老代码发 `tid=16`、`kw=27`。
- 16 在 AddPost 里是 **`vcodeTag`**（真机固定 "12"）→ tid 被塞进验证码版本位；
- 27 不是 DataReq 的字段 → kw 落空；
- 真正的 `tid=45`、`fromFourmId=44` **从来没发过** → 服务端不知道回哪个帖。

这就是 `errno=300000` 的全部原因。"tid 放 16/17 都试过"注定失败：两个位置都不对，
每次尝试只是一次噪声。

**正确报文**（实测成功）

```
DataReq{
  common=1, anonymous=6("0"),
  canNoForum=7("0"), isFeedback=8("0"), takephotoNum=9("0"),
  entranceType=10("0"), vcodeTag=16("12"), newVcode=18("1"),
  content=19, fid=26(string), kw=30, isBarrage=31("0"),
  fromFourmId=44(fid), tid=45(string), postFrom=55("3"),
  isPictxt=60("0"), showCustomFigure=64(0), isShowBless=67(0)
}
```

**实测结果**（#4 飞鱼知州，回自己的帖子 tid=11198522902）

```
响应 1079 字节 → {'errno': 0, 'errmsg': '', 'tid': '11198522902',
                  'pid': '154155697222', 'msg': '发送成功'}
```

再用协议读回帖子：

```
pid=154155697222  floor=3  author_uid=5723515377
text='补充一点，后面有新资料我会继续更新。'
```

⇒ 不是假成功：楼层真实存在、作者是本号。**回帖从此不需要浏览器。**

字段号已按此表合并进 `tools/tieba_publish.py: build_add_post()`（老实现是错的，
不是"参数位置没试对"）。合并后又用 `reply_sync()` 复测一次：
`{'errno': 0, 'pid': '154155702548', 'msg': '发送成功', 'ok': True}`。

### 2.5 贴吧失败码

| errno | 含义 | 处置 |
|---|---|---|
| 缺省/0 | 成功（proto3 不编码 0） | 必须同时拿到 pid/tid |
| `300000` | 未知错误（本次查明=报文缺 tid） | 修报文，不是风控 |
| `224011` | 写动作要验证码 | 出口级，`retry-later`，不罚号 |
| `-100` / "未登录" | 登录态失效 | expired |

---

## 3. 微博

### 3.1 域分工（`代码`，多次实证）

- **写** → `weibo.com/ajax/*`（PC 域）；`m.weibo.cn` 的写接口对桌面 cookie 恒
  `errno=100006 请求非法`，别再调参。
- **读/采集/养号** → `m.weibo.cn/api/*`（游客可读）。

### 3.2 发帖报文

```
POST https://weibo.com/ajax/statuses/update
Content-Type: application/x-www-form-urlencoded
MWeibo-Pwa: 1
X-XSRF-TOKEN: <会话 jar 里的 XSRF-TOKEN>
Referer: https://weibo.com/

content=…&visible=0&share_id=&vote=&media=
```

字段名是 **`content`**（不是 `text`，更不是 `st`）。`fp`（设备指纹）实测可不带。
成功 = 响应里带 `id`。

### 3.3 CSRF 有两份（`实测`，零副作用判据）

| 取值 | 结果 |
|---|---|
| cookie 串正则里的 24 字 | 403 `invalid csrf token` |
| **会话 jar 里的 `XSRF-TOKEN`** | 400 `内容不能为空`（已过 CSRF） |

判据：拿空内容打端点，`400` = CSRF 通、`403` = 令牌错。
jar 里的 `X-CSRF-TOKEN`（52 字）看着更像令牌，**是错的**。

### 3.4 评论 / 删除

```
POST /ajax/comments/create     id={mid}&comment=…
POST /ajax/statuses/destroy    id={mid}
```

### 3.5 失败码

| 表现 | 含义 |
|---|---|
| `ok:0` + `10022/10023` | 限流（接退避） |
| `100006` | 移动域写接口非法（换域） |
| 403 `invalid csrf token` | 令牌拿错那份 |

---

## 4. 复现脚本

```bash
# 知乎：签名/免签/unhuman 边界/zhuanlan 写门禁（只读 + 零副作用）
env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 \
    tools/_reverse_zhihu_spec.py

# 贴吧：309731 报文构造（不发）
env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 \
    tools/_reverse_tieba_post.py --account 4 --tid 11198522902
# 贴吧：真发验证（发在自己的帖子上）
… 同上 --confirm
```

---

## 5. 还没验证的（别当成已知）

1. ~~知乎 **建草稿**在 #5（unhuman 态）下能否成功~~ → **已验（19:22）：能。**
   建稿 → 写正文（200+0 字节）→ 删稿（200）全通。见 §6.1。
2. 微博 App 端 `s` 签名（本次未涉及；写操作走 PC 域已够用）。
3. 贴吧 `CommonReq` 缺的 6 个设备字段补上后是否降低验证码率（未 A/B）。
4. 贴吧 `309730` 的 `kw=27` 是否真被服务端忽略（主题帖能发，但字段号与
   AddPost 不同族，值得按同一份 proto 复核）。

---

## 6. 收口（19:30 更新）：三条“以为通不了”的路

### 6.1 知乎 unhuman 的真实边界：**读被封，写没封**

同一时刻、同一个 #5：

| 请求 | 结果 |
|---|---|
| `GET /api/v4/me?include=account_status` | **200**（昵称/uid 正常） |
| `GET /answers/{aid}`、`/voters`、`/comments`、`/questions/{qid}`、`search_v3`、`articles/{id}` | **全部 403 unhuman**（带不带签名都一样） |
| `POST /api/v4/questions/{qid}/answers` | **200**（19:10 真实发布成功，post#20） |
| `POST zhuanlan…/articles/drafts` → `PATCH …/draft` → `DELETE` | **全 200**（19:22 实测） |

⇒ 前一天的结论“unhuman 是账号维度、读写全废”**只对了一半**：它压的是
**www 域 v4 的读接口**，写链路（回答、草稿、正文、删除）完全正常。

这条修正直接改变了处置方式：

- 不该把号按“废了”处理（改 state 会自断一条还能跑的写通道）；
- 也不该继续用它的 cookie 去读（每次都是负面互动）；
- 正确姿势 = **账号身份退避 6h，探活改匿名**（赞数/评论数是公开数据，
  匿名读得到），见 `survival.check_post` + `AccountHub.mark_unhuman`。

另一个实测细节：**同一个匿名会话连续打两个读接口，第二个必被 unhuman**
（单独冷会话打是 200）。这是频率形态，不是权限 —— 两次探测之间已加
1.2~2.8s 抖动。

### 6.2 贴吧 `309731` 之外的第二个坑：点赞

`/c/c/agree/opAgree` 是**表单**接口（不是 protobuf），签名由 aiotieba
`pack_form_request` 负责。历史“7 次全失败、一律 300000”的真因是：

```
agree(tid)                → (300000, '未知错误')      # content_type=3，话题赞
agree(tid, pid=<楼层 id>)  → Succeeded               # content_type=1，赞楼层
```

- `pid` 是**楼层 id**（19 位），不是楼层号；拿楼层号会得到
  `3280005 您点赞的贴子不存在`；
- 主楼（floor ≤ 1）的 pid 不能走“赞楼层”，同样回 3280005；
- `3280001 您已经点过赞了` / 3280005 都是**业务否**（说明签名、tbs、通道
  全对），必须换一层重试，**不许抛给 `AccountHub.from_error` 罚号**。

### 6.3 微博点赞：`st` 令牌 + `ok` 判据

```
GET  https://m.weibo.cn/api/config          → data.st（6 位，会轮换）
POST https://m.weibo.cn/api/attitudes/create
     id={mid}&attitude=heart&st={st}
     X-Requested-With: XMLHttpRequest / MWeibo-Pwa: 1
→ {"ok":1,...}  成功
→ {"ok":-100,...} 这份 cookie 在移动域不认（要重新登录）
```

两个坑：**`st` 必带**；**成功判据是 `ok==1` 而不是 HTTP 200** —— 这个接口
出错照样回 200，只看状态码会把“没赞上”记成“赞了”。

注意 PC 域没有点赞口（`weibo.com/ajax/statuses/like` → 404），点赞与
发帖的域分工是相反的，别照发帖那套搬。

### 6.4 各接口最终状态

| 平台 | 接口 | 状态 |
|---|---|---|
| 知乎 | 发回答 / 草稿链 / 发布 / 评论 / 删评论 / 改回答 | ✅ |
| 知乎 | 内容读（voters/comments/answers/search/articles） | ⚠️ #5 被 unhuman，改匿名采集 |
| 知乎 | `articles/{id}` 探活 | ✅ 签名 GET（0.5s），不再起浏览器 |
| 贴吧 | 发主题帖 309730 / **回帖 309731** / **点赞 agree** | ✅ |
| 贴吧 | 签到 / 关注 / 搜索 / 翻页 / 看评论区 / 逛主页 | ✅ |
| 贴吧 | 楼中楼回复（`quote_id`/`sub_post_id`/`reply_uid`） | 未接（养号不需要） |
| 微博 | 发帖 / 评论 / 删 / **点赞** / 翻页 / 浏览 / 搜索 | ✅ |

## 7. 补完（21:00 更新）：点赞 / 转发 / 关注

上一节收口时还剩三个"未通"的写接口。这一轮全部打通，且都实测过。

### 7.1 知乎点赞（历史 0/8 → 通）

**真因不是端点坏了，是没签名。** `POST /api/v4/answers/{aid}/voters` 是写
接口，要 `x-zse-96`；裸 cookie 打过去是 HTTP 500 空响应体 —— 那个 500
被读成了"端点结构性不可用"，于是 catalog 里一直摘着 like。

```
POST /api/v4/answers/2034598257951772697/voters
body {"type":"up"}
→ 200 {"success":true,"reaction_state":true,"reaction_count":36,
        "is_upped":true,"voting":1,"heavy_up_result":"reviewing"}
```

`reaction_count` 35→36，是真赞上了。三个细节：

- **判据是 `success`，不是状态码**：这套接口出错也回 200。
- `heavy_up_result:"reviewing"` 是"重赞进审"，赞已经记上，**不是失败**；
  别为了"确认"再补一次写请求，那才是刷量形态。
- 签名原文含 body：`sign(path, d_c0, '{"type":"up"}')`，body 少一个字符
  服务端就验不过。

改在 `ZhihuAdapter._like`；`warm_catalog` 恢复 `like`（素材池本来就是
`/answer/` 收窄的，与 page 同池）。

### 7.2 微博转发（未实现 → 通）

```
POST https://weibo.com/ajax/statuses/repost
form: id=<mid> & comment=<转发语> & is_repost=1 & is_comment=0
→ 200 {"statuses":{"id":5366709183846136,"text":"…","created_at":…}}
```

与评论是**两套端点两套字段**：评论走 `ajax/comments/create` + `comment`；
转发走 `ajax/statuses/repost` 且**必须带 `is_repost=1`**，否则会被当成
"评论并转发"里的纯评论，转发本身不成立。判据 = 响应里有 `statuses.id`。

改在 `WeiboAdapter.repost`。

### 7.2b 微博收藏（2026-11-27 真号抓包打通）

浏览器点他人微博 `∨ → 收藏`，抓到的请求：

```
POST https://weibo.com/ajax/statuses/createFavorites
form: id=<数字 mid>                      # x-www-form-urlencoded
header: X-XSRF-TOKEN（走 _post_json 的 jar 优先 + 自愈）
→ 200 {"status":{...,"id":5369823418908910,"favorited":true,...}}
随后 GET https://weibo.com/ajax/favorites/tags → {"ok":1,"fav_total_num":2}
```

- 判据 = `status.favorited is True`，**不是 200**（写接口出错也回 200，与
  转发 `statuses.id` / 点赞 `ok` 同一类坑）。
- 与点赞/转发**不同族别**，别互抄参数。端点/字段无需 `is_repost`。
- **只认数字 mid**：采集库 `origin_url` 全是 mblogid（`RtjrYyX6n`）。正规
  解法是同一公开读接口 `GET m.weibo.cn/statuses/show?id=<mblogid>`（带 cookie）
  → `data.id = 5369823418908910`，与收藏报文一致。解析不出就跳过，不猜
  base62、不拿异常输入撞写接口。实现在 `WeiboAdapter._resolve_mid` /
  `WeiboAdapter.favorite`；抓包工具 `tools/_weibo_favorite_capture.py`。

**贴吧/知乎无收藏/转发接口**（贴吧客户端无此能力、知乎平台无此概念），
不硬接。转发虽已逆向，但它是**发帖级公开行为**（会新建公开博文），不进
养号池，保持为独立能力 `WeiboAdapter.repost()`，避免绕过内容门禁与 24h
名额口径。

### 7.3 关注 / 取关（未实现 → 三平台全通）

三个平台三套完全不同的形态：

| 平台 | 关注 | 取关 | 判据 |
|---|---|---|---|
| 知乎 | `POST /api/v4/members/{uid}/followers`（签名） | `DELETE` 同 URL | `follower_count` 1 / 0 |
| 微博 | `POST /ajax/friendships/create`，参数 **`friend_uid`** | `POST /ajax/friendships/**destory**`，参数 `uid` | 返回用户 `id`/`screen_name` |
| 贴吧 | `follow_forum(fname)` / `follow_user(uid)`（aiotieba） | `unfollow_forum` | `BoolResponse` |

两个**必须钉住**的坑：

1. **微博取关的拼写就是 `destory`**（微博自己的历史笔误）。写正确的
   `destroy` 返回 **HTML 404「你访问的地址不存在」**，极容易被读成
   "没有取关接口"，然后每次关注都变成不可撤销的写操作。已写进
   `tests/test_weibo_write_paths.py` 的守卫，防"好心纠正拼写"。
2. **微博关注/取关参数故意不对称**：关注 `friend_uid`（只传 `uid` 回
   400「参数错误」），取关 `uid`。

知乎的 `follower_count` 是**状态位**（我有没有关注他，0/1），不是粉丝总数
—— 判据按 1/0 走，别看 200 就当中。

### 7.4 现在的完整体检表

| 能力 | 知乎 | 贴吧 | 微博 |
|---|---|---|---|
| 发主题/文章 | ✅ | ✅ 309730 | ✅ |
| 发回答/回帖/评论 | ✅ | ✅ 309731 | ✅ |
| 点赞 | ✅ 签名 POST | ✅ agree(pid) | ✅ st + ok |
| 转发 | —（知乎无此概念） | — | ✅ |
| 关注 / 取关 | ✅ | ✅ | ✅ |
| 签到 | — | ✅ | — |
| 探活 | ✅（签名 GET / 匿名） | ✅ | ✅ |
| 养号 browse/page/search | ✅ | ✅ | ✅ |

**仍不算"通"的两类**（都不是接口问题）：

1. **#5 的读侧**：`www` 域 v4 内容读全 403 unhuman，只能人肉过
   `zhihu.com/account/unhuman`。写侧、关注、点赞全部正常。
2. **关注类动作没进养号池**：接口通了，但素材层没有 uid 来源
   （采集行只落 `origin_url`，没有作者 uid），排出来就是缺参跳过。
   要进池得先补"从详情页取作者 uid"的采集链路 —— 这是数据层的事，
   不是接口层。

---

## 8. 贴吧到底走哪套（网页协议 / App 协议）—— 含 21:20 的 UA 修正

用户问过"贴吧现在是网页协议还是 App"。准确答案：**App 协议是主路，
网页协议只剩浏览器兜底，且兜底已不是首选**。

### 8.1 分层现状

| 层 | 走什么 | 端点 / 凭据 | 代码位置 |
|---|---|---|---|
| 发主题帖 | **App 协议** | `POST tiebac.baidu.com/c/c/thread/add?cmd=309730&format=protobuf`，BDUSS + tbs + sign，**无 `_BSK`** | `tools/tieba_publish._publish_async` |
| 回帖 / 顶帖 | **App 协议** | `POST /c/c/post/add?cmd=309731&format=protobuf` | `tools/tieba_publish._reply_async` |
| 读帖 / 搜索 / 探活 | **App 协议** | aiotieba `Client`（`/c/f/pb/*`，表单 + sign） | `TiebaAdapter._client` |
| 养号（签到/点赞/关注/浏览） | **App 协议** | 同上（aiotieba 的 `agree`/`sign_forum`/`follow_forum`…） | `TiebaAdapter.warm` |
| 发帖 / 回帖兜底 | **真浏览器** | `open_session` + 页面自己生成 `_BSK` | `TiebaAdapter._publish_in` / `comment` 尾部 |

要点：**网页协议（`/f/commit/thread/add` + `tbs` + 表单签名）没有实现，
也建议不要再实现**。新版网页发布带 `_BSK` —— 页面 JS 采集 34 项浏览器行为
特征（鼠标轨迹、时序等）后与 tbs 异或再 base64。它不是签名算法，复算出来
也过不了。浏览器这条路的正确用法是"让页面自己算 `_BSK`"，我们只负责像人
一样操作。

### 8.2 21:20 修掉的破绽：读侧 UA 一直在自报库名

`aiotieba` 建 `HttpCore` 时给 **`app` / `app_proto` / `web` 三套 header 的
`User-Agent` 全填 `aiotieba/<version>`**（`core/http.py:52/60/69`）。

之前只有写路径改过 —— `tools/tieba_publish._send` 里手写
`core.app_proto.headers["User-Agent"] = APP_UA`。也就是说：

- **写**（发帖/回帖）：真机 UA `bdtb for Android 22.12.1.0` ✅
- **读**（探活/搜索/读帖/点赞/关注/签到）：`aiotieba/4.8.2` ❌

一个账号一天里绝大部分请求是读。等于"干活时穿工装、踩点时挂工牌"，
而这恰恰是风控最容易固定的一条特征：**同一个 BDUSS 的请求头在
`aiotieba/4.8.2` 和 `bdtb for Android` 之间来回跳**，两种形态都不自然。

改法（单一收口，别再出现"第 N 个地方忘了改"）：

- `vendor/_compat.py` 新增 `APP_UA` / `WEB_UA` / `aiotieba_ua(client)` /
  `aiotieba_session(bduss, stoken, proxy_url)`。
- `aiotieba_session` = `Client(...)` + `__aenter__` + patch UA + yield。
  **patch 必须在 `__aenter__` 之后**：`HttpCore` 是那时才构造的，
  在 `__init__` 后动 `_http_core` 只会摸到 `None`（有单测钉住）。
- `app` / `app_proto` → `bdtb for Android 22.12.1.0`；
  `web` → 浏览器 UA（`tieba.baidu.com` 域配 App UA 是另一种不自洽）。
- 5 个调用点全部改为 `aiotieba_session`：`TiebaAdapter._client`、
  `tieba_publish`（发帖/回帖/CLI 自检 ×3）、`vendor/tieba_search`、
  `vendor/tieba_metrics`。
- `tools/tieba_publish.APP_UA` 改为从 `_compat` import（两份字面量迟早会漂）。

实测（21:17，匿名出口，只读零副作用）：

```
UA app      = bdtb for Android 22.12.1.0
UA app_proto= bdtb for Android 22.12.1.0
UA web      = Mozilla/5.0 (Windows NT 10.0; Win64; x64) …Chrome/131…
search_global('考研', rn=5) → 5 条
get_posts(11206947540)      → 5 层，forum=广东海洋大学
```

改 UA 后读接口照常返回，说明这不是"靠伪装才通"的通道，只是把不该露的
指纹收回去了。

### 8.3 还剩什么没做（诚实清单）

1. **HTTP/2 追不平**。aiohttp 不支持 h2，而真机 OkHttp 是 `h2`。这不是伪装
   问题，是传输层能力问题，不换客户端补不上（换客户端 = 重写 aiotieba 的
   net 层）。详见 8.4。
2. **`_BSK` 仍然只能由浏览器生成**。所以浏览器兜底不能删，只能降为兜底。
3. **App 域风控比网页更严**这条结论对知乎成立，对贴吧不成立：贴吧 App 协议
   （`cmd=309730/309731`）本身就是唯一稳定可用的写通路。

### 8.4 TLS 层：从「声明只支持 TLS1.2」到「1.3 + Chrome cipher」（21:55 追加）

#### 病因

`aiotieba` 在 `Client.__aenter__` 里把 SSLContext 写死成
`minimum_version=TLSv1.2, maximum_version=TLSv1.2`：

```python
ssl_context = ssl.SSLContext(
    ssl.PROTOCOL_TLS_CLIENT,
    check_hostname=False, verify_mode=ssl.CERT_NONE,
    minimum_version=ssl.TLSVersion.TLSv1_2,
    maximum_version=ssl.TLSVersion.TLSv1_2,   # ← 只支持 1.2
)
```

也就是说贴吧**全通道**（读+写）在 ClientHello 里声明"我只支持 TLS 1.2"。
2026 年还在只支持 TLS1.2 的客户端，在真实流量里几乎不存在。

#### 实测三组（`tools/_probe_tls_ja3.py`，本机出口）

| 组 | 协商版本 | JA4 | cipher | 扩展 | ALPN |
|---|---|---|---|---|---|
| aiotieba 现状（1.2 fixed） | 771 (TLS1.2) | `t12d148` | 14 | **8** | — |
| 拟改（1.2~1.3 + Chrome cipher） | 772 (TLS1.3) | `t13d1711` | 17 | 11 | — |
| curl_cffi `chrome131`（知乎/微博用） | 772 | `t13d1516h2` | 16 | 18 | h2 |

#### 改法与两个坑

`vendor/_compat.py` 新增 `tieba_tls_context()` + `aiotieba_tls(client)`，
在 `aiotieba_session` 里紧跟 `aiotieba_ua` 调用。

**坑一：换 `connector._ssl` 完全无效。** aiohttp 的
`TCPConnector._get_ssl_context` 第一优先级是 **`req.ssl`**，而 aiotieba 每个
请求都是 `ClientRequest(..., ssl=False)` ⇒ 直接命中模块级单例
`_SSL_CONTEXT_UNVERIFIED`，connector 上那份根本轮不到。必须从请求对象下手。
`req2res` 是所有请求的唯一收口（`send` 内部也调它），所以 patch 它。

**坑二：`request.ssl` 是只读 property。** 第一版写 `request.ssl = ctx`，
赋值抛 `AttributeError`、又被 `except Exception: pass` 吞掉 —— 伪装静默失效，
而接口照常 200。只有把 `req.ssl is ctx` 打出来才看得见。改成 `request._ssl`，
并且**失败必须留痕**（`_warn_tls_once`，只报一次）。**静默失败比报错贵。**

#### 实测结果（真请求）

```
request._ssl 已是我们的 ctx: [(True, MAXIMUM_SUPPORTED, 17)]
search_global('考研', rn=3) → 3 条
get_posts(...)              → 6 层，forum=考研
```

#### 老实说收益

扩展集仍只有 11 个（Chrome 18 / OkHttp 更多），JA3 的 extension 段是
OpenSSL 决定的，改不掉。所以这次修的是**"别声明过时能力"**，不是"变得像真人"。
真要像，只剩换客户端（curl_cffi 接管贴吧通道）或走浏览器 —— 前者要重写
aiotieba 的 net 层与全部 api 层的 request 构造，后者等于放弃协议路的性能。
**当前判断：不值。** 贴吧当前无一条通道是因为 TLS 被拒的。


---

## 9. 关注动作进养号池（22:05 追加）

上一轮把"关注"接口打通了，但动作没进池。查下来是**两层**问题：一层是真的
字段错位，一层是**一个错误的结论卡了这条链路一个月**。

### 9.1 被误判的"没有 uid 来源"

2026-10-22 摘掉知乎/微博 follow 时写的理由是：

> 关注要的是**用户 uid**，而微博的采集行只有 mid（`m.weibo.cn/detail/{mid}`
> 末段），uid 在数据模型里没有来源 —— 关注一个 mid 等于关注错对象。

实际上 `source_posts.author_uid` 一直在，采集率 **100%**：

| 平台 | source_posts | 有 author_uid | forum_name |
|---|---|---|---|
| 知乎 | 457 | 457 | — |
| 微博 | 205 | 205 | — |
| 贴吧 | 4186 | 4186 | 4186 |

微博那份就是纯数字 uid（`5997404933`），正是 `friendships/create` 要的
`friend_uid`。当初只看了 `origin_url`，没看这一列。

> 这是本次最值得记的一条：**"没有这个数据"和"我没去看这一列"长得一模一样。**

### 9.2 字段错位（这条是真的）

`WarmAction` 里三种参数各管一段：`forum` = 吧名（贴吧关注用）、
`target` = 帖子/回答/微博 id、`payload` = 关键词。而 warmer 以前把 follow
的资源塞进 `forum`，适配器读的却是 `target` ⇒ 打出去的 URL 是
`api/v4//followers`（空路径段）、`friendships/create?friend_uid=`（空参数）。

现在 warmer 按平台分开填：微博 `target=数字 uid`、贴吧 `forum=吧名`。

### 9.3 贴吧的 follow 从来没执行过

`account_profiles.target_pool` 两个号都是 `'[]'`。而 `pick_actions` 有
"没素材就换 search"的降级 ⇒ 贴吧 follow **每轮都被静默换掉**，日志里连一条
失败都看不到。

改成两级来源：

1. 优先 `targets` 表里**已经在发帖的吧**，并按画像 `domain` 收窄
   （`kind='forum'`、`banned=0`、`domain == 账号画像领域`）；
2. 空则回退 `source_posts.forum_name`，但仍要过领域关键词闸。

为什么要过领域闸：`forum_name` 的采集范围比发帖范围宽，实测混进
「大地影院」「都来追剧」「八维学院」这类影视/培训杂吧 —— 一个考研资料号
去关注大地影院，**比不关注更可疑**。

实测（#4 贴吧，`domain=考研资料`）：

```
关注素材 → ['徐州工程学院', '长江大学', '河南理工大学', '八维学院']
```

全是高校吧，语义成立。

### 9.4 知乎为什么还是不接

`author_uid` 对知乎存的是 **url_token**（`mark-7-75-63`），而
`ZhihuAdapter._member_action` 的路径 `/api/v4/members/{uid}/followers`
只认**数字 id**（实测过的就是纯数字）。塞 token 会被适配器拒成 `False`
—— 那就是"排出来必失败的动作"（第 7 轮的坑：失败日志把自己人的排查方向
带偏）。

要接得先补一步 `GET /api/v4/members/{url_token}` 拿 `id`，而 #5 现在读侧
unhuman，多打一次读接口只会更糟。**留到数字 id 有来源时再说。**

### 9.5 落地与实测

- `warmer.pick_follow_uids()` / `pick_follow_forums()`：素材来源 + 按
  `WarmLog` 去重（已成功关注的不再排，避免"反复关注/取关同一人"的刷量形态）
- `pick_actions`：`follow_ready = bool(follow_forums or follow_uids)`，
  进池/降级/收尾三道门共用同一个值
- `WeiboAdapter.warm` 补 follow 分支（读 `target`，非数字直接跳过、不发请求）
- `WeiboAdapter.warm_catalog` 加回 `follow`；知乎 catalog 仍不列（有测试守住）

真实库只读采样（每个账号跑 40 轮 `pick_actions`）：

| 账号 | 平台 | follow 排到 | 参数样例 |
|---|---|---|---|
| #3 | weibo | 15/40 轮 | `target=6960554391`,`forum=''` |
| #4 | tieba | 12/40 轮 | `target=''`,`forum='徐州工程学院'` |
| #1/#2/#6 | zhihu | 0（banned）/catalog 不含 | — |

`tests/test_warm_follow.py` 15 项：素材池平台隔离、已关注去重、失败不算已关注、
贴吧按 domain 收窄、关停目标位不关注、`forum` 不许顶替 `target`、非数字不猜。

---

## 10. GitHub 经验复核（22:30）

用户问"GitHub 上是否找到了有用的经验"。把之前记的来源逐条**回到现场复核**了一遍
（不是复述旧笔记），结论分三类：真能落地的、只能佐证的、以及**看起来有用但会
把你带偏的**。

### 10.1 真能落地的

| 来源 | 经验 | 落地位置 |
|---|---|---|
| `baifengbai/ZhihuCrawler`（多个 fork 同文） | 知乎 unhuman 有**接口级申诉**：`GET/POST /api/v4/anticrawl/captcha_appeal`，GET 回 `img_base64`，POST 交 `{"captcha": "..."}`，header 要 `x-xsrftoken`（jar 里的 `_xsrf`） | 新增 `tools/zhihu_unhuman.py` |
| `WncFht/agent-basic-skill` 的 `pitfalls.md` | 知乎三层风控要分开定位：`zse-ck` WAF 挑战（403 + 650B JS）、`x-zse-96` 签名（10003）、`z_c0` 登录态；**40352 / `/account/unhuman` = 人机验证**，匿名约 50 请求后全端点 40352 = **IP 级** | 与我们的实测口径对齐（我们的 403 是**账号维度**：`/me` 200、写入 200，只有内容读 403 —— 不是出口问题，这条区分很关键） |
| `Nekomeow114/dsh-tieba-dive` | 贴吧 App 协议回帖的工程约束：正文 4~400 字、**不支持链接**、同一帖一天只回一次；楼中楼是同一个 `cmd=309731` 但字段换成 `quote_id + sub_post_id + reply_uid` | 对照我们的 `comment()`：字数/链接目前没有硬闸，见 10.3 |
| 同上 | 它做过一次对照实验：**同一凭证同一请求头，curl 返回 `is_login:1`，Node `fetch`(undici) 返回 `is_login:0`** —— 即贴吧会按 TLS/HTTP 栈判登录态 | 直接佐证 21:55 那次 TLS 改造（`tieba_tls_context`）不是"洁癖"，是登录态判据之一 |
| `trudbot/tieba-cli` | 点赞的 `obj_type`：**1=楼层、2=楼中楼、3=主帖**；`210009` = 缺 `post_id`，`110003` = 服务端业务失败（帖子状态/审核/权限） | 解释了我们历史 `300000`：不带 `pid` 走的是**主帖赞**分支而不是"参数少了"，与"楼层赞"是两条路；我们保持"带 pid 赞楼层"是有意的（见 10.3） |
| 微博多份第三方实现（`openweb` 系列） | ①`unfollow` 端点是 `friendships/destory`（**微博自己的拼写错误**，写 `destroy` 回 HTML 404）；②关注参数 `friend_uid`、取关参数 `uid`，**故意不对称**；③**写操作只认数字 long mid，不接受 `mblogid`**（`Qyj0ifs0m` 那种） | ①②早就在代码里并写了守卫；③**这一条是新的**，给 `WeiboAdapter._like` 补了数字闸（`repost` 本来就有） |

### 10.2 只能佐证、不用改的

- `lexiforest/curl_cffi`：我们全程在用（`session_for` / `request_via`）。这次新工具
  也接到同一套会话上，**不裸 `requests`** —— 否则申诉请求自己先被 WAF 挡掉。
- `lumina37/aiotieba` / `rongyuio/aiotieba-go` / `clb-128258/tbclient.protobuf`：
  上一轮已用于核 `309730/309731` 字段号，本轮无新增。
- `Kaliiiiiiiiii-Vinyzu/patchright`、`daijro/camoufox`：**暂不采纳**。它们改的是
  浏览器引擎层指纹，而我们的浏览器只是**兜底路**（协议返回 `None` 才进）；
  换引擎要重跑整套页面脚本，收益不抵稳定性风险。

### 10.3 实测把两条"经验"证伪了

1. **`captcha_appeal` 治不了 #5。** `GET` 的 `redirect_url` 里带着真实封锁类型：
   #5 是 `type=imfrozen`（"帐号被系统检测到存在异常流量，已暂时被限制使用"），
   不是 `Q8J2L3` 那类爬虫挑战。实测三态：

   | 请求形态 | 结果 |
   |---|---|
   | 裸 JSON POST | `200` + `code 287「小程序暂不支持解封」` |
   | 补 `x-zse-93: 101_3_3.0` | `403` + `code 10001 请求参数异常`（= 要签名） |
   | 补**有效 `x-zse-96`** | 仍是 `200` + `code 287` |

   也就是说 287 不是"缺签名"，而是**该封锁类型不支持自助申诉**。官方通道只有
   两条：绑定手机**发短信**、**App 摇一摇 / 私信知乎小管家**。两条都不能自动化。

2. **"匿名 50 请求后 40352 = IP 级风控"对本案不成立。** 我们同一出口下匿名请求
   完全正常、带 #5 cookie 才 403，所以判据是**账号状态位**（`/me` 里
   `account_status`），不是出口信誉。这条区分很重要：搞错就会去换代理，而换代理
   对 #5 一点用没有。

### 10.4 顺带发现的自身缺口（未改，记下来）

- **贴吧回帖没有字数/链接闸**。第三方实现踩过的坑：正文 4~400 字、含链接容易被
  吧务/系统拦。我们 `plain_text()` 只做净化，没有长度与 URL 检查。建议上限与
  「正文含 `http` 直接判失败」两道闸进 `tieba_publish._reply_async`。
- **主帖赞（`obj_type=3`）没实现**。`aiotieba.agree` 内部在 `pid=0` 时就是
  `content_type=3`（主帖），理论上直接可做；但历史实测不带 pid 回 `300000`，
  在没弄清是"账号状态"还是"贴吧改版"之前不动 —— 楼层赞已经够用。

### 10.5 一句话总结

GitHub 上**没有**"绕过风控"的现成方案（搜到的都是换 IP、降频、人工过验证）。
真正能复用的是三样：**协议字段号**、**判据长什么样**、**别人踩过的具体报错**。
这一轮唯一新增的可执行能力（申诉通道）也止步于"知道该走哪条人工路"。

---

## 11. 微博 CSRF 瞬时失效的自愈（22:20）

盘点"现在能做什么"时发现任务 66（21:53）失败：`missing csrf token(errno=)`，
账号被记成 `unknown`。半小时后同号同 cookie 打同一端点，**空内容探测**
（零副作用）回 `400 微博内容不能为空` —— 说明 **CSRF 是过的**，令牌只是当时那一份失效了。

### 11.1 为什么会失效

`XSRF-TOKEN` 在 jar 里是短值（`d892d5`），PC 域会轮换。会话是**进程内缓存**
（`session_for` 按 UA+代理+cookie 指纹做 key），jar 只会被响应的 `Set-Cookie`
更新；一旦服务端单方面作废旧令牌，我们这边**无从知道**，于是每发一次都是同一个错。

### 11.2 处置：GET 首页重取令牌，重发一次

```
POST(旧令牌) → 响应 message 含 "csrf token" → GET https://weibo.com/（重下发 Set-Cookie）
             → 从同一 jar 取新令牌 → POST(新令牌)
```

三点约束（都写进测试）：

1. **只认 `csrf token`**。内容为空、`10022/10023` 限流都不是 CSRF，误判会白刷会话
   还把真原因盖掉。
2. **只重试一次**。刷两次令牌仍失败，说明 cookie 本身不完整，该人重抓。
3. **刷新必须走同一个 `session_for`**。key 里含 cookie 指纹 ⇒ 复用同一 CookieJar，
   `Set-Cookie` 才落得进去；换会话等于刷了个空的。

### 11.3 顺带看清的一个闭环

`unknown` 状态**会挡住发布**（`Gate` 只认 `healthy`），而洗白只有
`hub.report(True)` 一条路 —— 它由"养号一轮至少一个动作成功"触发。所以失败一次
之后账号会停到下一轮养号（最长 1 小时）。手动 `POST /api/pipeline/warm` 可立刻催。

实测：#3 browse 两条成功 → 约 2 分钟 state 回 `healthy` → 重排任务 66 真发成功
（`m.weibo.cn/status/5366730453160425`），这是 #3 自 11-14 以来第一条。

---

## 12. 知乎关注：一条被"一条误读的数据"锁了一个月的链路（11-19 01:20）

### 12.1 结论

`POST|DELETE /api/v4/members/{uid}/followers` 的路径段**三种形态全收**：

| 形态 | 样例 | 实测 |
|---|---|---|
| url_token | `mark-7-75-63` | ✅ POST 200 / DELETE 200 |
| 32 位 hash（内部 id） | `1cf067db91e7784669ac9fe95d7bd319` | ✅ |
| 老号纯数字 | `9999999999999` | ✅（这个号**真实存在**，见 12.2） |

实测记录（#5，2026-11-19 01:10）：

```
POST   /api/v4/members/mark-7-75-63/followers → 200 {"follower_count": 26}
DELETE /api/v4/members/mark-7-75-63/followers → 200 {"follower_count": 25}
```

⇒ 知乎 `follow` 已进养号池（warmer `pick_follow_uids` 对 zhihu 同样生效）。

### 12.2 两条错误结论是怎么来的

**① "路径只认数字 id"** —— 错。旧 `_member_action` 有一道 `if not uid.isdigit(): return False`，
把 url_token 全挡了。表现成"排了不执行"，**日志里连一条失败都没有**——
这是最难查的一类：不是报错，是静默。

**② "`follower_count` 是 0/1 状态位"** —— 错。11-18 用 `9999999999999` 做"假 uid 零副作用"
探针，POST 回 `{"follower_count":1}`、DELETE 回 `0`，于是被写成"关注=1、取关=0"。
而真相是：**这个 token 属于一个真实用户**（匿名 `GET members/9999999999999` →
200，`name="9999999999999"`），粉丝数恰好只有 1，所以我们关注→1、取关→0。
`follower_count` 一直是**对方的粉丝总数**。

⇒ 旧判据 `got != want`（want=1/0）会把**每一次成功**都记成失败：
关注一个 26 粉的作者，接口返回的是 26。

**这是"假 uid 探针"方法的固有风险**：拿"看起来不可能存在"的 id 去探，
命中了真实对象也看不出来。以后这类探针要么用**结构上必然不存在**的形态
（如 32 个 0 → 实测 404），要么先 `GET` 确认对象不存在。

### 12.3 现在的判据

```text
非 200 / 响应体带 error 键 / follower_count 不是 int  → 失败
200 + 无 error + int                                → 成功（记下粉丝数）
若能匿名读到动作前粉丝数 → 再比 POST +1 / DELETE -1（拿不到就跳过对比）
```

**为什么要前后对比，又不能硬依赖**：账号出口上的匿名读会被挡
（实测 `40353 need_login`，`type=U4E3Z1`，即 unhuman 通道），所以 `before`
线上通常是 `None`；一旦拿到就多一道硬证据。

**熔断**：403/401 一次就写进 `_ANON_BLOCKED`（按出口），本进程内不再试。
理由与 `AccountHub.mark_unhuman` 同一条——**对确定性拒绝重试 = 替它续期**。
进程重启清空，出口/账号换了自动恢复。

**不要为了拿 before 换裸机出口**：账号维度的动作配一条陌生 IP 读，
比"少一个对比值"更可疑。

### 12.4 顺带确认的事实

- 匿名 `GET /api/v4/members/{token}` 在**本机 IP** 上 200，在**#5 的出口**上 40353
  ⇒ 说明"匿名可读"是**按出口/游客身份**判的，不是全局开关。
- 知乎 `id` 与 `url_token` 是两套：`id` 是 32 位 hex，`url_token` 是
  `mark-7-75-63` 这种；接口两者都认，所以**不需要** url_token → id 的转换步骤。
- 关注动作留下的社交痕迹是**不可撤销**的（只能取关），所以素材仍然只从
  `source_posts.author_uid`（我们真在读的人）里挑，不凭空造 id。

### 12.5 回归

`tests/test_warm_follow.py` 新增 7 项：url_token 能进路径、三种形态、非法形态不发请求、
`follower_count=26` 是成功（旧 bug 守卫）、error 体是失败、无字段是失败、
warm 分支读 target 且 `forum` 不许顶替、403 熔断。全套 **162 项**通过。
