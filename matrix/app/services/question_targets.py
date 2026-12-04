# -*- coding: utf-8 -*-
"""知乎问题位播种(2026-11-06 回答型内容配套)。

背景:回答流量 >> 专栏,且回答挂在别人问题下自带"参与讨论"的真人
信号。素材库里有 95 条知乎采集行,但 origin_url 全是 `/answer/{id}`
短链(无问题 id)。本模块把回答 id 用**登录态 API**解析成问题 URL:
`GET api/v4/answers/{id}` 响应 JSON 自带 `question.id`(2026-11-06
实测:回答 HTML 页与 API **匿名全是 403**——40352/40353 unhuman
游客墙,与此前调研结论一致;登录 cookie 是唯一通路,与 _read_via_api
同一结论),落进 targets 表(kind='question')—— strategist.plan 的
平台通用选择逻辑会自动把它们排进知乎账号的候选位,publisher 把
target.key 传给适配器即走回答通道。

解析进度标记:写回 SourcePost.forum_name = 问题 URL。知乎采集行本就
不带吧名(字段恒空,见模型注释),借作"已解析"标记,免加表。

纪律:
- 登录态 GET 公开回答,与养号浏览(_read_via_api)同一危险等级;
  **每轮限流**(默认 12 条,间隔 2~4s);
- 解析失败(404/失效)只跳过不重试,失败的行**也写回标记**(前缀
  "FAIL:")—— 不然每次都从头撞同一批死链;
- targets 有 (platform, key) 唯一约束,重复播种天然幂等;
- 库里没有可用知乎 cookie 时**整轮放弃且不写标记** —— 缺凭据是
  环境问题,不是这批 URL 死了,不许误标。
"""
from __future__ import annotations

import json
import random
import re
import time
import urllib.request

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Account, SourcePost, Target
from app.infra.domains import classify_forum
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 单轮解析上限(礼貌纪律)
RESOLVE_LIMIT = 12
#: 请求间隔(秒)
_GAP = (2.0, 4.0)
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _zh_cookie(db: Session) -> str:
    """随便取一个启用中的知乎账号的登录 cookie(解析用读请求)。"""
    acc = db.scalars(select(Account).where(
        Account.platform == "zhihu",
        Account.enabled.is_(True))).first()
    if not acc:
        return ""
    from app.adapters.base import get_adapter

    return get_adapter("zhihu")._cookie(acc)


