# -*- coding: utf-8 -*-
"""简介分派生成器(2026-11-06 同质化连坐防护;同日赛道化)。

    背景:所有账号填同一份简介 = 矩阵指纹。平台比对简介/签名文本
    相似度即可把多号关联成集群,一个被标全体连坐。本工具按账号
    确定性分派**不同结构、不同链接形态**的简介,一号一版。

    ★ 赛道化(2026-11-06):账号简介必须与 `account_profiles.domain`
      固定的赛道一致 —— 简介是平台画像账号领域的第一输入,知乎影视号
      挂考研话术=自己把人设搅浑。内容池按赛道分柜(词不同、结构不同),
      每号再按哈希选一版。赛道从 DB 读,和 `tracks.TRACKS` 同源。

    分派规则:
    - 结构风格(类目/钩子/温度/极简)按账号哈希分派,尽量互不重复
    - 链接形态混用:导航页 / 短链 / 不放链(引导看置顶)
    - 同账号重复运行结果稳定(哈希确定性),不会今天一个版本
    - ★ 换赛道后重新运行本脚本,同一号会拿到新赛道的话术

    用法:
        python tools/gen_bios.py            # 打印 + 写 data/bios.md
"""
from __future__ import annotations

import hashlib
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "matrix.db"
OUT_FILE = ROOT / "data" / "bios.md"

NAV = "https://www.tian1she.xyz/nav/"

# ---------------------------------------------------------------------------
# 分赛道内容柜。★ 词必须贴赛道原生语感(同行采样结论:类目词越具体越像
# 真人垂直号):影视说"剧/片单/画质",小说说"书单/完结文",别串味。
# 每柜四件套:headline(知乎一句话介绍)/ 类目型 / 钩子型 / 极简型;
# 温度型与赛道无关,公共(见 _TEMP_STYLES)。noun = 资源名词,拼尾巴用。
# ---------------------------------------------------------------------------
_TRACK_CONTENT: dict[str, dict] = {
    "考研资料": {
        "noun": "资料",
        "headlines": (
            "分享考研真题、讲义、笔记等学习资料",
            "备考过来人,整理些学习资料",
            "干货整理 | 考研自用资料归档",
        ),
        "类目型": (
            "分享考研真题、讲义、冲刺笔记和网课资料,持续整理更新。{extra}",
            "整理考研公共课+专业课资料:真题/讲义/笔记,按科目归档。{extra}",
            "考研学习资料归档:历年真题、复习讲义、思维导图,不定时更新。{extra}",
        ),
        "钩子型": (
            "备考两年上岸,攒下的资料都整理好了。{extra}",
            "考过的人才懂哪些资料真有用,合集已经备齐。{extra}",
            "上岸老学长,给学弟学妹把资料备齐了。{extra}",
        ),
        "极简型": (
            "考研干货整理中。{extra}",
            "学习资料,持续更新。{extra}",
        ),
    },
    "影视": {
        "noun": "片单",
        "headlines": (
            "分享高分剧集、冷门佳片与片单整理",
            "重度剧迷,攒了些片单和看剧笔记",
            "看剧十年,片单归档中",
        ),
        "类目型": (
            "整理高分剧集、冷门佳片和纪录片片单,按题材归档。{extra}",
            "追剧笔记与片单分享:悬疑/剧情/纪录片,持续更新。{extra}",
            "影迷自用片单归档:剧集、电影、动漫,不定时补充。{extra}",
        ),
        "钩子型": (
            "看了十年剧,踩过的坑都替你们踩完了。{extra}",
            "剧荒的时候翻我片单就对了,都是筛过一遍的。{extra}",
            "老剧迷整理癖,看过的都按题材归好了档。{extra}",
        ),
        "极简型": (
            "片单整理中。{extra}",
            "追剧笔记,持续更新。{extra}",
        ),
    },
    "小说": {
        "noun": "书单",
        "headlines": (
            "分享书单与完结好文整理",
            "资深书虫,攒了些书单和书评",
            "阅读十年,书单归档中",
        ),
        "类目型": (
            "整理完结好文与私藏书单,按题材归档,持续更新。{extra}",
            "书单分享:悬疑/言情/科幻,本本看完才推。{extra}",
            "书虫自用书单归档:完结文为主,不定时补充。{extra}",
        ),
        "钩子型": (
            "书龄十年,踩过的烂尾坑都替你们排完了。{extra}",
            "书荒的时候翻我书单就对了,都是读完才收的。{extra}",
            "老书虫整理癖,看过的都按题材归好了档。{extra}",
        ),
        "极简型": (
            "书单整理中。{extra}",
            "阅读笔记,持续更新。{extra}",
        ),
    },
    "设计": {
        "noun": "素材",
        "headlines": (
            "分享设计素材、笔刷与模板整理",
            "八年设计老牛,攒了些素材和教程",
            "素材归档 | 设计自用分享",
        ),
        "类目型": (
            "整理笔刷、模板、样机素材,按用途归档,持续更新。{extra}",
            "设计素材分享:PS笔刷/PPT模板/Procreate,持续更新。{extra}",
            "设计师自用素材归档:笔刷、模板、字体,不定时补充。{extra}",
        ),
        "钩子型": (
            "做了八年设计,好用的素材都筛过一轮了。{extra}",
            "新手别乱下素材,我踩过的坑都在这。{extra}",
            "老设计整理癖,自用素材全归好了档。{extra}",
        ),
        "极简型": (
            "设计素材归档中。{extra}",
            "素材整理,持续更新。{extra}",
        ),
    },
}

