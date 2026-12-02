# -*- coding: utf-8 -*-
"""验证微博 browse 素材闸修复(只跑 pick_actions,不发任何网络请求)。"""
import collections
import sys

sys.path.insert(0, r"D:/code/zidongfatieyanghao")
sys.stdout.reconfigure(encoding="utf-8")

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account        # noqa: E402
from config.settings import get_settings  # noqa: E402
from app.services import warmer          # noqa: E402

ok = True


def check(name, cond, detail=""):
    global ok
    ok = ok and bool(cond)
    print(("PASS" if cond else "FAIL"), name, detail)


st = get_settings()
with get_session_factory()() as db:
    # 1) 三个平台的动作池抽样:微博应出现 browse,贴吧/知乎不回归
    for platform in ("weibo", "tieba", "zhihu"):
        acc = db.query(Account).filter_by(platform=platform).first()
        if acc is None:
            print(f"SKIP 无 {platform} 账号")
            continue
        kinds = collections.Counter()
        for _ in range(60):   # 抽样 60 次,消随机抖动
            pool = warmer.pick_actions(db, acc, st)
            for a in pool:
                kinds[a.kind] += 1
        check(f"{platform} 池非空", sum(kinds.values()) > 0, dict(kinds))
        if platform != "zhihu":   # 知乎 browse 有日上限,当天跑满即不出现
            check(f"{platform} 含 browse", kinds["browse"] > 0, dict(kinds))
        if platform == "weibo":
            # 等级 0:like/follow/comment 必须被门禁挡住
            check("微博 like 被等级门挡住", kinds["like"] == 0)
        if platform == "tieba":
            # 贴吧原有行为:comments/profile 仍可能出现(贴吧主号等级 27)
            check("贴吧 browse 不回归(仍要 tid)",
                  kinds["browse"] > 0 and warmer.url_shape_ok("tieba", "http://x"))
        if platform == "zhihu":
            # 知乎 browse 日上限 10,当天跑满后会被正确过滤(非回归);
            # 这里只断言"池非空且动作合法"——browse 是否出现取决于当日余量
            check("知乎 池为合法动作集合",
                  set(kinds) <= {"browse", "search", "page", "like",
                                 "follow", "comment", "sign"})

    # 2) 微博 browse 动作的 target/url 不至于崩(此前 random.choice([]) 风险)
    acc = db.query(Account).filter_by(platform="weibo").first()
    for _ in range(30):
        for a in warmer.pick_actions(db, acc, st):
            assert isinstance(a.target, str) and isinstance(a.url, str)

print()
print("ALL-PASS" if ok else "HAS-FAILURES")
sys.exit(0 if ok else 1)
