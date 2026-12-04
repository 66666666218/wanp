# -*- coding: utf-8 -*-
"""配置中心(pydantic-settings + .env)。

★ 设计原则:**风控参数是硬门槛,不是调优建议**。
   第 7 节那张表在这里落地成字段,默认值直接取自实测安全线。
   Agent(6.12 的决策层)在任何自主度级别下**都不得修改**这些值 —— 见 `FROZEN_RISK_FIELDS`。
"""
from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(ROOT / ".env"),
                                      env_file_encoding="utf-8",
                                      extra="ignore")

    # ---------------- 运行 ----------------
    app_name: str = "网盘资源矩阵系统"
    debug: bool = False
    log_level: str = "INFO"
    database_url: str = Field(default=f"sqlite:///{DATA_DIR / 'matrix.db'}")
    #: Web 控制台默认只监听回环 —— 防账号凭据外泄
    web_host: str = "127.0.0.1"
    web_port: int = 9006
    web_password: str = ""

    # ---------------- ★ 风控硬门槛(第 7 节) ----------------
    #: 发帖延迟区间(秒)。实际取值走**对数正态**,不是均匀分布
    delay_min: int = 60
    delay_max: int = 300
    #: 昼夜节律:凌晨 1-7 点延迟倍数区间
    circadian_min: float = 1.5
    circadian_max: float = 2.2
    #: 静默时段起点/终点(小时)。该区间基本不排发帖
    quiet_from_hour: int = 1
    quiet_to_hour: int = 7
    #: 周末活跃窗口更长、延迟更低
    weekend_relief: float = 0.8

    #: 单账号日发帖上限(超过显著增加封号风险)
    daily_post_limit: int = 5
    #: 知乎正文链模式(2026-11-06 风控复盘):body=正文原样放网盘链(旧,
    #   2026 知乎带外链内容折叠率>70%);profile_nav=正文无链,统一引导
    #   到"主页简介的资料站"(导航页由 tools/gen_nav_site.py 生成部署)
    zhihu_link_mode: str = "profile_nav"
    #: 贴吧/微博正文链模式(2026-11-06 平台风控调研):body=正文带链(旧);
    #   none=正文无链,统一引导主页/签名。依据:
    #   - 贴吧外链=机审秒删高危(仅百度自家域宽松),被删累积账号风险分
    #   - 微博官方量化阈值:一周 ≥2 条导流博文 → 24h 黄条降曝光,
    #     月 ≥3 条 → 额外 48h 黄条(微博电商 2023-07 公告)
    tieba_link_mode: str = "body"
    weibo_link_mode: str = "body"
    #: ★ 干货配比(2026-11-06 同行配方一):近窗口期已发帖中纯干货
    #   (无链无源)占比低于该值时,计划硬闸只许干货素材上车,且补料器
    #   现写干货入库。同行实证 70/30,新号前几篇应为 100% 干货
    drygoods_enabled: bool = True
    drygoods_ratio: float = 0.7
    drygoods_window_days: int = 14
    #: ★ 知乎回答路径总开关(2026-11-08 验证墙定向处置):#38 发布前置探针
    #:   实证「首页横幅阴性,横幅仅在问题页出现」—— 知乎只把回答路径墙了,
    #:   专栏文章路径干净(zh2 三次成功发布全是文章)。True = plan() 不再
    #:   把问题位派给知乎号(已排的回答任务照发不误,由门禁兜底);
    #:   墙消退(人工验证/冷却结束)后改回 False 即恢复,可逆。
    zhihu_answer_path_off: bool = False
    #: 资料站导航页 URL(知乎简介引导文案可引用;部署在 VPS nginx)
    nav_site_url: str = "https://www.tian1she.xyz/nav/"

    # ---------------- ★ 发布通道(2026-11-19) ----------------
    #: `protocol` = 现有协议路(`app/adapters`);`open` = 平台开放接口
    #: (`app/channels`)。★ 两条路**不能混用同一个应用**:微博官方公告明确,
    #: 调私有业务接口会终止开发者资格并冻结应用 —— 所以这是**整号切换**,
    #: 不是"这个号走 A、那个号走 B"。
    publish_transport: str = "protocol"
    #: 微博开放平台应用凭据(open.weibo.com → 我的应用 → 基本信息)
    #: 只落 `.env`,**不要**写进代码或提交到 git
    weibo_open_app_key: str = ""
    weibo_open_app_secret: str = ""
    #: OAuth2 回调地址。微博要求与后台"授权回调页"**完全一致**,
    #: 差一个斜杠都会回 21322
    weibo_open_redirect_uri: str = "https://localhost/weibo/callback"
    #: 发帖间隔下限(秒)
    #: ★ 2026-11-10 从 180 抬到 1800。3 分钟是"分布式的机器节奏"——
    #:   warm≥80 的号日额 5 条,按旧值会在 15 分钟内连着发完,那是最典型的
    #:   批量特征;真人在同一平台一天发几条,间隔是按小时算的。
    #:   注意这条**只管两帖之间**,管不到失败重试(失败走任务挂起 6h)。
    post_interval_min: int = 1800
    #: ★ 新号静默期(小时):注册后多久才允许发**第一帖**。2026-11-19 定。
    #:   从 #6 的死亡里量出来的:注册 15:48 → 16:04 发首帖 → 16:44 被平台锁,
    #:   存活 **37 分钟**。它的病不是内容差,是**形状** —— "新注册 + 绑新出口 +
    #:   20 分钟内产出第一条内容"正是盗号/机器人的标准开头。
    #:   对照实验就在同一个库里:#5 与 #6 同一天注册(相隔 16 分钟),#5 隔了
    #:   70.6 小时才发首帖,至今 healthy。
    #:   ⚠️ 这条**不给 `first_post_test` 豁免**(那个工具正是 #6 的入口)。
    new_account_rest_h: int = 72
    #: ★ 首帖观察期(小时):第一条发出后多久内**不再发第二条**。
    #:   首帖是全程最险的一步(内容进机器+人工双审、账号还没历史),
    #:   紧接着再发 = "被盯上了还在刷"。#2 首帖 09:42、12:04 又发,
    #:   当天 4 条后于次日被封。
    #:   与知乎日限(1/24h)重叠,但对贴吧/微博(日额 5)是唯一约束。
    first_post_guard_h: int = 24
    #: ★ 同一条帖两次**顶帖**的最小间隔(秒),2026-11-10 新增。
    #:   Auto-Bump 每 20 分钟一轮 —— 没有这条闸,一条新帖会在 100 分钟内被
    #:   自己连顶 5 次,平台看到的不是"作者回来看了一眼",是"这个号在刷量"。
    #: ★ 2026-11-23:4h → 24h。实测 11 条微博的 `comments_count` 恒等于
    #:   `bump_count`(=5),全是同一个号刷的模板话术 —— 4 小时间隔 + 5 次上限
    #:   在 20 小时内铺完,等于一天之内自导自演五幕。改成 24h 一次、上限
    #:   降到按平台 1~2 次(`publisher._BUMP_MAX`)。字段名里的 `min` 是历史
    #:   命名,值一直是**秒**,别按分钟换算。
    bump_interval_min: int = 86400
    #: ★ **首顶**最小延迟(小时),2026-11-16 新增。
    #:   上面那条只管"两次顶帖之间",而新帖的 `last_bump_at` 是空值 ——
    #:   于是 20 分钟一轮的 cron 第一次跑到就顶。#19 实测:11:01 发帖、
    #:   **11:42 自评**。刚发完半小时作者回来评论一句"顶一下,整理得很全",
    #:   这是自导自演的招牌动作,比"每天同一分钟发帖"更可疑。
    #:   真人是帖沉了才回来顶,给 6 小时让内容先自然躺着。0 = 关掉这条闸。
    bump_first_delay_h: int = 6
    #: ★ 素材供给水位告警线(天),2026-11-19 新增。
    #:   补料器的触发线是"库存 <3 条"(≈2 天),而补料要同时满足"盘链可用 +
    #:   源帖未被用过 + LLM 生成成功";三者任一那天不成立就断供。断供的表现
    #:   不是报错,是 publish 作业"正常执行、发布 0 条" —— 日志一片安宁。
    #:   5 天:比补料线早 3 天报警,留出"补采源帖/换盘链"的反应时间;
    #:   再早(比如 10 天)会在正常补料后就消警,变成噪音。
    supply_warn_days: int = 5
    #: ★ 断供在即(天):低于这个数按 critical 报。2 天 = 补料器自己的触发线,
    #:   到这个数还没补上,基本等于"明天起发不出东西"。
    supply_critical_days: int = 2
    #: 签到间隔下限(秒)
    sign_interval_min: int = 30
    #: 账号间切换间隔(秒)
    account_switch_min: int = 30
    account_switch_max: int = 120
    #: 内部速率墙(每分钟操作数)。★ 防的是"多个作业叠在同一分钟发请求" ——
    #   单看每个动作都合规,合起来就是密集轰炸
    rpm_limit: int = 20

    #: 内容相似度阈值(bigram Jaccard,24h 窗口)
    similarity_threshold: float = 0.7
    similarity_window_hours: int = 24
    #: ★ 主题级去重窗口(小时)。字面 bigram 查重抓不住"换皮重发" ——
    #:   实测「考研网课老师怎么选：主流搭配对比」与「网课老师怎么选？
    #:   各科主流选择对比」字面相似度只有 0.40,但读者看到的是同一篇。
    #:   主题查重看标题指纹,窗口比字面查重长(72h vs 24h):话题轮换的
    #:   最小周期应该以天计,不是以小时计。
    topic_window_hours: int = 72
    #: 语义混淆密度 0.01-0.1
    #: ★ 2026-11-10 从 0.3 降下来。旧值意味着**每个字符有三成概率**被塞进
    #:   零宽字符 —— 实测素材 #8 的 766 字里有 177 个零宽(23%)。那是极强
    #:   的混淆指纹:真人复制粘贴会带几个,绝不会带两成。
    #:   而哈希对抗**只需要一个字节不同**,密度再高收益也是零 —— 反倒把自己
    #:   标成"这段文本被人为处理过"。查重门禁那边(`similarity.normalize`)
    #:   本来就按白名单剔掉零宽字符,降密度**不影响**相似度判定。
    #: ★ 2026-11-20 从 0.04 再降到 0.015:注入密度 d 的产出占比 ≈ d/(1+d),
    #:   0.04 落成 3.8%,**高于 `ZW_RATIO_MAX`(3%)** ⇒ 每篇新素材一出生就
    #:   判超标,发布前必被重洗一遍。0.015 落成 1.5%,一次到位。
    #:   同一个 d 还兼作尾部表情的触发概率(0.3 → 0.04 → 0.015,表情更稀,
    #:   观感更接近真人 —— 带表情的旧素材本来就多是营销号画像)。
    obfuscate_density: float = 0.015
    enable_sensitive_filter: bool = False

    #: 代理预热期(小时)。预热期内只许签到/浏览,不许发帖
    proxy_warmup_hours: int = 48
    #: ★ 出口门禁:动用真账号前先发一枚游客请求确认出口干净
    egress_probe_enabled: bool = True
    #: 探针结果缓存秒数(同一个账号在这个窗口内不重复探测)
    egress_probe_ttl_s: int = 600

    # ---------------- 卡密授权(2026-10-31) ----------------
    #: 交付客户时开 1:启动前验卡 + 每小时心跳,被禁用/过期即退出。
    #: 自用机器保持 0,完全无感。
    license_required: bool = False
    #: 授权服务器地址,如 https://lic.example.com(license_server/app.py)
    license_server_url: str = ""
    #: 本软件在授权服务器的产品 id(_PRODUCTS 注册表的 key):发卡按产品发,
    #: 激活/心跳/令牌都带上它,服务器校验卡与软件的归属 —— 防"A 软件的卡
    #: 拿到 B 软件上用"。出别的软件时打包把这一项设成对应 id 即可。
    license_product: str = "matrix"
    #: 客户端版本号:激活/心跳/令牌都上报,授权服务器按它执行最低版本闸
    #: (MIN_CLIENT_VERSION[_<产品>])。低于下限服务器回 426 拒发动作令牌。
    client_version: str = "1.0.0"
    #: 断网宽限(小时):上次心跳过去这么久还联不上才判死
    license_offline_grace_hours: int = 72
    egress_probe_timeout: int = 8
    # ---------------- ★ 业务库对接(redu,2026-11-23) ----------------
    #: 用户自己的运营库(热点/公众号/网盘选题),部署在同一条 VPS 的 docker 里。
    #:   3306 **不暴露公网** —— 走 SSH 隧道到容器内网 IP,这是唯一通路,
    #:   也是刻意保持的:库里有明文 cookie,不能为了省事开公网端口。
    redu_enabled: bool = True
    redu_ssh_host: str = "103.117.136.167"
    redu_ssh_port: int = 22
    redu_ssh_user: str = "root"
    #: 空 = 用 `~/.ssh/lic_vps_key`(与发布上传同一把钥匙)
    redu_ssh_key: str = ""
    redu_db_host: str = "172.22.0.2"
    redu_db_port: int = 3306
    redu_db_user: str = "redu"
    redu_db_pass: str = "redu"
    redu_db_name: str = "redu"
    redu_timeout: int = 20
    #: 每条选题生成后入库前的**赛道白名单**。redu 库里 90% 是软件/壁纸/小游戏,
    #:   跟我们的账号赛道不沾边;不设白名单等于把垃圾灌进物料池。
    redu_domains: str = "考研资料,影视,资源"
    #: 连续失败触发熔断的次数
    circuit_fail_threshold: int = 5
    #: 24h 内重复熔断的逐级加重(分钟)
    circuit_escalation: tuple[int, ...] = (30, 120, 360)

    # ---------------- 养号 ----------------
    #: ★ 调度**检查节拍**(小时):cron 每 N 小时来看一眼"谁到点了",
    #:   **不等于**每个号每 N 小时都被养 —— 实际节奏由下面
    #:   `warm_next_gap_*` 抽签决定。2026-11-10 由 4 改 1:
    #:   4 小时一轮 × 每天 6 轮,各号动作全挤在整点(机器作息),而且
    #:   日额度上午就打满,10 点之后每轮 pool 为空、纯空转。
    warm_interval_hours: int = 1
    #: ★ 单轮动作数(2026-11-10 由 3-8 改成 2-5):**上号次数和单次动作数是
    #:   两个乘数,不能同时加**。上号从每天 6 次提到 9-20 次之后,单轮再排
    #:   9 个动作,一轮就能吃掉大半日额度 —— 又变回"上午打满、下午空转",
    #:   只是从 4 小时一次变成了 1 小时一次。真人上号是"看三五篇就走",
    #:   不是"每次来读九篇"。
    warm_actions_min: int = 2
    warm_actions_max: int = 5
    #: 每号每天动作总上限
    warm_daily_cap: int = 60
    warm_gap_min: int = 20
    warm_gap_max: int = 120
    #: ★ 账号级「下次养号」随机间隔(小时)。养完一轮抽一个写进
    #:   `Account.next_warm_at`,cron 来早了就跳过。
    #:   固定间隔是平台最容易识别的一类机器特征 —— 和"每 20 分钟顶一次帖"
    #:   同一个病(2026-11-10 发布风控专项)。0.7-2.6h 覆盖"一天 9-20 次
    #:   上号",落在重度用户区间,但时间点不可预测。
    warm_next_gap_min: float = 0.7
    warm_next_gap_max: float = 2.6
    #: 养号全局并发上限(同时养几个号)。★ 兼作矩阵养号并发 ——
    #   以前另有一个 `matrix_warm_concurrent` 与之重复且从未被读取,
    #   两个同名不同源的参数只会让人改错那个,已删。
    warm_global_concurrent: int = 3
    #: 发帖资格门槛(warm_level)
    warm_post_gate: int = 40
    #: 画像一致性下限,低于此值暂停发帖
    consistency_gate: float = 0.7

    # ---------------- 矩阵 ----------------
    #: 同时运行的**发帖任务**数上限(矩阵并发,见 `matrix.can_start_post`)
    matrix_post_concurrent: int = 2
    #: 同一目标位相邻发帖间隔(分钟,不分账号)
    target_interval_min: int = 30
    #: 同一素材不同号投放间隔(小时)
    material_reuse_interval_h: int = 2
    #: 发帖任务瞬时失败(gate:/rate:)的最大重排次数,超过转 cancelled。
    #: ★ 没有它,一条撞上"账号冷却中"的任务会被无限重排到天荒地老
    publish_max_retries: int = 5
    #: ★ 浏览器发布通道(贴吧/知乎)是否无头。
    #   False(默认)= 弹真窗口:发帖是最高危动作,无头浏览器的
    #   `navigator.webdriver` / 缺失的插件列表都是被识别的特征,
    #   为省一个窗口赔一个号不值。置 True 仅用于无人值守的调试。
    #: 读取点:`app/services/browser.py: open_session()`
    browser_headless: bool = False

    # ---------------- 采集 ----------------
    #: ★ 搜索词必须带"网盘/资料"限定词,裸词命中率实测 0%
    default_keywords: str = "考研资料 网盘,设计素材 网盘,影视资源 网盘"
    collect_pages: int = 1
    collect_rn: int = 20
    #: 贴吧取首楼全文的上限(每帖一次请求)
    tieba_detail_limit: int = 30

    # ---------------- 网盘(只做三家) ----------------
    pan_quark_cookie: str = ""
    pan_baidu_cookie: str = ""
    #: ★ 迅雷**凭据**(2026-10-25 接入转存,2026-10-18 曾按纪律⑬删过旧 cookie 字段:
    #:   那份是"假配置",这次是**真接线**)。注意它不是 cookie,是**扫码得来的 JSON**
    #:   (`access_token/refresh_token/captcha_token/device_id/client_id/sub`),
    #:   由 `tools/login_capture.py --platform xunlei_pan` 生成并写进账号池;
    #:   这里的字段只是**兜底**(池里没有行时用它)。⚠️ .env 里的这份**接不住
    #:   refresh_token 轮换**(写不回文件),12 小时后会失效 —— 跑转存请把号加进池子。
    pan_xunlei_cred: str = ""
    #: 迅雷转存落点目录名/目录 id(上游语义:先认 id、再按名找、都找不到落根目录)。
    #: ⚠️ id 是**按账号**的 —— 多号池下配死 id 会对 2 号 `file_not_found`
    #: (redian 2026-10-16 实测 39 连败),所以默认只配**名字**。
    pan_xunlei_transfer_parent: str = ""
    pan_xunlei_transfer_parent_id: str = ""
    pan_save_dir: str = "/自动转存"
    #: 我们新建分享时设的提取码(百度侧参数名叫 share_pwd)
    pan_share_pwd: str = "8888"
    #: ★ 发帖前二次验活(`pan_bridge.verify`)。转存成功只代表"那一刻活着",
    #   隔几小时可能就失效了 —— 发一条死链出去等于白烧一个号的额度
    pan_verify_enabled: bool = True
    #: 验活结果缓存时长(小时)。0 = 每次都验(慢,但最稳)
    pan_verify_ttl_h: int = 6
    #: ★ 批量存活巡检的串行间隔(秒,2026-11-23)。夸克分享页 token 接口对
    #:   匿名请求有频率闸:同一出口连打两个读接口,第二个就回风控空响应。
    #:   并发探活会把"被限流"批量记成"链接死了" —— 宁可慢,不要脏数据。
    pan_probe_interval: float = 1.2
    #: 单条探测超时(秒)
    pan_probe_timeout: int = 15
    #: ★ 判重覆盖率阈值(2026-10-19 三盘互通资源库)。分享里的文件有这么大比例
    #:   已在我盘里 → 判定"这份我已经有了",跳过转存。
    #:   为什么不设 1.0:一份资源常常 9 个文件里有 8 个,卡死 100% 等于永远
    #:   判不重、白白多抄一份;也不能太低(0.5 会把"补了 3 个新文件"的
    #:   增量包误判成重复而漏掉)。0.8 是"少一个说明不了什么,少两个就不同"。
    pan_dup_ratio: float = 0.8
    #: ★ "标题匹配自有资源"的相似度门槛(2026-10-31)。三层判重都依赖
    #:   "能读到源分享的清单",清单读不到时按来源帖标题对一遍自有盘文件索引,
    #:   重合就直接建链去发(不转存)。**发错资源比发不出更伤**,所以门槛
    #:   宁高勿低:0.92 实测同类资源(同剧同集)在 0.95+,无关资源在 0.5 以下,
    #:   中间地带宁可放过去走正常转存。
    pan_title_match_ratio: float = 0.92
    #: ★ **借链**(2026-11-24)。`our_url` 全灭时(夸克封号 195 条 + 百度
    #:   "链接不存在" 235 条,读者视角 0 条可开),唯一还能发的就是**原链**
    #:   `origin_url` 里还活着的那批(实测夸克 751/1159 可读、标题全干净)。
    #:   这是**过渡手段**,不是常态:链在别人盘里,随时会死,也不受我们控制。
    #:   所以默认 False,要用得显式打开,而且必须配合 `pan_borrow_ttl_h`
    #:   的"发帖前必是近 N 小时内探过活的"。
    pan_borrow_enabled: bool = False
    #: 借链的存活判决有效期(小时)。超过就重探 —— 借来的链死得比自有链快。
    pan_borrow_ttl_h: int = 12
    #: 借链时**必须**排除的标题特征(同行引流)。原链的顶层目录名就是读者
    #: 点开后第一眼看到的字,带着「公众号:xxx」等于替别人拉人,还可能被判
    #: 站外引流。命中即不可借。
    pan_borrow_deny: str = ("公众号,扣裙,扣扣,企鹅,加群,微信,vx,薇信,v信,"
                            "QQ群,qq群,扫码,私信我,加我,代找,付费")

    #: 盘目录索引的深度/条目上限(太深太全会把网盘接口打到限流)
    pan_index_depth: int = 3
    #: ★ 3000→9000(2026-11-25):3000 条名额会被相册目录吃满,资料目录一条都
    #: 进不来 ⇒ 判重层(`_reuse_by_title`)看不见盘里已有的资源 ⇒ 空间满时
    #: 全部掉进 `quota_hold`,表现为"网盘全灭"。配合 `pan_library.PRIORITY_DIRS`
    #: (资料目录优先入队)效果才完整。
    pan_index_max_items: int = 9000
    #: ★ 一条盘链最多试几次(2026-10-19)。`failed` 号称"可重试",
    #:   但队列以前只捞 `pending`,失败一次就再没人管 —— 现在真的重试,
    #:   就必须有上限,否则一条永久失败的链会每 30 分钟打一次网盘接口。
    pan_retry_max: int = 5
    #: ★ "单包比剩余空间大"的链,隔多少小时才重探一次(2026-10-20)。
    #   这条状态**不消耗重试次数**(它没被试过,是环境装不下它),所以不能靠
    #   tries 限流;不限时的话同一批大包会每 30 分钟把配额接口打一遍。
    #   24h = 一天一次,清盘/续费之后当天内就能恢复。
    pan_space_recheck_h: int = 24
    #: ★ 盘使用率达到这个比例就告警(2026-10-20,网盘自检用)。
    #   到 100% 才报就晚了:转存是"到了才失败",而失败会被记成链的问题。
    pan_quota_warn_ratio: float = 0.90
    #: ★ 发帖前验活时,是否顺带做"货不对版"检查(2026-10-20)。
    #   打不打得开是一回事,链里装的是不是原来那个东西是另一回事 ——
    #   后者发错了比死链更伤号。关掉它只省请求,不省别的。
    pan_verify_content: bool = True

    # ---------------- AI ----------------
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_timeout: int = 120
    #: ★ LLM 走授权服务器云代理(2026-10-31,第二档防破解)。开 1 后
    #:   base_url/api_key 自动替换为 `<授权服务器>/llm` + 卡密凭据,
    #:   真实 LLM key 只存在授权服务器上 —— 交付包里没有,软件就算被
    #:   破解也调不了 AI(卡被禁用 = AI 一起停)。自用保持 0 走本地 .env。
    llm_via_license_server: bool = False
    #: ★ 独立 AI key(2026-12-03):`wpk_` 开头,由授权服务器单独签发,只管
    #:   AI 额度、**不替代软件卡密**。填了它,云代理 Bearer 用它而不是
    #:   `卡密|机器码`;不填则老客户完全走原路径。只买 AI 额度的客户不装
    #:   软件卡也能用(本项与 llm_via_license_server=1 须同时成立)。
    llm_key: str = ""

    # ---------------- 决策 Agent ----------------
    #: ★ 自主度分级 L0/L1/L2/L3(6.12.1)。**只决定"谁按按钮",不决定"按钮的力度"** ——
    #   任何档位下第 7 节风控参数都不可突破(见 `FROZEN_RISK_FIELDS`)。
    #   L0 手动(只出建议) / L1 半自动(选料位时,账号需人确认,默认)
    #   L2 自动 / L3 激进(仍过门禁)。非法值回落 L1 并告警。
    agent_autonomy: str = "L1"
    #: 老虎机冷启动先验
    bandit_prior_alpha: float = 1.0
    bandit_prior_beta: float = 1.0
    #: 冷启动期(天),期间走启发式而非 TS
    bandit_coldstart_days: int = 7
    #: LLM 建议转成规则的门槛:同方向累计次数 + 置信度。
    #   ★ 单次 LLM 输出只是"一个看法",拿它直接改规则等于把系统交给一次幻觉
    suggestion_adopt_times: int = 3
    suggestion_adopt_confidence: float = 0.8

    # ---------------- 数据回流保留期 ----------------
    # ---------------- 目标位关停(2026-11-14) ----------------
    #: ★ 同一目标位累计被删几条帖才**永久关停**(需人工恢复)。
    #   原逻辑:单条 `deleted` 直接 `banned`。实测#12(内蒙古师范大学吧,
    #   11-12 发、11-14 探到已删)一条就把这个吧判死了 —— 但"我们这条内容
    #   不合规"和"这个吧不能发"是两件事:单条删帖可能只是素材/标题触线,
    #   也可能是吧务随机清理。拿单次事件当目标位死刑,等于自己砍掉火力位
    #   (与第 ⒁ 条同族:证据不足不许下终局判决)。
    #   ≤1 = 回到"一条就关"的旧行为(不建议)。
    target_ban_deleted_n: int = 2
    #: 累计窗口(天)。删帖是持续性信号才有意义,半年前的旧账不参与判决。
    target_ban_window_days: int = 30

    #: ★ PostMetric 效果快照保留天数(2026-10-26 夜审第 1 轮落地)。
    #   快照按每次巡检**追加**一条(回流只读每帖最新一条),贴吧/知乎/微博
    #   三平台 probe 全接后行数开始按天涨 —— 不清就是第二张无限长的表
    #   (alerts 表在 audit 作业里治过同一个病)。
    #   读取点:`app/services/survival.py: prune_metrics()`(由 audit 作业调用)。
    #   ≤0 = 关掉清理(不删任何快照)。
    post_metric_retain_days: int = 30

    # ---------------- 凭据加密 ----------------
    #: 首次运行生成(Fernet key)。丢了它,库里的加密凭据全废
    secret_key: str = ""

    # ---------------- 告警 ----------------
    #: 告警 webhook(Server酱/钉钉/飞书/自有网关,吃 JSON POST 都行)。
    #: 空 = 只落 logs/ 与 alerts 表,不假装接了通知。发送失败不影响主流程。
    alert_webhook_url: str = ""

    @property
    def db_path(self) -> Path:
        if self.database_url.startswith("sqlite"):
            return Path(self.database_url.split("///")[-1])
        return DATA_DIR / "matrix.db"


