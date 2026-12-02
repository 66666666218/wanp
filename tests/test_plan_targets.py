# -*- coding: utf-8 -*-
"""计划层的目标位/名额判据(2026-11-18 实测工单的回归)。

跑法:
    python -m tests.test_plan_targets

## 两条用例对应两次真实损失

1. **已回答过的问题又被派出去**。知乎一个问题一条号只能答一次,再答回
   103003。目标位分是按存活率算的,发过的位子有真数据 → 分最高 → 天天
   被重新选中:11-14/11-16/11-17/11-18 连续四天各排一条打在 802/836/862
   上,知乎号四天零产出,还把当天的额度(平台日限 1)烧在注定失败的任务上。

2. **同号同日排两条**。知乎平台日限 1,但计划层不知道这个上限,每轮排
   一条、跨天叠起来就是 2 条 —— 第二条到门口才被门禁判「近24h已达上限」
   → cancelled,名额白占一个。

⚠️ 这个文件用**独立临时库**(DATABASE_URL 指向 tmp),不碰 data/matrix.db。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.gettempdir()) / "matrix_test_plan_targets.db"
for _sfx in ("", "-wal", "-shm"):
    _p = Path(str(_TMP) + _sfx)
    if _p.exists():
        _p.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP.as_posix()}"
os.environ["EGRESS_PROBE_ENABLED"] = "false"

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'✓' if ok else '✗'} {name}" + (f" —— {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _fresh_db():
    """每个用例一套干净表 —— 临时库是同一个文件,不清就会撞唯一约束。"""
    from app.db.database import Base, get_engine, get_session_factory

    eng = get_engine()
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    return get_session_factory()()


def _seed(db, *, pending_task: bool = False):
    """一个知乎号 + 两个同域问题(其中一个是"已回答过")。"""
    from app.db.models import (Account, AccountProfile, Material, PublishedPost,
                               PublishTask, Target)

    acc = Account(platform="zhihu", label="t-zh", nickname="测试号",
                  state="healthy", warm_level=90, enabled=True)
    db.add(acc)
    db.flush()
    db.add(AccountProfile(account_id=acc.id, domain="考研资料",
                          consistency_score=1.0, chronotype="day"))
    used = Target(platform="zhihu", kind="question",
                  key="https://www.zhihu.com/question/1001", domain="考研资料")
    fresh = Target(platform="zhihu", kind="question",
                   key="https://www.zhihu.com/question/1002", domain="考研资料")
    db.add_all([used, fresh])
    mat = Material(title="测试素材", body="正文" * 50, domain="考研资料",
                   platform_hint="zhihu", state="pending")
    db.add(mat)
    db.flush()
    db.add(PublishedPost(account_id=acc.id, platform="zhihu",
                         target_id=used.id, url="u", tid="t", alive=True,
                         published_at=datetime.now() - timedelta(days=3)))
    if pending_task:
        db.add(PublishTask(material_id=mat.id, account_id=acc.id,
                           target_id=fresh.id,
                           scheduled_at=datetime.now() + timedelta(hours=3)))
    db.commit()
    return acc, used, fresh, mat


def test_answered_target_excluded() -> None:
    """已回答过的问题不许再进候选 —— 只剩另一个没用过的位子可选。"""
    from app.services.strategist import Strategist

    db = _fresh_db()
    acc, used, fresh, _ = _seed(db)
    plans = Strategist(db).plan(n=3, autonomy="L3")
    tgts = [p.target_id for p in plans if p.account_id == acc.id]
    check("计划不选已回答过的目标位", used.id not in tgts, f"选了 {tgts}")
    check("计划退回到未用过的目标位", fresh.id in tgts, f"选了 {tgts}")
    db.close()


def test_inflight_cap_blocks_second_task() -> None:
    """已有 1 条在途任务时,知乎号(平台日限 1)不再排第二条。"""
    from app.services.strategist import Strategist

    db = _fresh_db()
    acc, _, _, _ = _seed(db, pending_task=True)
    plans = Strategist(db).plan(n=3, autonomy="L3")
    check("在途任务已占满日限 → 不再排新任务",
          all(p.account_id != acc.id for p in plans),
          f"仍排了 {[p.account_id for p in plans]}")
    db.close()


def test_school_mismatch_excluded() -> None:
    """素材写了 A 校,不许投进 B 校的吧（2026-11-20 实测工单）。

    现场:素材 #32「南航考研专业课真题有人要吗」被派进 **长安大学吧**
    (task#68)。领域闸判它兼容(考研资料 → 大学吧)所以放行,但读者看到的是
    "在长安大学的吧里卖南航真题" —— 这不是领域错配,是**错配学校**,比领域
    错配更容易被吧务当广告删。
    """
    from app.db.models import (Account, AccountProfile, Material, Target)
    from app.services.strategist import Strategist

    db = _fresh_db()
    acc = Account(platform="tieba", label="t-tb", nickname="测试吧号",
                  state="healthy", warm_level=90, enabled=True,
                  created_at=datetime.now() - timedelta(days=60))
    db.add(acc)
    db.flush()
    db.add(AccountProfile(account_id=acc.id, domain="考研资料",
                          consistency_score=1.0, chronotype="day"))
    other = Target(platform="tieba", kind="forum", key="长安大学",
                   domain="考研资料")
    generic = Target(platform="tieba", kind="forum", key="考研",
                     domain="考研资料")
    db.add_all([other, generic])
    mat = Material(title="南航考研专业课真题有人要吗",
                   body="整理了一份南航的考研专业课真题，主要是这几个科目的历年卷子。"
                        * 3,
                   domain="考研资料", platform_hint="tieba", state="pending")
    db.add(mat)
    db.commit()

    plans = Strategist(db).plan(n=3, autonomy="L3")
    tgts = [p.target_id for p in plans if p.material_id == mat.id]
    check("同一份素材没被投进别校的吧", other.id not in tgts, f"选了 {tgts}")
    check("通用吧(考研吧)仍然可用", generic.id in tgts, f"选了 {tgts}")
    db.close()


def main() -> int:
    print("计划层目标位/名额判据")
    test_answered_target_excluded()
    test_inflight_cap_blocks_second_task()
    test_school_mismatch_excluded()
    print()
    if FAILS:
        print(f"✗ {len(FAILS)} 项失败:{', '.join(FAILS)}")
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
