# -*- coding: utf-8 -*-
"""首帖纯干货素材入库(#6 小陈跨考记 首帖试验用)。

为什么另建一条而不是改 #13:
  #13 结尾是"整理好了放网盘里了,需要的直接拿走" —— 新号当天首帖就带
  引流暗示,等于第一天就把号当渠道用。首帖该是纯人设帖:证明这个号会写
  有用的东西,不证明它会导流。第二帖再上引流。

同时 #13 正文里混进了大量零宽字符(﻿‌‍​),肉眼看不见但复制/查重/编辑器
粘贴都会出问题,不能带进正式内容。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Material  # noqa: E402

TITLE = "跨考第一年,我把英语资料按四类重新理了一遍"

BODY = """刚决定跨考那会儿,最焦虑的不是专业课,是英语。网上资料太多,看着每份都好,真到用的时候一份都找不到。

第一年就是这么废掉的:存了几十个 G,打开率不到一成。第二年重新理,按用途分成四类,才真正跑起来。

一、真题类

近十年英语一真题(带解析),加上近五年英语二。真题只做一遍是浪费:第一次限时做,第二次逐句拆长难句,第三次只看错项。资料本身不重要,重要的是同一份真题被翻三遍。

二、基础课类

词汇、长难句、阅读方法,各跟一个老师就够。跟两个等于给自己加作业。我踩的坑是同时听三个老师的阅读课,方法互相打架,做真题的时候不知道用谁的。

三、技巧方法类

这一类最容易变成"看完就忘"。唯一的解法是看完立刻拿一套真题验证,验证不出来的方法直接弃掉。留着不看的方法课,等于没学过。

四、讲义汇总类

机构全程班的讲义、内部总结,适合放在最后当查漏补缺的目录。别一上来就啃,讲义是压缩过的骨架,没有自己的笔记往里填肉,看了也记不住。

理完之后最大的变化不是资料变少了,是知道什么时候该打开哪一份。资料的价值不在多,在你需要它的时候能立刻找到。

如果你也在第一年,建议先别急着找资料,先想清楚这四类里你现在最缺哪一类。缺真题就补真题,缺方法就补方法,四样一起上只会一起烂尾。"""


def main() -> int:
    from datetime import datetime

    from sqlalchemy import select

    with get_session_factory()() as db:
        dup = db.scalars(select(Material).where(Material.title == TITLE)).first()
        if dup:
            print(f"已存在同题素材 #{dup.id},不重复入库")
            return 0
        m = Material(pan_link_id=None, source_post_id=None,
                     title=TITLE, body=BODY, domain="考研资料",
                     persona="随性", state="pending", used_count=0,
                     platform_hint="zhihu", created_at=datetime.now())
        db.add(m)
        db.commit()
        print(f"✓ 素材 #{m.id} 入库:{TITLE}")
        print(f"  正文 {len(BODY)} 字,平台 zhihu,赛道 考研资料")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