#: ★ 这些字段**任何情况下都不允许 Agent 修改**
#: ⚠️ 第 7 轮夜审(2026-10-17)删过 `captcha_cooldown_min`:"验证码熔断 30 分钟"
#:   这条规则由零调用的 `Circuit.record_captcha` 持有,从未生效;验证码的
#:   真实处置是 `AccountHub` 映射 `need_verify`(12h + 人重新登录)。
#:   **加字段前先接好读取点,删字段时记得同步这里** —— 假配置比没定义更糟。
FROZEN_RISK_FIELDS: frozenset[str] = frozenset({
    "daily_post_limit", "post_interval_min", "sign_interval_min",
    "delay_min", "delay_max", "proxy_warmup_hours",
    "similarity_threshold", "warm_post_gate", "consistency_gate",
    "circuit_fail_threshold", "rpm_limit",
    # 新号防封两道闸(2026-11-19):不许 Agent 为了"多发几条"给自己松绑
    "new_account_rest_h", "first_post_guard_h",
})

_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _settings


# ★ `reload_settings()` 2026-10-22 删了:零引用。改 .env 后要生效就重启进程
#   (服务本来就是"关窗即停"),留一个零引用的失效入口只会让人以为"改完配置
#   调一下就好了",而调度器那半边其实还拿着旧对象 —— 那正是假绿。