#: 温度型(纯人设,完全不见资源痕迹 —— 与赛道无关,同行最隐蔽形态)
_TEMP_STYLES: tuple[str, ...] = (
    "把日子过成自己想要的样子,其他的交给时间。{extra}",
    "慢慢来,比较快。{extra}",
    "努力努力再努力。{extra}",
)

#: 公共 headline 补充(温度向,任何赛道都不违和)
_TEMP_HEADLINES: tuple[str, ...] = (
    "爱折腾,爱分享,好东西看置顶",
    "慢慢来,比较快",
    "整理爱好者,仅供交流",
)

#: 简介正文五类(2026-11-06 同行采样模仿):同行小号主流 = 类目具体、
#: 人设有温度、简介里不放免责声明(那是正文封口的事,简介里放反而
#: 像广告说明书)。★ {extra} 是**完整短语**(自带动词与标点),
#: 模板句尾绝不留"都在/见"这类地点词 —— 不然无链尾巴拼出病句。

#: 链接形态池 —— 按号混用,全部同域名同形态是二次指纹
_LINK_FORMS = (
    ("导航页", NAV),
    ("短链", "https://www.tian1she.xyz/s/{code}"),
    ("无链引导", ""),
)


def _tails_for(noun: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """按赛道资源名词生成 (带链尾巴, 无链尾巴)。{noun} 已替换。"""
    link_tails = (
        f"入口在{{link}}",
        f"{noun}都放在{{link}}",
        f"合集见{{link}}",
        f"需要的看{{link}}",
    )
    no_link_tails = (
        f"需要的话看主页置顶。",
        f"{noun}都在主页置顶。",
        "",
    )
    return link_tails, no_link_tails


def _pick(seq: tuple, digest: str, salt: str) -> object:
    idx = int(hashlib.md5((digest + salt).encode()).hexdigest()[:8], 16) % len(seq)
    return seq[idx]


def _bios_for(acc: dict, track: str, used_styles: set[str],
              used_links: set[str], used_headlines: set[str]) -> tuple[str, str]:
    """给单号分派 (headline, 简介)。风格/headline/链接形态尽量互不撞。"""
    digest = f"{acc['platform']}:{acc['label']}"
    content = _TRACK_CONTENT.get(track) or _TRACK_CONTENT["考研资料"]
    noun = content["noun"]
    link_tails, no_link_tails = _tails_for(noun)

    headline = ""
    if acc["platform"] == "zhihu":
        pool = [h for h in (*content["headlines"], *_TEMP_HEADLINES)
                if h not in used_headlines] or \
               list((*content["headlines"], *_TEMP_HEADLINES))
        headline = str(_pick(tuple(pool), digest, "headline"))
        used_headlines.add(headline)
    # 温度型天然不放链接(违和) —— 强制无链尾巴
    styles = ["类目型", "钩子型", "温度型", "极简型"]
    styles = [s for s in styles if s not in used_styles] or styles
    styles.sort()
    style = _pick(tuple(styles), digest, "style")
    used_styles.add(style)
    if style == "温度型":
        form_name, tail = "无链引导", str(_pick(no_link_tails, digest, "ntail"))
        tpl = str(_pick(_TEMP_STYLES, digest, "tpl"))
    else:
        forms = [f for f in _LINK_FORMS if f[0] not in used_links] or list(_LINK_FORMS)
        forms.sort(key=lambda f: f[0])
        form = _pick(tuple(forms), digest, "link")
        used_links.add(form[0])
        form_name = form[0]
        if form_name == "无链引导":
            tail = str(_pick(no_link_tails, digest, "ntail"))
        else:
            if form_name == "短链":
                code = _pick(tuple(_load_codes()), digest, "code")
                link = form[1].format(code=code) if code else NAV
            else:
                link = form[1]
            tail = str(_pick(link_tails, digest, "ltail")
                       ).replace("{link}", link)
        tpl = str(_pick(content[style], digest, "tpl"))
    return headline, tpl.replace("{extra}", tail)


def _load_codes() -> list[str]:
    """从 shortlinks.json 取短码;没有就退回导航页形态。"""
    p = ROOT / "data" / "nav_site" / "shortlinks.json"
    if not p.exists():
        return []
    import json
    return [it["code"] for it in json.loads(p.read_text(encoding="utf-8"))]


def main() -> None:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "select a.id, a.platform, a.label, a.state, "
        "       (select domain from account_profiles p "
        "        where p.account_id = a.id) as domain "
        "from accounts a where a.enabled=1 order by a.platform, a.id"
    ).fetchall()
    db.close()
    used_styles: set[str] = set()
    used_links: set[str] = set()
    used_headlines: set[str] = set()
    lines = ["# 各账号简介分派(一号一版,勿混用;2026-11-06 按同行采样重写,"
             "简介随账号赛道)", ""]
    for r in rows:
        a = dict(r)
        track = a["domain"] or "(未定赛道)"
        headline, bio = _bios_for(a, a["domain"] or "", used_styles,
                                  used_links, used_headlines)
        lines += [f"## {a['platform']} #{a['id']} {a['label']}"
                  f"(状态 {a['state']},赛道 {track})", ""]
        if headline:
            lines += [f"**一句话介绍(headline)**: {headline}", ""]
        lines += [f"**简介**: {bio}", ""]
    OUT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print(f"已写入 {OUT_FILE}")


if __name__ == "__main__":
    main()
