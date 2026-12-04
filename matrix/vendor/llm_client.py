# -*- coding: utf-8 -*-
"""AI 仿写(OpenAI 兼容接口)。

来源:`D:\\code\\redian\\app\\services\\llm_client.py:166` `rewrite_article`
     / `:217` `draft_article` —— 请求编排与解析逻辑沿用,
     **prompt 全部重写**:上游是公众号场景(还带"文末引导回复关键词"那套
     微信 SEO 规则),本项目是贴吧 / 知乎 / 微博发帖场景,不适用。

## 改动点(相对上游)
1. prompt 目标从"公众号文章"改为"三平台资源帖",并支持 `platform` 差异化
   (贴吧口语短句 / 知乎偏结构化 / 微博带话题标签)。
2. 新增 **6 种人格预设**(`PERSONAS`)。人格不是"文风偏好",是**反识别手段**:
   同一账号长期同一风格会被平台打标,所以人格要按账号固定 + 按时段轮换。
3. 去掉 `wechat_seo` 分支(本项目不需要"链接走关键词自动回复")。
4. 去掉上游的 `_record_usage`(它写 redian 的用量表),本项目暂不计量。
5. `style` 参数改名为 `persona`,取值受 `PERSONAS` 约束。

## ★ 一条纪律
仿写的**目的不是更像 AI,是更像人**。所以 prompt 里明确要求:
口语、有瑕疵、带具体细节、不要营销腔和排比句。
"""
from __future__ import annotations

import re

from ._compat import get_logger

logger = get_logger(__name__)

#: 6 种人格预设(与开发文档 6.6 一致)。按时段轮换,避免同号风格固化。
PERSONAS: dict[str, str] = {
    "正常路人": "语气平实,像随手分享,不用感叹号堆情绪,不吹嘘",
    "资源帝": "专业、清单式,会分点说明资源包含什么、适合谁",
    "随性": "口语化、短句多,带点随意的语气词,像朋友圈随手发",
    "萌新": "谦虚求助式,会说'自己也在找''顺便分享给大家'",
    "技术老炮": "深度、使用专业术语,会讲清版本/格式/使用场景",
    "热心网友": "互动式,会主动问'有人要吗''需要评论区说'",
}

#: 平台差异(写进 prompt 的软约束)
#: ★ 防删纪律(2026-11-04 案例研究:贴吧秒删/封吧务号、知乎折叠/限流的
#:   公开规律):开头就上链接/营销词 = 系统审核第一枪;正文七成干货三成
#:   钩子存活率最高;获取表达用"整理好了/放网盘自取",不用"加V/私信领"。
_PLATFORM_HINT: dict[str, str] = {
    "tieba": "这是发在百度贴吧的帖子:标题要短(20 字内最宜)、正文分段短、口语化,"
             "可以带'lz''自取'这类贴吧常用语,别写成公众号长文。"
             "防删纪律:标题像普通吧友的提问或分享口吻(如'有人要xx的资料吗'),"
             "禁止'免费送/领资料/速存'式营销词;正文先讲资源本身(有什么/多少/适合谁),"
             "获取方式放正文后半段,别一段话里又推又导",
    "zhihu": "这是发在知乎的回答/文章:要有信息密度,开头点明价值,"
             "但别写成营销软文。防折叠纪律:开头 2-3 段纯干货(具体到科目/版本/"
             "适合人群/来源),获取方式放正文后半段;以'亲历整理'的口吻写,"
             "带真实细节(自己怎么找的、踩过什么坑),禁止'加V/私信领'类导流词",
    "weibo": "这是发在微博的博文:总长控制在 140 字上下,正文末尾带 1-2 个 #话题# 标签,"
             "节奏轻快。防限流纪律:平实分享口吻,别用感叹号堆情绪、别堆营销词",
}

#: ★ 防封词表(2026-11-04 文案研究落进 prompt):平台风控对营销词/极限词/
#:   导流词的识别极重,生成稿里出现即高危。表达"怎么拿"一律用平实说法。
#:   ★ 2026-11-23 三处修正(依据 redu 库 12,976 篇引流文 + 自有 59 条物料的实测):
#:   1. 删掉"放网盘里了" —— 那是**指向站外**的暗示,不是"平实说法"。实测
#:      自有物料 35/59 都有这句,平台侧读作导流;链接本来就由发布层补,
#:      正文不该提载体。
#:   2. 加免责声明禁令 —— 旧版没写,LLM 就照同行样本写"仅供学习/侵删",
#:      而那等于把"我知道这是未授权内容"写在脸上。
#:   3. 保留"自取" —— 它是站内常用语,不指向站外,平台不判违规。
_SAFE_COPY_RULES = (
    "防封词表(出现即高危,一律禁用):"
    "『最/第一/顶级/全网最全/最强』类极限词,"
    "『100%/永久/保证/包过/必过』类承诺词,"
    "『加微信/加V/私聊我/扫码/二维码/QQ群』类导流词,"
    "『速抢/限时/错过再等/最后一天』类催逼词。"
    "表达获取方式只用平实说法,但**每次换一句,不要复制上次的**:"
    "可轮换用'整理好了''需要的自取''按科目分了下''放在一块儿了';"
    "**不要写'我按几类理了一遍'**——这句本账号已经用烂了,像模板。"
    "**不要写'放网盘里了''存云盘了'**——那是在告诉平台内容在站外。"
    "**绝对不要写免责声明**:『仅供参考/仅供学习交流/请勿商用/"
    "如有侵权请联系删除/请支持正版/资源来自网络』一句都不要,"
    "这类声明不是保护,是自认盗版的证据。"
)