def _resolve_question(answer_id: str, cookie: str) -> tuple[str, dict]:
    """回答 id → (问题 URL, 质量数据)。

    ★ 单跳方案(2026-11-06 实测):`answers/{id}?include=question.
    follower_count,question.answer_count` 一次响应全拿到 —— 而
    `questions/{qid}` 独立端点带登录 cookie 也是硬 403(要求 x-zse-96
    签名),问题页 HTML 同样 403(TLS 指纹封 urllib)。include 参数是
    唯一不碰签名的通路。
    """
    hdrs = {"User-Agent": _UA, "Cookie": cookie}
    # ★ 强制直连:环境里可能挂着代理,读接口走住宅直连才是本机纪律
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = (f"https://www.zhihu.com/api/v4/answers/{answer_id}"
           "?include=question.follower_count,question.answer_count")
    req = urllib.request.Request(url, headers=hdrs)
    with opener.open(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    q = data.get("question") or {}
    qid = q.get("id")
    if not qid:
        raise ValueError(f"响应里没有 question.id:{str(data)[:120]}")
    metrics = {}
    if q.get("follower_count") is not None:
        metrics["followers"] = int(q["follower_count"])
    if q.get("answer_count") is not None:
        metrics["answers"] = int(q["answer_count"])
    return f"https://www.zhihu.com/question/{qid}", metrics


def _quality_to_target(t: Target, metrics: dict) -> None:
    """把 follower/answer 数换算进 engagement(0-10)/competition(0-10)。

    对数标度:关注 100→5,1000→7.5,1w→10 —— 头部问题的互动权重
    不该线性碾压;回答数同理但方向相反(回答越多竞争越挤)。
    score_target 已有换算口径(×10 百分制/负向扣分),天然消费。
    """
    import math
    followers = metrics.get("followers")
    answers = metrics.get("answers")
    if followers is not None:
        t.engagement = round(min(10.0, math.log10(followers + 1) * 2.5), 2)
    if answers is not None:
        t.competition = round(min(10.0, math.log10(answers + 1) * 2.5), 2)


def resolve_pending(db: Session, limit: int = RESOLVE_LIMIT) -> int:
    """解析未处理的知乎回答 URL,播种问题位。返回新建 target 数。

    无知乎 cookie 时返回 -1(整轮放弃,不写任何标记)。
    """
    cookie = _zh_cookie(db)
    if not cookie:
        logger.warning("问题位播种:库里没有可用知乎 cookie,本轮跳过")
        return -1
    rows = db.scalars(
        select(SourcePost).where(
            SourcePost.platform == "zhihu",
            SourcePost.origin_url.contains("/answer/"),
            SourcePost.forum_name == "").limit(limit)).all()
    made = 0
    for row in rows:
        m = re.search(r"/answer/(\d+)", row.origin_url)
        if not m:                     # 形状不对,标记防重撞
            row.forum_name = "FAIL:bad_shape"
            db.add(row)
            db.commit()
            continue
        try:
            qurl, metrics = _resolve_question(m.group(1), cookie)
        except Exception as exc:  # noqa: BLE001 - 死链/失效,标记后跳过
            row.forum_name = f"FAIL:{type(exc).__name__}"
            db.add(row)
            logger.info("问题位解析失败 %s: %s", row.origin_url[:60], exc)
            db.commit()
            time.sleep(0.5)
            continue
        # ★ 质量过滤(2026-11-06 排序调研):回答数 <3 的问题要么是死问题
        #   要么是新问题 —— 前者没流量,后者"第一个回答"太显眼,容易被
        #   人工巡查盯上。跳过并标记,别浪费回答名额。
        answers = metrics.get("answers")
        if answers is not None and answers < 3:
            row.forum_name = f"SKIP:quality(answers={answers})"
            db.add(row)
            logger.info("问题位质量不足,跳过 %s (answers=%s)", qurl, answers)
            db.commit()
            continue
        exists = db.scalar(select(Target).where(
            Target.platform == "zhihu", Target.key == qurl))
        if not exists:
            t = Target(platform="zhihu", kind="question", key=qurl,
                       domain=classify_forum(row.keyword or ""))
            _quality_to_target(t, metrics)
            db.add(t)
            made += 1
        elif metrics:                     # 已有位子,补质量数据
            _quality_to_target(exists, metrics)
            db.add(exists)
        row.forum_name = qurl            # 解析标记(幂等:下次跳过)
        db.add(row)
        db.commit()
        logger.info("问题位播种 %s (域=%s)", qurl,
                    classify_forum(row.keyword or ""))
        time.sleep(random.uniform(*_GAP))
    return made


def pending_count(db: Session) -> int:
    """待解析的回答 URL 数(调度器日志/巡检用)。"""
    return len(db.scalars(select(SourcePost.id).where(
        SourcePost.platform == "zhihu",
        SourcePost.origin_url.contains("/answer/"),
        SourcePost.forum_name == "")).all())


def backfill_quality(db: Session, limit: int = 20) -> int:
    """给"已播种但无质量数据"的问题位回填 engagement/competition。

    存量问题位播种于质量评估上线之前(-1 = 从未采集)。从
    SourcePost(origin_url=回答短链, forum_name=问题 URL)反查,
    用 include 参数补数据。幂等:engagement >= 0 的跳过。
    """
    cookie = _zh_cookie(db)
    if not cookie:
        return -1
    rows = db.scalars(select(SourcePost).where(
        SourcePost.platform == "zhihu",
        SourcePost.origin_url.contains("/answer/"),
        SourcePost.forum_name.like("https://www.zhihu.com/question/%"),
    ).limit(limit)).all()
    done = 0
    for row in rows:
        t = db.scalar(select(Target).where(
            Target.platform == "zhihu", Target.key == row.forum_name))
        if not t or (t.engagement is not None and t.engagement >= 0):
            continue                      # 无对应位/已有数据,跳过
        m = re.search(r"/answer/(\d+)", row.origin_url)
        if not m:
            continue
        try:
            _, metrics = _resolve_question(m.group(1), cookie)
        except Exception as exc:  # noqa: BLE001 - 单条失败不断轮
            logger.info("质量回填失败 qurl=%s: %s", row.forum_name[:60], exc)
            time.sleep(random.uniform(*_GAP))
            continue
        _quality_to_target(t, metrics)
        db.add(t)
        db.commit()
        done += 1
        logger.info("质量回填 %s: engagement=%s competition=%s",
                    row.forum_name[:60], t.engagement, t.competition)
        time.sleep(random.uniform(*_GAP))
    return done
