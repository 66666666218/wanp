# -*- coding: utf-8 -*-
"""LLM-as-judge 文案评分(2026-11-27)。

## 为什么还要 LLM 打分
`body_quality.score()` 是规则分,只能看见**字面**毛病(零宽、套话、编造
百分比、免责声明)。它看不见:
- 通篇正确但**没有信息量**("整理好了,需要的拿走"写三遍);
- 看着像人写的但**编了细节**(具体院校/版本/人数);
- 标题党但不违反任何硬规则。

这三类恰恰是"文案质量"的主体,只能让模型来判。

## 纪律
1. **只评分,不拦发布**。规则分和 LLM 分都不是风控,拿修辞偏好当门禁
   会把素材池饿死。分只在选题时排序 + 看板给人看。
2. **失败返回 None**,不抛、不阻塞。LLM 挂了不等于文案差。
3. 分数落到 `Material`,不会每次打开看板都重新烧一遍 token。
4. temperature 用 0.2 —— 评分要可复现,不是创作。
"""
from __future__ import annotations

import json
import re

from config.settings import get_settings
from vendor._compat import get_logger
from vendor.llm_client import _chat

logger = get_logger(__name__)

_SYSTEM = (
    "你是一位严格的中文社区内容审阅员。"
    "你打分克制、不客气:60 分才是及格,80 分以上必须是真正写得好、"
    "读者看了能学到东西的稿子。不要因为稿子通顺就给高分。"
)

_PROMPT = """请给下面这篇网盘资料分享帖打分,只输出 JSON,不要任何解释文字。

标题:{title}
正文:
{body}

四个维度各 0-25 分,总和即总分:
1. info(信息量):有没有具体可执行的内容(科目/版本/适用场景/真实细节),
   还是"整理好了""需要的自取"这类空话重复。
2. human(真人感):像不像真人随手分享;排比句、公众号腔、AI 式总结算低分。
3. credible(可信度):有没有编造具体数字、院校政策、人数、来源;
   有就狠扣分。免责声明("仅供学习/侵删")也要扣。
4. original(原创度):开头结尾是否套话("说点实在的""先说结论"
   "我踩过的坑你别踩"),CTA 是否模板化。

严格输出格式:
{{"info": 0-25的整数, "human": 0-25的整数, "credible": 0-25的整数,
  "original": 0-25的整数, "reasons": ["具体问题1", "具体问题2"]}}

reasons 最多 3 条,每条不超过 30 字,指出扣分点;没有明显问题就给空数组。"""


def _parse(text: str) -> dict | None:
    """从模型输出里抠 JSON。模型偶尔会包 ```json``` 或加一句前言。"""
    m = re.search(r"\{[^{}]*\}", text or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except (ValueError, TypeError):
        return None
    dims = ("info", "human", "credible", "original")
    if not all(isinstance(data.get(k), (int, float)) for k in dims):
        return None
    scores = {k: max(0, min(25, int(data[k]))) for k in dims}
    reasons = data.get("reasons") or []
    if not isinstance(reasons, list):
        reasons = []
    reasons = [str(x)[:30] for x in reasons[:3]]
    score = sum(scores.values())
    return {"score": score, "level": _level(score),
            "dims": scores, "reasons": reasons}


def _level(score: int) -> str:
    return "good" if score >= 80 else ("fair" if score >= 60 else "poor")


def judge(title: str, body: str, *, st=None) -> dict | None:
    """给一篇文案打分。失败返回 None(**不抛**)。

    返回 `{"score","level","dims","reasons"}`,score 0-100。
    """
    st = st or get_settings()
    if not (body or "").strip():
        return None
    # 只送前 3000 字:知乎长回答动辄 2000+,全塞进去既慢又容易触发截断,
    # 而质量判断看开头和结尾就够了(套话都在两头)。
    text = body
    if len(text) > 3000:
        text = text[:2200] + "\n…(中间略)…\n" + text[-700:]
    user = _PROMPT.format(title=(title or "")[:100], body=text)
    try:
        raw = _chat(st.llm_base_url, st.llm_api_key, st.llm_model,
                    _SYSTEM, user, temperature=0.2, max_tokens=400,
                    timeout=min(st.llm_timeout, 60))
    except Exception as exc:  # noqa: BLE001 - 旁路判据不许拖垮任何链路
        logger.warning("LLM 评分失败(忽略):%s", exc)
        return None
    out = _parse(raw)
    if out is None:
        logger.warning("LLM 评分输出无法解析:%.120s", raw)
    return out