#: ★ 反编造(2026-11-27):自有发布记录里出现过「我见过80%的人死在3月的
#:   资料囤积症」——这个 80% 是模型自己编的。数字是 AI 稿最容易被读者
#:   一眼识破的特征,而且比空话更伤可信度(读者会拿它对号入座)。
#:   `_GROUNDED_RULES` 只管外部素材,干货帖之前完全没有这道约束。
_ANTI_FABRICATION_RULES = (
    "★★ 不许编造任何具体数字:百分比('80%的人''90%能过')、人数、分数线、"
    "院校政策、文件数量、年份批次 —— 除非上面输入里明确给了。"
    "没给就写'很多人''不少人''有些学校',宁可笼统也不是编。"
)

#: ★ 反套话(2026-11-27):同一批账号连着几天发「说点实在的」「先说结论」
#:   「我踩过的坑你别踩」「就这些,想到再补」——单篇看没问题,连起来看
#:   就是模板。人设轮换救不了开头句撞车,只能从 prompt 里禁掉。
_ANTI_CLICHE_RULES = (
    "★ 开头和结尾不要用套话:'说点实在的''先说结论''说几句大实话'"
    "'我踩过的坑你别踩''别等xx才反应过来''就这些,想到再补'。"
    "第一句直接讲一个具体现象或真实细节,结尾自然收住,别喊口号。"
)


