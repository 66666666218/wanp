# -*- coding: utf-8 -*-
"""把素材 #13 改成可发的干净版:清零宽字符 + 修残缺结尾 + 接真实盘链。

改 #13 而不是新建的理由:
  #13 就是为知乎写的那条素材(标题承诺「资料我整理好了,自取就行」),
  但它现在有三个不能不改的毛病:
    ① 混进 148 个零宽字符(﻿‌‍​),复制/查重/编辑器粘贴全部受影响;
    ② 结尾自相矛盾:先写「整理好了放网盘里了,需要的直接拿走:」后面跟空行,
       结尾又说「篇幅有限放不下链接,全套资料我收在主页简介的资料站了」
       —— 一个帖子两个说法,还没链接;
    ③ 挂的 pan_link_id=1378 是 11-06 的旧转存,当前要发的是 #2185
       (夸克接口实测 code=0、expired_at 永久,内容就是 26 公共课大包)。

保留原文的口语感和踩坑叙述(那是它像人写的地方),只做减法。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Material  # noqa: E402

URL = "https://pan.quark.cn/s/d4ceb985017e"
LINK_ID = 2185

BODY = """去年帮表弟找考研资料的时候踩了不少坑,要么是链接过期了,要么是打开一看只有个目录,里面啥也没有。后来自己慢慢攒,东拼西凑加上几个研友互相补,总算把英语这块攒得比较齐了。现在翻出来放着也是放着,不如给需要的人。

先说英语这部分,市面上主流老师的课基本都覆盖到了——田静、唐迟、刘琦、王江涛、石雷鹏、唐静、颉斌斌,还有有道、研途、新东方几个机构的全程班,另外有一份扫描版的内部讲义汇总。适合刚开始打基础、想跟一个老师系统走一遍的人,也适合已经过了一轮想换老师补短板的。数学和政治的合集也在里面,数学那份是全程班打包的,政治是按老师分的,具体哪个老师我记不太清了,转存后自己翻一下目录就知道了。

中间有个坑提醒一下:有些网盘链接写着全程班,结果点进去只有试听几节。我这个里面也难免有个别文件夹内容不全,毕竟不是官方渠道,大家转存后先扫一眼,缺的再自己补。

整理好的都放这了,需要的直接转存:

""" + URL + """

顺手存到自己网盘,别只收藏链接——之前好几个研友就是收藏了没转存,过阵子链接失效了来找我,我也没办法。"""


def main() -> int:
    with get_session_factory()() as db:
        m = db.get(Material, 13)
        if not m:
            print("✗ 素材 #13 不存在")
            return 1
        before = len(m.body)
        m.body = BODY
        m.pan_link_id = LINK_ID
        m.state = "pending"
        db.add(m)
        db.commit()

        zero = len(re.findall(r"[\u200b\u200c\u200d\ufeff]", m.body))
        print(f"✓ 素材 #{m.id} 已更新")
        print(f"  {before} 字 → {len(m.body)} 字,零宽残留 {zero} 个")
        print(f"  pan_link_id={m.pan_link_id}  外链={URL}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
