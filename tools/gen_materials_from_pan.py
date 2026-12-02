# -*- coding: utf-8 -*-
"""按**盘里已有的资源**生成对板素材(2026-11-30 用户工单「先补素材」)。

## 为什么需要专用工具
`drygoods.ensure_drygoods` 是"配比不够就随机补一条",选题从赛道池随机抽 ⇒
生成的素材和盘里能发的那几条链**大概对不上**(链是"法硕真题",稿子讲
"网课老师怎么选")。而这个系统的发布落点是"链接进评论/楼中楼",
标题讲的东西和链接里的东西不一致,读者点开就是落差,比没链更伤。

所以这里把「资源 → 选题」写成**显式映射**:一条链配一个具体角度,
LLM 只负责把这个角度写成该平台的原生文风。

## 红线(与 drygoods 同一个安全线)
- 正文/标题**不许**出现链接、网盘、"自取/看主页/资料站"等任何获取指向
  —— 链接由发布路径注入,不写在正文里(贴吧正文带链=机审秒删高危)。
- 撞题检查走 `drygoods._too_similar`(公共前缀判据,不是 Jaccard)。
- 生成后只入库 `state=pending`,排程仍由 strategist 按日限决定 —— 这里
  不碰任何风控参数。

```bash
python tools/gen_materials_from_pan.py --list          # 看计划,不调 LLM
python tools/gen_materials_from_pan.py --apply         # 真生成并入库
python tools/gen_materials_from_pan.py --apply --only weibo
```
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from datetime import datetime                             # noqa: E402

from sqlalchemy import select                              # noqa: E402

from app.db.database import get_session_factory            # noqa: E402
from app.db.models import Material, PanLink                # noqa: E402
from app.services.drygoods import (_SPECS, _UNSAFE_RE,      # noqa: E402
                                   _llm_endpoint, _llm_ready, _too_similar)

DOMAIN = "考研资料"

#: 盘里已建好链的资源(2026-11-30 实测 alive=True)
LINKS: dict[str, str] = {
    "baodian": "https://pan.baidu.com/s/1lXOMUhjJw748r31CkwibDA",   # 2024考研宝典
    "ying2": "https://pan.baidu.com/s/1nIZWbxXSdIXbfOZKJ5Dulw",     # 05 英语二真题+答题卡
    "ying1": "https://pan.baidu.com/s/1CQ9DrdXo0nFrqJ96GHrL9Q",     # 04 英语一真题
    "fashuo": "https://pan.baidu.com/s/10q5eS-kbjEoIarga0yDHOA",    # 法硕历年真题
    "fashuo_kc": "https://pan.baidu.com/s/1h7psjD5JGhk9YDC72UezCw",  # 法硕全程班
    "xizong": "https://pan.baidu.com/s/1o_gli7XUlGtkOw284e_qPg",    # 西综全程班
    "guanzong": "https://pan.baidu.com/s/1V6ttdCcewKJrg8lpbl4XvA",  # 管综全程
}

#: (平台, 链接键, 选题, 必须写到的具体点)
PLAN: list[tuple[str, str, str, str]] = [
    ("weibo", "fashuo", "法硕真题第一遍别急着对答案",
     "按年份刷还是按题型刷的取舍;错题要能说清考点;非法学和法学卷子混刷会串味"),
    ("zhihu", "fashuo", "法学和非法学的真题到底能不能混着刷",
     "两类卷子的题型分布差异;共用部分怎么利用;各自独有的部分别浪费"),
    ("weibo", "fashuo_kc", "法硕全程课跟不动的真实原因",
     "课时量 vs 吸收量;倍速没用是因为没做笔记;跟课要配真题才不会空转"),
    ("weibo", "baodian", "公共课复习资料配得对,比买得多管用",
     "一套吃透胜过三本翻两页;基础阶段只用一本全书+一套基础题;政治别囤版本"),
    ("tieba", "baodian", "考研数学基础阶段到底该用什么",
     "教材课后题别跳;全书例题吃透;错题本按章节贴便利贴而不是抄题"),
    ("weibo", "ying2", "英语二真题刷几遍才算够",
     "第一遍掐时间找手感;第二遍精读抠同义替换;第三遍只过错题;别拿模拟题当真题"),
    ("zhihu", "ying1", "英语一阅读精读到底怎么做才不白做",
     "先自己找答案句再对解析;长难句拆主谓宾;同义替换是命题核心;一篇精读两小时很正常"),
    ("weibo", "xizong", "西医综合三轮复习怎么排才不返工",
     "第一轮按系统过一遍建框架;第二轮按科目串病案;第三轮只刷错题和真题;别一开始就背细节"),
    ("tieba", "guanzong", "管综作文什么时候开始练",
     "论证有效性分析要早点上手找逻辑漏洞;论说文靠素材积累不是靠模板;考前两个月每周一篇"),
    ("zhihu", "baodian", "考研资料越攒越多反而更慌,问题出在哪",
     "收藏不等于学会;同一科目只留一套主线资料;每周清一次没打开过的文件夹"),
]


def _sys_prompt(platform: str, topic: str, detail: str) -> str:
    from vendor.llm_client import _ANTI_CLICHE_RULES, _ANTI_FABRICATION_RULES

    spec = _SPECS.get(platform, _SPECS["tieba"])
    return (
        f"你是考研备考领域的过来人分享者。写{spec}。\n"
        f"主题:{topic}。必须写到的具体点:{detail}。\n"
        "硬性要求:①绝对不出现任何链接、网盘、二维码、联系方式,不出现"
        "'私我/加我/看主页/看简介/自取/资料站/领资料'等获取引导;"
        "②只讲方法与经验,不提任何材料的获取方式;"
        "③具体可执行,有真实细节(时间、做法、踩过的具体坑),不要空话套话;"
        "④符合该平台原生文风,别写成营销文。\n"
        f"{_ANTI_FABRICATION_RULES}{_ANTI_CLICHE_RULES}\n"
        '严格只输出 JSON:{"title":"...","body":"..."}'
    )


def _one(db, platform: str, topic: str, detail: str, st, avoid: list[str]):
    from vendor.llm_client import _chat

    from app.services.strategist import _parse_json_loose

    base_url, api_key = _llm_endpoint(st)
    sys_p = _sys_prompt(platform, topic, detail)
    for attempt in range(2):
        try:
            text = _chat(base_url, api_key, st.llm_model, sys_p,
                         topic, temperature=0.9, timeout=st.llm_timeout)
        except Exception as exc:                    # noqa: BLE001
            print(f"    LLM 失败:{type(exc).__name__} {str(exc)[:80]}")
            return None
        parsed = _parse_json_loose(text)
        title = str(parsed.get("title") or "").strip()[:64]
        body = str(parsed.get("body") or "").strip()
        if not title or len(body) < 80:
            print(f"    第 {attempt + 1} 稿不合格(空或过短),重写")
            continue
        if _UNSAFE_RE.search(title) or _UNSAFE_RE.search(body):
            hit = _UNSAFE_RE.search(title) or _UNSAFE_RE.search(body)
            print(f"    第 {attempt + 1} 稿命中安全线({hit.group(0)}),重写")
            continue
        if _too_similar(title, avoid):
            print(f"    第 {attempt + 1} 稿撞题:{title},重写")
            continue
        return title, body
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--only", default="", help="只跑某个平台")
    ap.add_argument("--sleep", type=float, default=1.5)
    a = ap.parse_args()

    from config.settings import get_settings

    st = get_settings()
    db = get_session_factory()()

    plan = [p for p in PLAN if not a.only or p[0] == a.only]
    if a.list or not a.apply:
        print(f"计划 {len(plan)} 条(域={DOMAIN})\n")
        for plat, key, topic, _d in plan:
            print(f"  [{plat:<5}] {topic}   ← {LINKS[key][-12:]}")
        print("\n加 --apply 真生成")
        return 0

    if not _llm_ready(st):
        print("LLM 未配置(LLM_BASE_URL/LLM_API_KEY),无法生成")
        return 2

    avoid = [t for (t,) in db.execute(select(Material.title)).all() if t]
    made = 0
    for plat, key, topic, detail in plan:
        url = LINKS[key]
        pan = db.scalar(select(PanLink).where(PanLink.our_url == url))
        if pan is None:
            #: 链是今天新建的,还没有 PanLink 行(只有资源库登记)—— 建一条,
            #: 否则素材生成出来挂不上链,等于白写。
            pan = PanLink(origin_url=f"disk:{url}", kind="baidu",
                          status="reused", our_url=url, pwd="8888",
                          alive=1, alive_reason="盘内已有资源直接建链",
                          alive_checked_at=datetime.now())
            db.add(pan)
            db.commit()
            print(f"  新建 PanLink #{pan.id} ← {url}")
        print(f"[{plat}] {topic}")
        got = _one(db, plat, topic, detail, st, avoid)
        if got is None:
            print("  ⇒ 放弃本条(两次不过)")
            continue
        title, body = got
        m = Material(title=title, body=body, domain=DOMAIN,
                     platform_hint=plat, persona="正常路人",
                     state="pending", pan_link_id=pan.id)
        db.add(m)
        db.commit()
        avoid.append(title)
        made += 1
        try:
            from app.services.body_quality import score

            q = score(body)
            print(f"  ✓ #{m.id} {title}  (质量 {q.get('score') if isinstance(q, dict) else q})")
        except Exception:                            # noqa: BLE001
            print(f"  ✓ #{m.id} {title}")
        time.sleep(a.sleep)

    print(f"\n本次入库 {made}/{len(plan)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