def _chat(base_url: str, api_key: str, model: str, system: str, user: str,
          temperature: float = 0.85, max_tokens: int = 2500,
          timeout: int = 120) -> str:
    """OpenAI 兼容 `/chat/completions`。返回正文文本,失败抛异常(由调用方决定吞不吞)。"""
    import requests

    resp = requests.post(
        base_url.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": model,
              "messages": [{"role": "system", "content": system},
                           {"role": "user", "content": user}],
              "temperature": temperature, "max_tokens": max_tokens},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:160]}")
    payload = resp.json()
    return (payload.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()


def rewrite(base_url: str, api_key: str, model: str, *,
            title: str, content: str, my_link: str = "",
            persona: str = "正常路人", platform: str = "tieba",
            timeout: int = 120) -> dict | None:
    """有原文的改写:对标文 → 自己的可发布稿(**保留资源信息,换表达**)。

    返回 `{"title", "content"}`;失败返回 None(**不抛** —— 仿写是旁路,
    拿不到就退回原文,不该拖垮发布链)。
    """
    nl = chr(10)
    if not api_key or not content or len(content) < 40:
        return None
    style = PERSONAS.get(persona, PERSONAS["正常路人"])
    hint = _PLATFORM_HINT.get(platform, "")
    user = (
        f"下面是一篇别人发的网盘资源分享,请改写成一版**我们自己的**原创稿。{nl}"
        f"原文标题:{title}{nl}"
        + (f"我的网盘链接(**必须原样出现在正文里**,并自然引导读者转存):{my_link}{nl}"
           if my_link else f"没有现成链接就别虚构,以'资源整理分享'的角度写。{nl}")
        + f"人格/语气:{persona} —— {style}{nl}"
        + (f"平台要求:{hint}{nl}" if hint else "")
        + "要求:" + nl
        + "① 保留全部资源信息(是什么、有多少、适合谁、怎么拿)" + nl
        + "② 结构、用词、语序全面重写,**不要与原文句式雷同**(防查重)" + nl
        + "③ 像真人写的:允许口语、允许小瑕疵,**禁止**营销腔、排比句、'震惊'式标题" + nl
        + f"④ {_SAFE_COPY_RULES}" + nl
        + f"⑤ {_ANTI_FABRICATION_RULES}{_ANTI_CLICHE_RULES}" + nl
        + f"⑥ 输出格式:第一行=新标题(不要编号、不要引号),空一行,之后=正文{2 * nl}"
        + f"原文正文:{content[:6000]}"
    )
    try:
        text = _chat(base_url, api_key, model,
                     "你是一个资深的网盘资源分享者,写的帖子像真人随手分享,"
                     "不像营销号,也不像 AI 生成。",
                     user, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI 改写失败:%s", exc)
        return None
    if not text:
        return None
    parts = text.split(nl + nl, 1)
    new_title = parts[0].lstrip("# ").strip().strip("《》\"'")[:64]
    new_content = parts[1].strip() if len(parts) > 1 else text
    if not new_title or not new_content:
        return None
    return {"title": new_title, "content": new_content}


#: ★ 有据可依模式(`grounded=True`)的硬约束(2026-11-23)。
#:   起因:`redu_bridge` 拿"奶娃学期中复习资料(93 字,正文只说了'这根本不是
#:   复习资料')"当输入,LLM 自行补出了"同济第七版高数、马文蔚大物、
#:   马原2023修订版"——**全是编的**。发出去后读者按版本找文件会找不到,
#:   这是最伤账号可信度的一种错,而且平台侧"编造细节"本身就是 AI 内容特征。
#:   所以有外部素材时必须关掉自由发挥:信息不足就说得笼统,不许补具体数字。
_GROUNDED_RULES = (
    "★★ 铁律:只能使用上面给你的资源信息。"
    "严禁编造以下任何一项:教材版本(第几版/谁编的)、页数、文件数量、"
    "文件夹结构、作者/来源单位、年份批次、具体科目清单。"
    "给定信息里没有的,一律用概括说法('按科目分好了''常见的几个版本都有'"
    "'理工科公共课基本覆盖'),宁可写得笼统也不能编。"
)

#: 正文不带链接时的补充约束。`my_link` 为空 = 本系统按 `link_mode`
#: 在发布层处理链接(知乎 profile_nav / 贴吧微博也可能无链),
#: 所以稿子里**不能出现任何指路的假承诺**。
_NO_LINK_RULES = (
    "★ 本篇正文**不要出现任何链接、提取码、二维码、网盘名称**;"
    "也不要写'链接放在评论区/置顶/简介''私信发你'这类**指向一个并不存在的"
    "链接**的话(读者去看了没有,就变成欺骗)。"
    "获取方式只写:'整理好了''放文件里了''需要的拿走'这类平实说法,"
    "或者干脆以'分享下我自己的用法'收尾。"
)


def draft(base_url: str, api_key: str, model: str, *,
          topic: str, resource: str = "", my_link: str = "",
          persona: str = "正常路人", platform: str = "tieba",
          timeout: int = 150, grounded: bool = False) -> dict | None:
    """无原文创作:给一个选题 → 直接写一篇资源分享帖。

    `grounded=True` 时追加"不许编造细节"的铁律 —— 只要 `resource` 是从
    外部库喂进来的,就**必须**开它。返回 `{"titles": [3 个], "content": 正文}`;
    失败返回 None。
    """
    nl = chr(10)
    if not api_key or not topic:
        return None
    style = PERSONAS.get(persona, PERSONAS["正常路人"])
    hint = _PLATFORM_HINT.get(platform, "")
    user = (
        f"请写一篇【网盘资源分享】帖。{nl}"
        f"选题/主题:{topic}{nl}"
        + (f"要交付的资源:{resource}{nl}" if resource else "")
        + (f"我的网盘链接(**必须原样出现在正文里**):{my_link}{nl}" if my_link else "")
        + f"人格/语气:{persona} —— {style}{nl}"
        + (f"平台要求:{hint}{nl}" if hint else "")
        + "要求:" + nl
        + "① 先给 3 个备选标题(不同角度:时效 / 人群 / 利益点),严格一行一个、不要编号" + nl
        + "② 空一行,之后是正文:开头 2-3 句说清这批资料是什么 → 点出价值 → 引导获取" + nl
        + f"③ 像真人写的,禁止营销腔与违禁词;{_SAFE_COPY_RULES}" + nl
        + f"④ {_ANTI_FABRICATION_RULES}{_ANTI_CLICHE_RULES}" + nl
        + (_GROUNDED_RULES + nl if grounded else "")
        + (_NO_LINK_RULES + nl if not my_link else "")
        + "输出格式:三行标题,空一行,之后=正文"
    )
    try:
        text = _chat(base_url, api_key, model,
                     "你是一个资深的网盘资源分享者,写的帖子像真人随手分享。",
                     user, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI 生成失败:%s", exc)
        return None
    if not text:
        return None
    parts = text.split(nl + nl, 1)
    head = [x.strip() for x in parts[0].split(nl) if x.strip()]
    titles = [re.sub(r"^[\d.、]+", "", x).strip().strip("《》\"'")[:64]
              for x in head if x][:3]
    content = parts[1].strip() if len(parts) > 1 else ""
    if not titles or not content:
        return None
    return {"titles": titles, "content": content}
