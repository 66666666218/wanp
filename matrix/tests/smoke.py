# -*- coding: utf-8 -*-
"""端到端冒烟测试:**验证框架各层联通**,不是单元测试。

跑法:
    python tests/smoke.py

覆盖:建表 → 登记账号 → 采集(真跑) → 抽链判盘型 → 仿写(无 LLM 时退回原文)
      → Agent 出计划 → 发帖门禁拦截 → 矩阵体检 → 核心算法自检
"""
from __future__ import annotations

import os
import random
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ★ 冒烟测试用**独立的库**并每次重建:否则历史脏数据会让"重复登记"之类的
#   体检项一直报警,而且采集结果会互相污染,测试就不可重复了。
_SMOKE_DB = ROOT / "data" / "smoke.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_SMOKE_DB.as_posix()}"
# ★ 关掉真实网络探针:冒烟不联网验证出口,也不该被出口探测的超时拖慢
os.environ["EGRESS_PROBE_ENABLED"] = "false"
# ★ WAL 副产品一起清:只删主库留着 -wal,下次开库时会拿旧 WAL 找不存在的页
for _suffix in ("", "-wal", "-shm"):
    _p = Path(str(_SMOKE_DB) + _suffix)
    if _p.exists():
        _p.unlink()

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("smoke")

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "✓" if ok else "✗"
    print(f"  {mark} {name}" + (f" —— {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def _drop_account(db, *accs) -> None:
    """按 FK 依赖顺序删号(2026-10-22 夜审第 4 轮:冒烟账号卫生)。

    ★ 为什么需要它:冒烟各组 register 的号原来**从不删除**,单次运行里越积
      越多(17 个)—— 后面各组的 `.first()`/`.all()`/`validate_isolation`
      看到的账号池被前人的行占着,正是第 ㉛ 条"受控池要清到被测查询的
      完整范围"的账号版。库每次重建,所以不跨次污染,但**单次内**"哪条
      断言在测哪个号"会变得说不清。
    ★ `Account.profile` 关系没配 cascade:直接删号会把子行 FK 置 NULL,
      撞 `account_profiles.account_id` 的 NOT NULL(第 1 轮实测踩过)——
      必须按依赖顺序先删子表。`Decision.account_id` 是**纯 Integer 无
      FK**,不用管(决策审计记录留着)。
    """
    from app.db.models import (Account, AccountEvent, AccountProfile,
                               Credential, Identity, PostMetric, PublishTask,
                               Proxy, PublishedPost, WarmLog, WarmScore)

    for acc in accs:
        if acc is None:      # finally 里允许传未创建的号(防 NameError 掩蔽原始异常)
            continue
        for (_pid,) in db.query(PublishedPost.id).filter(
                PublishedPost.account_id == acc.id).all():
            db.query(PostMetric).filter(
                PostMetric.post_id == _pid).delete(synchronize_session=False)
        # ★ 绑定在号侧(2026-10-25 起):删号前解绑;出口行没人再绑就一并删
        #   (纯 Integer 无 FK,不拦 —— 留着就是"绑着一个不存在的号"的孤儿行)
        _pid_b = acc.proxy_id
        acc.proxy_id = None
        acc.warmup_until = None
        for _mdl in (PublishedPost, PublishTask, WarmLog, WarmScore,
                     AccountEvent, Credential, Identity, AccountProfile):
            db.query(_mdl).filter(
                _mdl.account_id == acc.id).delete()
        db.delete(acc)
        if _pid_b is not None and not db.query(Account).filter(
                Account.proxy_id == _pid_b).count():
            db.query(Proxy).filter(
                Proxy.id == _pid_b).delete(synchronize_session=False)
    db.commit()


def _detach_task_refs(db) -> None:
    """解除所有帖子对发布任务的引用(FK 一致清池的第一步)。

    ★ 为什么需要(2026-10-26 夜审第 3 轮实测根因):第 14 组的 fb_post 是
      **永生夹具**(它挂的 account 1 从不删),却带着 `task_id` 指着一条任务;
      而 31/32 组的清池要把任务整表删掉(给后面组的受控队列让位)。直接删
      父行会留下悬垂 `task_id` —— 平时不炸是两个巧合叠出来的:① SQLite 对
      无 WHERE 的 DELETE 走 truncate 优化,FK 检查挪到语句末;② 第 14 组
      **故意**插的孤儿任务(`account_id=999999`,raw 连接关 FK 硬插的脏数据
      夹具)让这条删除**静默跳过 FK 检查**(实测 `foreign_key_check` 实锤
      悬垂)。rowid 一旦被后面的组复用,悬垂引用就变成实心引用,届时任何
      删任务的清理都会 FK 崩(第 48 组 `_drop_account` 当场复现)。
    ★ 修法=清池先解引用:删掉的父行本来就不该还有子行指着,解引用之后
      无过滤删才是**真的** FK 一致,不依赖任何 SQLite 怪癖。
    """
    from app.db.models import PublishedPost

    db.query(PublishedPost).filter(
        PublishedPost.task_id.isnot(None)).update(
            {"task_id": None}, synchronize_session=False)


def main() -> int:
    print("\n=== 1. 数据库 ===")
    from app.db.database import get_session_factory, init_db

    p = init_db()
    check("建表", p.exists() if hasattr(p, "exists") else bool(p), str(p))

    print("\n=== 2. 核心算法自检 ===")
    from app.services.bionic import bionic_delay, post_delay, reading_time
    from app.services.obfuscator import obfuscate, obfuscate_variants
    from app.services.similarity import jaccard, pairwise_min_distance

    # ★ 用 P95/中位 而不是 max/中位:max 是单点极值,200 个样本里
    #   "最大值恰好没到 2 倍中位"的概率虽然小但非零 —— 那会让这条断言
    #   时红时绿(flaky),而 flaky 的测试比没有测试更糟:大家会开始忽略它。
    ds = [bionic_delay(60, 300) for _ in range(600)]
    med = sorted(ds)[len(ds) // 2]
    p95 = sorted(ds)[int(len(ds) * 0.95)]
    check("对数正态延迟在区间内", all(60 <= d <= 300 * 2.2 for d in ds),
          f"min={min(ds):.0f} max={max(ds):.0f} 中位={med:.0f}")
    check("延迟有长尾(非均匀)", p95 > 1.3 * med,
          f"P95/中位={p95 / med:.2f}")
    check("发帖间隔不低于硬门槛", post_delay() >= 180)

    # ★ 周末减免(weekend_relief=0.8)是唯一能把节律系数压到 1 以下的路径,
    #   而 bionic_delay 乘完节律原来**只夹了上限没夹下限** —— 周六/周日
    #   非凌晨时段约 17% 的延迟跌破 delay_min(60s → 48s),这条 FROZEN
    #   硬门槛被静默突破(2026-10-17 07:21 周六基线冒烟抓到,前几轮夜审
    #   都跑在凌晨 quiet 系数 ≥1.5 盖住 0.8、或工作日,结构性看不到)。
    #   **注入周六 now**,不依赖跑测试那天是周末 —— 夜审窗口 22:00-09:00
    #   只在周末 07-09 点才撞得上这个时段,必须显式造。
    #   ⚠️ 用别名导入:本函数第 11 组里 `from datetime import datetime`
    #   把 datetime 变成了 main() 的局部变量,在它之前执行的行不能直接用。
    from datetime import datetime as _dt

    _sat = _dt(2026, 10, 17, 10, 0)         # 周六 10 点(非静默时段)
    _fri = _dt(2026, 10, 16, 10, 0)         # 周五 10 点(对照组)
    wknd = [bionic_delay(60, 300, now=_sat) for _ in range(600)]
    wdy = [bionic_delay(60, 300, now=_fri) for _ in range(600)]
    check("周末减免不跌破 delay_min 下限(乘完节律要夹下限,不止夹上限)",
          all(60 <= d <= 300 * 2.2 for d in wknd),
          f"min={min(wknd):.0f} max={max(wknd):.0f}")
    check("周末减免仍然生效(中位更低,不是把系数掰回 1 假装修)",
          sorted(wknd)[len(wknd) // 2] < sorted(wdy)[len(wdy) // 2],
          f"周末中位={sorted(wknd)[len(wknd) // 2]:.0f} "
          f"工作日={sorted(wdy)[len(wdy) // 2]:.0f}")

    # ★ 静默时段跨零点(2026-10-23 夜审第 5 轮):判据以前是
    #   `quiet_from <= h < quiet_to` 的字面量,publisher 的"静默时段"门禁和
    #   bionic 的昼夜系数**各写一份** —— 而配成 22→6 这种自然写法时,
    #   那个式子在**任何小时都不成立**:静默段静默失效,凌晨照常发帖
    #   (机器特征),零告警、零测试覆盖。两处收进
    #   `bionic.in_quiet_hours` 单一来源,这里锁边界(注入 now,不靠跑测
    #   试那天是几点)。
    from app.services.bionic import in_quiet_hours
    from config.settings import Settings

    _q_norm = Settings(quiet_from_hour=1, quiet_to_hour=7)      # 默认写法
    _q_wrap = Settings(quiet_from_hour=22, quiet_to_hour=6)     # 跨零点
    _q_same = Settings(quiet_from_hour=5, quiet_to_hour=5)      # 起点=终点
    _q_bad = Settings(quiet_from_hour=25, quiet_to_hour=6)      # 越界
    check("静默段:默认区间含头不含尾",
          in_quiet_hours(_dt(2026, 10, 23, 1, 0), _q_norm)
          and not in_quiet_hours(_dt(2026, 10, 23, 7, 0), _q_norm)
          and not in_quiet_hours(_dt(2026, 10, 23, 12, 0), _q_norm))
    check("静默段:跨零点配置真的生效(22→6 盖住 23 点与 2 点)",
          in_quiet_hours(_dt(2026, 10, 23, 23, 0), _q_wrap)
          and in_quiet_hours(_dt(2026, 10, 24, 2, 0), _q_wrap)
          and not in_quiet_hours(_dt(2026, 10, 23, 6, 0), _q_wrap)
          and not in_quiet_hours(_dt(2026, 10, 23, 12, 0), _q_wrap))
    check("静默段:起点=终点视为不设(不是全天静默)",
          not any(in_quiet_hours(_dt(2026, 10, 23, _h, 0), _q_same)
                  for _h in range(24)))
    check("静默段:越界配置不炸也不生效(不猜)",
          not in_quiet_hours(_dt(2026, 10, 23, 3, 0), _q_bad))

    from app.infra.circuit import get_circuit, reset_circuit

    reset_circuit()
    key = f"smoke-{uuid.uuid4().hex[:6]}"
    for _ in range(5):
        get_circuit().record_fail("account", key)
    # ★ 必须**跨实例**断言:以前 `c = Circuit()` 自己 new 一个,状态在实例里,
    #   每次都是干净实例 → 连调 5 次还能过,那是假绿。真正的纪律是单例。
    check("连续失败触发熔断(单例跨实例可见)",
          get_circuit().is_open("account", key))
    check("熔断可升级", get_circuit().snapshot()[0]["level"] >= 1,
          str(get_circuit().snapshot()[0]))

    txt = "这是一段用于测试的正文内容。它包含两个句子。还有第三个句子。"
    vs = obfuscate_variants(txt, 3, 0.3)
    check("多版本生成", len(vs) == 3)
    # ★ 这是个**已知特性**,不是 bug:零宽字符被归一化剔除、语序不影响 bigram 集合,
    #   所以混淆骗得过哈希、骗不过查重。真正的多版本必须靠 LLM 改写不同人格。
    check("混淆降不了 bigram 相似度(已知特性)",
          pairwise_min_distance(vs) > 0.9,
          f"最像的一对={pairwise_min_distance(vs):.2f}")
    check("混淆确实改变了原文(骗得过哈希)", all(v != txt for v in vs))
    # ★ 混淆不许把链接打断:零宽字符/空格落进 URL,读者复制到的就是死链,
    #   转存换链的闭环断在最后一步。以前 obfuscator 的纪律写成"链接由调用方
    #   单独保护",但唯一调用方 make_material 对含链正文直接混淆 —— 密度 0.5
    #   实测 35 个零宽字符进正文、URL 被切碎(概率性,早期手动测试靠运气没撞上)。
    #   现在注入器自己跳过 URL 区间。多种子 × 高密度 × 两个注入器全开锁死。
    link_body = ("考研资料整理好了,大家自取。\n"
                 "链接:https://pan.quark.cn/s/abc123DEF 提取码:a1b2\n失效不补哦。")
    url = "https://pan.quark.cn/s/abc123DEF"
    broken_seed = -1
    for seed in range(60):
        random.seed(seed)
        out = obfuscate(link_body, 0.9, spacing=True)
        if url not in out:
            broken_seed = seed
            break
    check("混淆不打断正文里的链接(零宽+空格注入都跳过 URL)",
          broken_seed < 0, f"seed={broken_seed} 时 URL 被破坏" if broken_seed >= 0
          else "60 个种子全过")
    check("混淆仍能改变含链正文(保护链接不等于不混淆)",
          any(obfuscate(link_body, 0.9) != link_body for _ in range(5)))
    check("相同文本相似度为 1", abs(jaccard(txt, txt) - 1.0) < 1e-6)
    check("无关文本相似度低", jaccard(txt, "完全不相干的另一段话") < 0.3)
    check("停留时长合理", 5 <= reading_time("字" * 600) <= 150)

    print("\n=== 3. 登记账号 + 指纹/画像 ===")
    with get_session_factory()() as db:
        from app.services.matrix import register, set_targets, validate_isolation

        a = register(db, "tieba", f"smoke-{uuid.uuid4().hex[:6]}", domain="考研资料")
        set_targets(db, a.id, ["考研吧", "考研资料吧"])
        check("账号已登记", a.id is not None, f"id={a.id}")
        check("自动分配指纹", bool(a.id))
        check("画像带领域", (a.profile.domain if a.profile else "") == "考研资料")
        # ★ 只校验**硬问题**(IP 连坐 / 重复登记)。UA 重复是软警告 ——
        #   兜底 UA 池有限,多人共用时会撞,不该让它把体检变成噪音。
        hard = [p for p in validate_isolation(db)
                if p.startswith("IP") or p.startswith("重复登记")
                or p.startswith("账号标识")]
        check("隔离体检无硬问题", not hard, "; ".join(hard[:2]))

    print("\n=== 4. 采集(贴吧匿名真跑)===")
    with get_session_factory()() as db:
        from app.db.models import PanLink, SourcePost
        from app.services.harvester import harvest

        # ★ 以前这里硬判 `stat["rows"] > 0`。实测:短时间内连跑十几次,
        #   贴吧会限流返回 0 条 —— 于是冒烟随贴吧的心情时红时绿。
        #   **flaky 的测试比没有更糟**(大家会开始忽略它),所以拆开两种"空":
        #   链路抛异常 = 真故障(判失败);平台本轮无产出 = 外部状态(不判失败)。
        try:
            stat = harvest(db, "tieba", ["考研资料 网盘"], "", limit=10)
            ok_collect = True
        except Exception as exc:  # noqa: BLE001
            stat, ok_collect = {"rows": 0, "new_links": 0}, False
            print(f"  ! 采集抛异常:{type(exc).__name__}: {exc}")
        check("采集链路不报错(0 条可能是平台侧限流,不算失败)",
              ok_collect, str(stat))

        # ★ 平台侧无产出时用合成源帖兜底:下游(仿写 / 养号挑帖 / 回流)都要
        #   有数据才能跑完 17 组。合成数据只补"有没有",不伪造"采得好不好" ——
        #   命中率、去重这类真指标在平台有产出时照样在断言。
        # ★ 2026-10-19 修:判据原来用"源帖数为 0",而这里要兜底的是**盘链** ——
        #   本轮实测平台回了 19 条源帖但 0 条带链,兜底没触发,两条断言直接红。
        #   兜底的判据必须和**被断言的对象**一致。
        if db.query(PanLink).count() == 0:
            _tid = str(int(uuid.uuid4().int % 10 ** 10))
            sp = SourcePost(platform="tieba",
                            origin_url=f"https://tieba.baidu.com/p/{_tid}",
                            author_name="smoke-synth",
                            title="冒烟合成源帖(平台侧无产出时兜底)",
                            # ★ 用 snippet(SourcePost.content 已于 2026-10-18 删除,
                            #   写 content= 会 TypeError —— 这段兜底以前从未真正跑过)
                            snippet="百度网盘 https://pan.baidu.com/s/1smoke 提取码 abcd",
                            keyword="考研资料 网盘",
                            metrics='{"comment_count":3,"liked_count":1}')
            db.add(sp)
            db.flush()
            db.add(PanLink(origin_url=f"https://pan.baidu.com/s/1smoke-"
                                      f"{uuid.uuid4().hex[:6]}",
                           kind="baidu", status="pending"))
            db.commit()
            print(f"  ! 平台侧无产出,已插入合成源帖 tid={_tid} 兜底下游")

        n_src = db.query(SourcePost).count()
        n_pan = db.query(PanLink).count()
        # ★ 断言"累计有盘链"而不是"本轮新增" —— 贴吧搜索结果会重叠,
        #   第二轮的新增完全可能是 0,那不代表链路坏了。
        check("抽到盘链(累计)", n_pan > 0,
              f"本轮新链 {stat['new_links']},累计 {n_pan}")
        check("源帖已落库", n_src > 0, f"{n_src} 条")
        check("盘链已落库", n_pan > 0, f"{n_pan} 条")

        kinds = {}
        for r in db.query(PanLink).all():
            kinds[r.kind] = kinds.get(r.kind, 0) + 1
        check("盘型只落在三家内",
              set(kinds) <= {"baidu", "quark", "xunlei"}, str(kinds))

        # 幂等:再采一次。★ 注意贴吧搜索结果本身会变(新帖涌入),所以
        #   正确的检验不是"总数不变",而是"库里不存在重复 origin_url"
        harvest(db, "tieba", ["考研资料 网盘"], "", limit=5)
        from sqlalchemy import text

        dup = db.execute(text("SELECT origin_url, COUNT(*) c FROM source_posts "
                              "GROUP BY origin_url HAVING c > 1")).all()
        check("库内无重复源帖(去重键生效)", not list(dup), f"{len(list(dup))} 条重复")
        dup_pan = db.execute(text("SELECT origin_url, COUNT(*) c FROM pan_links "
                                  "GROUP BY origin_url HAVING c > 1")).all()
        check("库内无重复盘链(去重键生效)", not list(dup_pan))

        # --- 待办④写入点(2026-10-18):engagement/competition 从采集数据聚合 ---
        # ★ 以前这两个字段(score_target 45% 权重)没有任何写入点,恒为 -1
        #   = 恒定中性分。现在 harvest 轮末从 SourcePost 聚合(harvester.
        #   _refresh_target_stats):engagement=采集帖平均回复数(0-10),
        #   competition=采集帖数/5(0-10)。
        # 打桩打在**真实调用点**:harvest() 里 `get_adapter(platform)` 用的是
        # harvester 模块级导入 → patch app.services.harvester.get_adapter。
        import app.services.harvester as _hv
        from app.db.models import Target
        from app.services.strategist import score_target
        from sqlalchemy import func, select

        _f1 = f"smoke-forum-{uuid.uuid4().hex[:6]}"
        _f2 = f"smoke-forum-{uuid.uuid4().hex[:6]}"
        _base = f"https://tieba.baidu.com/p/{uuid.uuid4().int % 10 ** 10}"

        class _FakeSearchAdapter:
            def search(self, keywords, cookie="", limit=20, account=None,
                       pages=1, rn=20):
                return [
                    {"url": f"{_base}1", "uid": "u1", "name": "甲",
                     "snippet": "s1", "forum_name": _f1,
                     "metrics": {"comment_count": 5}},
                    {"url": f"{_base}2", "uid": "u2", "name": "乙",
                     "snippet": "s2", "forum_name": _f1,
                     "metrics": {"comment_count": 15}},
                    # 无 metrics 的行按 0 回复进分母(没测到≠不存在)
                    {"url": f"{_base}3", "uid": "u3", "name": "丙",
                     "snippet": "s3", "forum_name": _f1, "metrics": {}},
                    # 单帖 35 回复 → 平均 35,被 clamp 到 10(量纲上限)
                    {"url": f"{_base}4", "uid": "u4", "name": "丁",
                     "snippet": "s4", "forum_name": _f2,
                     "metrics": {"comment_count": 35}},
                ]

        _orig_getad = _hv.get_adapter
        _hv.get_adapter = lambda plat: _FakeSearchAdapter()
        try:
            stat2 = harvest(db, "tieba", ["smoke 网盘"], "", limit=10)
        finally:
            _hv.get_adapter = _orig_getad

        check("采集轮末刷目标位(两个吧都聚合到)",
              stat2.get("targets_refreshed") == 2, str(stat2))
        t1 = db.scalars(select(Target).where(Target.platform == "tieba",
                                             Target.key == _f1)).first()
        t2 = db.scalars(select(Target).where(Target.platform == "tieba",
                                             Target.key == _f2)).first()
        check("采集行落 forum_name(聚合键;以前 SourcePost 没这列)",
              t1 is not None and t2 is not None
              and db.scalar(select(func.count()).select_from(SourcePost).where(
                  SourcePost.forum_name == _f1)) == 3,
              f"{_f1} 3 行")
        # engagement=平均回复(5+15+0)/3=6.667;competition=3 帖/5=0.6
        check("engagement 写真值(平均回复数,不是恒定 -1)",
              t1 is not None and abs(t1.engagement - 6.667) < 0.001,
              f"engagement={getattr(t1, 'engagement', None)}")
        check("competition 写真值(采集帖数/5)",
              t1 is not None and abs(t1.competition - 0.6) < 0.001,
              f"competition={getattr(t1, 'competition', None)}")
        # 35 回复被 clamp 到 10:量纲是 0-10,超了也不能把公式冲爆
        check("engagement 夹上限(单帖 35 回复 → 10)",
              t2 is not None and abs(t2.engagement - 10.0) < 0.001,
              f"engagement={getattr(t2, 'engagement', None)}")
        # score_target 消费真值:surv=-1→50,engage 6.667→66.67,comp 0.6→94
        # (50×0.4 + 66.67×0.25 + 94×0.2) = 55.47(不是两个中性 50 的 50.0)
        check("score_target 用真值算分(不是恒定中性)",
              t1 is not None and abs(score_target(db, t1) - 55.47) < 0.01,
              f"score={score_target(db, t1) if t1 else None}")
        # competition 上限:原有 1 帖 + 补 50 帖 = 51 帖 → 51/5=10.2 夹到 10。
        # 直接补行再调聚合,不凑 51 行假适配器返回(那只是把 for 循环搬进测试)。
        # ★ URL 必须保持数字 tid 形状:`pick_thread_ids` 取**最新 50 条**采 tid,
        #   非数字形状的夹具行会把真帖挤出窗口,把第 11 组的断言带红(实测踩过)。
        for _i in range(50):
            db.add(SourcePost(platform="tieba",
                              origin_url=f"https://tieba.baidu.com/p/{9100000000 + _i}",
                              forum_name=_f2))
        db.commit()
        _hv._refresh_target_stats(db, "tieba", {_f2})
        t2 = db.get(Target, t2.id)
        check("competition 夹上限(51 帖 → 10)",
              abs(t2.competition - 10.0) < 0.001,
              f"competition={t2.competition}")
        # ★ 用完即清:这 50 行是夹具,不删会把"最新 50 条"窗口(第 11 组
        #   pick_thread_ids 的素材源)整个换成假 tid,下游组的池子就被污染了。
        db.execute(SourcePost.__table__.delete().where(
            SourcePost.forum_name == _f2, SourcePost.author_name == ""))
        db.commit()

        # --- 老行补码:夸克也要补(2026-10-24 夜审第 1 轮)---
        # 带码夸克分享的码只在正文里(URL 不带 ?pwd=):`code_for_link` 以前
        # 只认百度 `/s/1` ⇒ 夸克行 src_pwd 恒空 ⇒ 转存 stoken 401 报
        # "提取码错误"反复重试。打桩仍打在真实调用点(_hv.get_adapter)。
        # 不带 forum_name ⇒ 不建目标位、不刷聚合,夹具不污染别的组。
        _qurl = f"https://pan.quark.cn/s/smokeBF{uuid.uuid4().hex[:8]}"
        _purl = f"https://tieba.baidu.com/p/{9200000000 + int(uuid.uuid4().int % 10 ** 6)}"
        db.add(PanLink(origin_url=_qurl, kind="quark", status="pending",
                       src_pwd=""))
        db.commit()

        class _FakeBFAdapter:
            def search(self, keywords, cookie="", limit=20, account=None,
                       pages=1, rn=20):
                return [{"url": _purl, "uid": "ubf", "name": "补码",
                         "snippet": f"好东西 链接:{_qurl} 提取码:q7r8",
                         "pan_link": _qurl, "pan_links": [_qurl]}]

        _hv.get_adapter = lambda plat: _FakeBFAdapter()
        try:
            harvest(db, "zhihu", ["smoke 网盘"], "", limit=10)
        finally:
            _hv.get_adapter = _orig_getad
        _bf_row = db.scalars(select(PanLink).where(
            PanLink.origin_url == _qurl)).first()
        check("★ 夸克老行也补码(补码不再只补百度;旧构型恒空 ⇒ 401 重试)",
              _bf_row is not None and (_bf_row.src_pwd or "") == "q7r8",
              f"src_pwd={getattr(_bf_row, 'src_pwd', None)!r}")
        # 收夹具:源帖 + 盘链(按唯一 url 删,不动别人的行)
        db.execute(SourcePost.__table__.delete().where(
            SourcePost.origin_url == _purl))
        db.execute(PanLink.__table__.delete().where(
            PanLink.origin_url == _qurl))
        db.commit()

        # --- hit_rate 口径(2026-10-24 夜审第 4 轮):统计必须与入库同源 ---
        # 入库循环吃 `pan_links or [pan_link]` 双形态;hit_rate 以前只数单数键
        # (`r.get('pan_link')`)。今天三家 vendor 都同刻设两个键 ⇒ 数字不会错,
        # 但口径分两份必漂移:哪个 vendor 改成只发射 pan_links(知乎/微博已有
        # 这形状),链接照常入库、指标静默读 0%(第 ⑤ 条判据接不到信号)。
        # 三种形状各一行:只复数(必须算)/ 只单数(贴吧形状,必须算)/ 都无(不算)。
        _f3 = f"smoke-forum-{uuid.uuid4().hex[:6]}"
        _tid3 = int(uuid.uuid4().int % 10 ** 10)
        _only_plural = f"https://pan.baidu.com/s/1smokepl{uuid.uuid4().hex[:6]}"
        _only_singular = f"https://pan.baidu.com/s/1smokesg{uuid.uuid4().hex[:6]}"

        class _LinksShapeAdapter:
            def search(self, keywords, cookie="", limit=20, account=None,
                       pages=1, rn=20):
                return [
                    {"url": f"https://tieba.baidu.com/p/{_tid3}1", "uid": "u5",
                     "name": "戊", "snippet": "s5", "forum_name": _f3,
                     "pan_links": [_only_plural]},
                    {"url": f"https://tieba.baidu.com/p/{_tid3}2", "uid": "u6",
                     "name": "己", "snippet": "s6", "forum_name": _f3,
                     "pan_link": _only_singular},
                    {"url": f"https://tieba.baidu.com/p/{_tid3}3", "uid": "u7",
                     "name": "庚", "snippet": "s7", "forum_name": _f3},
                ]

        _hv.get_adapter = lambda plat: _LinksShapeAdapter()
        try:
            stat3 = harvest(db, "tieba", ["smoke 网盘 hit"], "", limit=10)
        finally:
            _hv.get_adapter = _orig_getad
        # 2/3 行有链 ⇒ 67%;旧口径(只数单数键)会读 33% —— 复数行被漏数
        check("hit_rate 两种 vendor 形状都算命中(不只单数键)",
              stat3.get("hit_rate") == "67%", str(stat3))
        # 收集侧物证:只带 pan_links 的链真落了库(不是只统计漂亮、东西没进)
        check("只带 pan_links 的链也落库(统计与入库同源)",
              db.scalar(select(func.count()).select_from(PanLink).where(
                  PanLink.origin_url == _only_plural)) == 1)
        # 收夹具:源帖(按 forum 删)+ 两条盘链(按唯一 url 删),不动别人的行
        db.execute(SourcePost.__table__.delete().where(
            SourcePost.forum_name == _f3))
        db.execute(PanLink.__table__.delete().where(
            PanLink.origin_url.in_([_only_plural, _only_singular])))
        db.commit()

    print("\n=== 5. 仿写(无 LLM 应安全退回)===")
    with get_session_factory()() as db:
        from app.db.models import PanLink, SourcePost
        from app.services.rewriter import make_material, persona_for

        import uuid as _u

        sp = db.query(SourcePost).first()
        pan = db.query(PanLink).first()
        # ★ 用随机正文,避免与历史物料撞车被去重拦下(那也是正确行为,但会掩盖本节意图)
        mats = make_material(db, source_post=sp, pan_link=pan,
                             domain="考研资料", n_variants=2,
                             title=f"冒烟测试标题 {_u.uuid4().hex[:8]}",
                             body=f"这是一段冒烟测试专用正文 {_u.uuid4().hex}"
                                  f" 用于验证物料生成与降级逻辑。")
        check("物料已生成", len(mats) >= 1, f"{len(mats)} 条")
        # ★ 没配 LLM 时不能假装生成了 2 个"不同"版本 —— 必须老实降级为 1
        #   ★ 2026-10-19 修:这条以前**依赖真实 .env**(配了 LLM 就红)。
        #     改成**显式造一个"无 LLM"的 Settings** —— 判据测的是降级逻辑,
        #     不是"我今天配没配 key"(第 17 条:依赖环境的断言必 flaky)。
        from config.settings import Settings as _St

        _no_llm = _St(llm_base_url="", llm_api_key="")
        _mats2 = make_material(db, source_post=sp, pan_link=pan,
                               domain="考研资料", n_variants=2, st=_no_llm,
                               title=f"冒烟无LLM标题 {_u.uuid4().hex[:8]}",
                               body=f"这是一段无LLM的冒烟正文 {_u.uuid4().hex}")
        check("无 LLM 时多版本降级为 1", len(_mats2) == 1, f"{len(_mats2)} 条")
        check("人格按时段轮换", persona_for("技术老炮,随性", 21) == "技术老炮")

        # ★ 无 LLM 退路也必须把链换对:退回的原文带的是**原作者**的链,
        #   照原样发 = 帮别人导流,转存换链全白干。两条路径都要兜住:
        #   原链在正文里 → 就地替换;原文没链 → 明文拼上我们的链。
        ours = f"https://pan.quark.cn/s/smokeOUR{_u.uuid4().hex[:8]}"
        origin = f"https://pan.quark.cn/s/smokeORIG{_u.uuid4().hex[:8]}"
        pan2 = PanLink(origin_url=origin, kind="quark", status="done",
                       our_url=ours)
        db.add(pan2)
        db.commit()
        mats2 = make_material(db, source_post=sp, pan_link=pan2,
                              domain="考研资料",
                              title=f"冒烟换链标题 {_u.uuid4().hex[:8]}",
                              body=f"资料都整理好了 {origin} 需要的自取 "
                                   f"{_u.uuid4().hex[:8]}。")
        check("无 LLM 退路:原链被换成我们的链(不帮别人导流)",
              bool(mats2) and origin not in mats2[0].body
              and ours in mats2[0].body,
              mats2[0].body[-60:] if mats2 else "无物料")
        mats3 = make_material(db, source_post=sp, pan_link=pan2,
                              domain="考研资料",
                              title=f"冒烟拼链标题 {_u.uuid4().hex[:8]}",
                              body=f"纯文字正文,没有任何链接 {_u.uuid4().hex[:8]}。")
        check("无 LLM 退路:原文没链就明文拼上我们的链",
              bool(mats3) and ours in mats3[0].body,
              mats3[0].body[-60:] if mats3 else "无物料")

        # ★ 同批次多版本的两两散度,靠"每个版本入库前跟 history(含同批次
        #   先入库版本)全量比过"保证 —— 不是事后再补一条 pairwise 复查
        #   (那条警告是死代码,第 6 轮已删,原因见 rewriter.py 注释)。
        #   打桩 LLM 把这条真机制锁住:互不撞车时全进、互相撞车时后进的被拦。
        import app.services.rewriter as _rw
        from config.settings import get_settings

        _orig_rewrite_one = _rw.rewrite_one
        try:
            _seq = {"n": 0}

            def _fake_distinct(t_, b_, my_link="", persona="", platform="",
                               st=None):
                _seq["n"] += 1
                return (f"冒烟多版本标题 {_seq['n']}",
                        f"版本{_seq['n']} " + uuid.uuid4().hex * 3)

            _rw.rewrite_one = _fake_distinct
            mats4 = make_material(db, domain="考研资料", n_variants=3,
                                  title="冒烟多版本", body="占位正文")
            check("打桩 LLM:多版本互不撞车时全部入库", len(mats4) == 3,
                  f"{len(mats4)} 条")
            _th = get_settings().similarity_threshold
            _worst = (pairwise_min_distance([m.body for m in mats4])
                      if len(mats4) >= 2 else 0.0)
            check("同批次入库版本两两相似度 < 阈值(查值,不是查条数)",
                  _worst < _th, f"最像的一对={_worst:.2f} 阈值={_th}")

            _same_body = "同一段正文 " + uuid.uuid4().hex * 3

            def _fake_same(t_, b_, my_link="", persona="", platform="",
                           st=None):
                return ("冒烟撞车标题", _same_body)

            _rw.rewrite_one = _fake_same
            mats5 = make_material(db, domain="考研资料", n_variants=3,
                                  title="冒烟撞车", body="占位正文")
            check("同批次版本互相撞车时,后进的被 history 拦下"
                  "(被删警告背后的真机制)", len(mats5) == 1,
                  f"{len(mats5)} 条")
        finally:
            _rw.rewrite_one = _orig_rewrite_one

    print("\n=== 6. 决策 Agent ===")
    with get_session_factory()() as db:
        from app.services.strategist import Bandit, Strategist

        from app.services.matrix import register as reg

        st = Strategist(db)
        check("冷启动判定", st.cold_start() is True)
        # ★ 断言"真出了计划"而不是"返回了个 list" —— 空 list 也是 list,那是假绿。
        #   plan 只挑 `can_post` 且 warm_level ≥ warm_post_gate 的号,所以先造一个。
        pro = reg(db, "tieba", f"smoke-pro-{uuid.uuid4().hex[:6]}",
                  domain="考研资料")
        pro.state = "healthy"
        pro.warm_level = 60
        db.add(pro)
        db.commit()
        plans = st.plan(n=3)
        check("Agent 出计划(非空)", len(plans) > 0, f"{len(plans)} 条")
        check("计划落在可用账号上",
              all(p.account_id == pro.id for p in plans) if plans else True)

        b = Bandit(db)
        key = f"smoke-{id(db)}|None|21"
        before = [x for x in b.stats() if x["arm"] == key]
        check("冷启动先验 α=β=1", not before or (before[0]["alpha"] == 1.0
                                                 and before[0]["beta"] == 1.0))
        b.update(key, True)
        b.update(key, True)
        b.update(key, False)
        s = [x for x in b.stats() if x["arm"] == key]
        # 先验(1,1) + 2 成功 + 1 失败 = α=3, β=2
        check("TS 臂更新正确", bool(s) and s[0]["alpha"] == 3.0
              and s[0]["beta"] == 2.0, str(s[0]) if s else "")
        # ★ 用完即清(2026-10-22 夜审第 4 轮):pro 只服务本组的计划断言,
        #   留着会进后面各组的账号池(第 ㉛ 条账号版)。`.first()` fixture
        #   是第 3 组的 a,不删它。
        _drop_account(db, pro)

    print("\n=== 7. 发帖门禁(应拦截)===")
    with get_session_factory()() as db:
        from app.db.models import Account, Material
        from app.services.publisher import Gate, publish

        acc = db.query(Account).first()
        mat = db.query(Material).first()
        if acc and mat:
            ok, why = Gate(db).check(acc, mat)
            check("新号被门禁拦截", not ok, why)
            res = publish(db, acc, mat)
            check("publish 走门禁不硬发", not res.ok, res.error[:60])
        else:
            check("有账号与物料可测", False)

        # ★ 顶帖(auto_bump)失败也要过状态机(2026-10-23 夜审第 1 轮):
        #   这条路以前只返回错误串 —— 被限流时账号永远 healthy,下轮照样顶
        #   (HARMFUL_STATES 的"禁止重试"对它形同虚设),且冒烟此前对它
        #   **零覆盖**。四条路径各配行为断言(第①条),桩打在真实调用点
        #   (`publisher.get_adapter` —— auto_bump 自己就是这么做适配器查找的)。
        import app.services.publisher as _pub
        from app.adapters.base import PublishResult
        from app.db.models import Alert as _AL7, PublishedPost as _PP7
        from app.services.matrix import register as _reg7
        from app.services.publisher import auto_bump as _auto_bump

        _bump_acc = None
        _orig_ga7 = _pub.get_adapter
        try:
            _bump_acc = _reg7(db, "tieba", f"smoke-bump-{uuid.uuid4().hex[:6]}",
                              "考研资料")
            # register 建的号是 unknown,而 auto_bump 的放行条件只认 healthy
            _bump_acc.state = "healthy"
            db.add(_bump_acc)
            db.commit()
            _bp = _PP7(account_id=_bump_acc.id, platform="tieba",
                       url="https://tieba.baidu.com/p/555001", tid="555001",
                       alive=True,
                       published_at=datetime.now() - timedelta(hours=2))
            db.add(_bp)
            db.commit()

            class _BumpAd:
                """假适配器:记录 comment 调用,按需抛异常/返回结果。"""

                def __init__(self, exc=None, res=None):
                    self.exc = exc
                    self.res = res
                    self.calls = 0

                def comment(self, account, tid, text):
                    self.calls += 1
                    if self.exc is not None:
                        raise self.exc
                    return self.res

            from aiotieba.exception import TiebaServerError

            # ① 限流原文上抛 → 账号映射 rate_limited,下轮放行条件直接挡回
            _ad_rl = _BumpAd(exc=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            _pub.get_adapter = lambda plat: _ad_rl
            _r1 = _auto_bump(db, _bp)
            check("顶帖被限流 → 账号映射 rate_limited(禁止重试落地)",
                  _bump_acc.state == "rate_limited", _bump_acc.state)
            check("顶帖失败落 publish_fail 告警(不是只有 return)",
                  db.query(_AL7).filter(
                      _AL7.kind == "publish_fail",
                      _AL7.key == str(_bump_acc.id)).count() == 1)
            _r2 = _auto_bump(db, _bp)
            check("rate_limited 的号下轮顶帖被挡回且不发请求",
                  _r2 is None and _ad_rl.calls == 1, f"calls={_ad_rl.calls}")

            # ② 对照:comment 成功 → 照常顶、bump_count+1、不罚账号
            #    (report(ok=True) 洗不掉 rate_limited,先手动恢复健康态)
            _bump_acc.state = "healthy"
            _bump_acc.cooldown_until = None
            db.add(_bump_acc)
            db.commit()
            _ad_ok = _BumpAd(res=PublishResult(
                True, url="https://tieba.baidu.com/p/555001", tid="555001"))
            _pub.get_adapter = lambda plat: _ad_ok
            _r3 = _auto_bump(db, _bp)
            check("顶帖成功照常计数", _r3 is not None and _r3.ok
                  and _bp.bump_count == 1, f"count={_bp.bump_count}")
            check("顶帖成功不罚账号(状态仍 healthy)",
                  _bump_acc.state == "healthy", _bump_acc.state)

            # ③ 适配器未实现(adapter: 分支)不罚账号 —— 与 publish 同一口径
            _ad_ni = _BumpAd(exc=NotImplementedError("comment 未接"))
            _pub.get_adapter = lambda plat: _ad_ni
            _r4 = _auto_bump(db, _bp)
            check("适配器未实现不罚账号(不是号的错)",
                  (not _r4.ok) and _bump_acc.state == "healthy"
                  and _ad_ni.calls == 1, _bump_acc.state)

            # ④ 业务失败(ok=False 且文案带真实原因)同样回写状态机
            _ad_biz = _BumpAd(res=PublishResult(
                False, error="回帖缺 tid(拿到 '')"))
            _pub.get_adapter = lambda plat: _ad_biz
            _r5 = _auto_bump(db, _bp)
            check("顶帖业务失败也回写(unknown 短冷却,不洗白)",
                  (not _r5.ok) and _bump_acc.state == "unknown",
                  _bump_acc.state)
        finally:
            _pub.get_adapter = _orig_ga7
            if _bump_acc is not None:
                db.query(_AL7).filter(
                    _AL7.key == str(_bump_acc.id)).delete(
                        synchronize_session=False)
                db.commit()
                _drop_account(db, _bump_acc)

    print("\n=== 8. 养号 / 存活 / 矩阵 ===")
    with get_session_factory()() as db:
        import app.services.warmer as _wm
        from app.services.matrix import overview, tier_of
        from app.services.survival import survival_rate
        from app.services.warmer import warm_account

        acc = db.query(Account).first()
        check("新号归为潜行档", tier_of(acc)[0] == "潜行号", str(tier_of(acc)))
        # ★ 把拟人等待摘掉:养号动作之间有 20-120s 的对数正态间隔,
        #   8 个动作能把冒烟拖到十几分钟。测的是链路通不通,不是节奏。
        _real_nap = _wm._nap
        _wm._nap = lambda sec: None
        try:
            r = warm_account(db, acc)
        finally:
            _wm._nap = _real_nap
        check("养号不崩", isinstance(r, dict), str(r)[:80])
        check("unknown 号也能进养号流程(闭环不能断)",
              "skipped" not in r, str(r)[:80])
        check("存活率无数据返回 -1", survival_rate(db) == -1.0)
        ov = overview(db)
        check("矩阵总览可用", ov["accounts"] >= 1, str(ov["tiers"]))

    print("\n=== 9. 凭据加密 ===")
    from app.infra.credentials import decrypt, encrypt

    blob = encrypt("hello-bduss")
    check("加解密往返", decrypt(blob) == "hello-bduss")
    check("错 key 解不出空串", decrypt("garbage") == "")

    print("\n=== 10. 出口与指纹(P0-4 / P0-5)===")
    with get_session_factory()() as db:
        from app.adapters.base import get_adapter
        from app.infra.egress import proxy_ready, request_context
        from app.infra.identity import load_headers, normalize_ua
        from app.services.matrix import register as reg
        from app.services.matrix import validate_isolation

        a2 = reg(db, "weibo", f"smoke-w-{uuid.uuid4().hex[:6]}", domain="影视资源",
                 proxy_url="http://127.0.0.1:9999")
        cm = request_context(a2, mobile=True)
        cd = request_context(a2)
        check("移动端取到移动端 UA", ("iPhone" in cm.ua) or ("Android" in cm.ua),
              cm.ua[:46])
        check("桌面端与移动端 UA 不混用", cd.ua != cm.ua and "iPhone" not in cd.ua)
        check("代理进了请求上下文", cm.via_proxy and cm.proxies is not None,
              cm.proxy_url)
        check("适配器也能拿到同一上下文",
              get_adapter("weibo").ctx(a2, mobile=True).via_proxy)
        ok, why = proxy_ready(db, a2.id)
        check("新绑代理未过 48h 预热 → 拦截", (not ok) and "预热" in why, why)
        check("请求头来自存档而非硬编码",
              load_headers(db, a2.id)["User-Agent"] == cd.ua)
        check("HeadlessChrome 被洗掉",
              "Headless" not in normalize_ua("Mozilla/5.0 HeadlessChrome/131"))
        # 静态护栏:适配器里再出现硬编码 UA 就是回退
        bad = sorted(f.name for f in (ROOT / "app" / "adapters").glob("*.py")
                     if "_UA" in f.read_text(encoding="utf-8"))
        check("适配器无硬编码 UA", not bad, str(bad))
        # ★ 判据是 **≥2 个裸号**(matrix.validate_isolation:`len(bare) > 1`):
        #   以前一直隐吃第 6 组泄漏的 pro 当第二张裸号 —— pro 用完即清后
        #   这条断言必红(2026-10-22 夜审第 4 轮实测)。fixture a 自己是裸号,
        #   再借一张才有"共用"。**自备,不偷前人的行。**
        a2b = reg(db, "weibo", f"smoke-w2-{uuid.uuid4().hex[:6]}",
                  domain="影视资源")
        warn = [p for p in validate_isolation(db) if "本机出口" in p]
        check("裸号共用本机出口会报警", len(warn) >= 1, "; ".join(warn[:1]))
        # ★ 用完即清(2026-10-22 夜审第 4 轮):a2 带代理、a2b 裸号,
        #   留着都会进后面各组的账号池(含 Proxy 孤儿行,助手一并清)。
        _drop_account(db, a2, a2b)

    print("\n=== 11. 养号参数口径 + 结果回流 ===")
    with get_session_factory()() as db:
        # ★ 不要在这里 `from datetime import datetime, timedelta`(2026-10-23
        #   夜审第 1 轮删):那会把 datetime/timedelta 变成 main() 的**局部
        #   变量**,在它之前执行的组(第 2/7 组实测)一裸用就 UnboundLocalError。
        #   模块顶部第 16 行本来就是同一批对象,裸用直接落全局即可。
        from app.db.models import Account, PublishedPost
        from app.services.survival import maybe_feedback
        from app.services.warmer import pick_actions, pick_thread_ids
        from config.settings import get_settings

        acc = db.query(Account).first()
        tids = pick_thread_ids(db, "tieba")
        check("能从采集库取到帖子 ID(逛的是真帖子)", len(tids) > 0, f"{len(tids)} 个")

        acts = pick_actions(db, acc, get_settings())
        check("养号动作有产出", len(acts) >= 1, f"{len(acts)} 个")

        # --- 知乎 page 动作的 id 形状(2026-10-22 待办⑥) ---
        #    `pick_thread_ids` 通用池里**回答与专栏并存**,而 `page` 打的是
        #    `api/v4/answers/{id}/comments`,专栏 id 上去必 404 ⇒ 每轮白丢
        #    一个动作。判据必须走 **URL 路径段**(两种 id 都是 19 位,
        #    长度没有判别力 —— 第 ㊱ 条)。
        from app.adapters.base import PlatformAdapter
        from app.adapters.zhihu import ZhihuAdapter
        from app.services import warmer as _wm38

        check("★ page 的形态要求由适配器给(平台知识不写进 Warmer)",
              ZhihuAdapter.PAGE_TARGET_PATH == "/answer/"
              and PlatformAdapter.PAGE_TARGET_PATH is None,
              f"知乎={ZhihuAdapter.PAGE_TARGET_PATH} / 基类={PlatformAdapter.PAGE_TARGET_PATH}")

        _real_recent38 = _wm38._recent_posts
        _POOL38 = [type("_R", (), {"origin_url": u})() for u in (
            "https://www.zhihu.com/answer/1111111111111111111",
            "https://zhuanlan.zhihu.com/p/2222222222222222222",
            "https://www.zhihu.com/question/333/answer/4444444444444444444",
            "https://zhuanlan.zhihu.com/p/5555555")]
        try:
            _wm38._recent_posts = lambda db_, plat, n=50: _POOL38   # type: ignore[assignment]
            _all38 = _wm38.pick_thread_ids(db, "zhihu")
            _ans38 = _wm38.pick_thread_ids(db, "zhihu", path="/answer/")
            check("★ 按路径段收窄:池子里 4 条只留下 2 条回答(专栏被剔)",
                  len(_all38) == 4 and len(_ans38) == 2,
                  f"通用={len(_all38)} / 回答={len(_ans38)}")
            check("★ 收窄后的 id 全部来自 `/answer/`(19 位与 7 位都要能收)",
                  set(_ans38) == {"1111111111111111111", "4444444444444444444"},
                  str(sorted(_ans38)))
            check("★ 专栏 id 一条都没漏进来(漏一条 = 翻页必 404)",
                  not (set(_ans38) & {"2222222222222222222", "5555555"}),
                  str(sorted(_ans38)))
            # 池子里**没有**回答时:`page` 不许排出来(排出来就是必失败动作)。
            # ★ 必须**自己造知乎号**:冒烟库里只有贴吧号,直接查会查不到,
            #   而"查不到就跳过"会让这条断言变成恒绿的假绿(第 ㉘ 条)——
            #   跳过也算 ✓ 的检查,等于没检查。
            _zh_acc38 = Account(platform="zhihu", label="smoke-zhihu-page38",
                                state="healthy", warm_level=30)
            db.add(_zh_acc38)
            db.commit()
            try:
                _wm38._recent_posts = lambda db_, plat, n=50: [      # type: ignore[assignment]
                    type("_R", (), {"origin_url": "https://zhuanlan.zhihu.com/p/999"})()]
                _seen38: set[str] = set()
                for _ in range(60):     # 动作是随机的,多取几轮才覆盖得到
                    for _a38 in _wm38.pick_actions(db, _zh_acc38, get_settings()):
                        if _a38.kind == "page":
                            _seen38.add(_a38.target or "(空)")
                check("★ 池子里没有回答时,`page` 一个都不排(不排必 404 的动作)",
                      not _seen38, f"排出了 {sorted(_seen38)[:3]}")

                # 反向:池子里有回答时 page **必须排得出来**(别把功能一起闸掉)
                _wm38._recent_posts = lambda db_, plat, n=50: [      # type: ignore[assignment]
                    type("_R", (), {"origin_url":
                                    "https://www.zhihu.com/answer/7777777777777777777"})()]
                _hit38 = 0
                _tgt38: set[str] = set()
                for _ in range(60):
                    for _a38 in _wm38.pick_actions(db, _zh_acc38, get_settings()):
                        if _a38.kind == "page":
                            _hit38 += 1
                            _tgt38.add(_a38.target or "(空)")
                check("★ 有回答素材时 page 照常排得出来(闸只挡错形状,不挡功能)",
                      _hit38 > 0, f"60 轮里排到 {_hit38} 次")
                check("★ 排出来的 page 只拿回答 id(不会混进专栏 id)",
                      _tgt38 <= {"7777777777777777777"}, str(sorted(_tgt38)[:3]))
            finally:
                # ★ 用完即清:这个号会进"账号总数"类统计,也会抢
                #   `query(Account).first()` 的位置(第 ㉛ 条)
                db.delete(_zh_acc38)
                db.commit()
        finally:
            _wm38._recent_posts = _real_recent38       # type: ignore[assignment]
        bad = [a.kind for a in acts
               if (a.kind in ("browse", "like", "comment", "page", "comments",
                              "profile") and not a.target)
               or (a.kind == "follow" and not a.forum)
               or (a.kind == "search" and not a.payload)]
        check("动作参数口径正确(tid / 吧名 / 关键词不混用)", not bad, str(bad[:3]))

        # --- 换词搜索(2026-10-18 待办⑤):search 载荷从变体池挑 ---
        # 以前 payload 恒等于画像领域原词 —— 每轮都敲同一个词,与固定
        # 间隔同等级的机器特征。三件事各配断言:①纯函数变体池形状
        # ②载荷不漂出变体池 ③轮内不重复 + 跨轮真的在换。
        from app.services.warmer import keyword_variants

        _vars = keyword_variants("考研资料")
        check("变体池:首项原词 + 限定词后缀,无重复",
              _vars[:1] == ["考研资料"] and len(_vars) == 6
              and len(set(_vars)) == 6
              and all(v.startswith("考研资料") for v in _vars),
              str(_vars))
        # ★ 场景必须**自己造**,不能靠自然排池:自然场景下每轮出不出
        #   search 取决于前面的真实采集结果(网络),断言就会时红时绿
        #   (flaky 的测试比没有更糟)。这里把 catalog 压成只剩 search,
        #   每轮必然排到 search,跨轮/轮内两条判据才都测得到真东西。
        from app.adapters.tieba import TiebaAdapter as _TB2

        _orig_cat = _TB2.warm_catalog
        _TB2.warm_catalog = lambda self: {"search": "搜索(低危)"}
        try:
            _all_payloads: set[str] = set()
            _dup_in_round = 0
            _rounds_with_two = 0
            for _s in range(50):
                random.seed(_s)      # 固定种子:断言不随跑测日期漂
                _round: set[str] = set()
                _acts = [a for a in pick_actions(db, acc, get_settings())
                         if a.kind == "search"]
                if len(_acts) >= 2:
                    _rounds_with_two += 1
                for a in _acts:
                    _all_payloads.add(a.payload)
                    if a.payload in _round:
                        _dup_in_round += 1
                    _round.add(a.payload)
        finally:
            _TB2.warm_catalog = _orig_cat
        check("search 载荷全部落在变体池内(不漂到域外词)",
              bool(_all_payloads) and _all_payloads <= set(_vars),
              f"{len(_all_payloads)} 个不同词")
        check("一轮能排到 2 个 search(否则轮内去重那段是死代码)",
              _rounds_with_two > 0, f"{_rounds_with_two}/50 轮")
        check("同一轮内 search 不重复用词(连搜同一个词太假)",
              _dup_in_round == 0, f"{_dup_in_round} 次重复")
        check("跨轮真的在换词(不是永远只搜原词)",
              len(_all_payloads) >= 3, str(sorted(_all_payloads))[:60])

        # --- 签到前浏览伪装(2026-10-18 接线,待办⑤尾巴)---
        # 以前 PROB["pre_browse"] 零读取点=假概率。现在 sign 前按 20%
        # 插一个 browse。打桩打在真实读取点:patch PROB 字典的值。
        # ⚠️ 用**新登记**的号:第 8 组的真实养号已把首个账号今天的 sign
        # 日上限(1 次)用掉,pick_actions 会把 sign 全转成 browse ——
        # 那是上限在正确工作,不是缺陷;测概率门要一张干净的 WarmLog。
        # ⚠️ 判据不能是"sign 前有没有 browse":browse 权重最高,shuffle 后
        # 自然邻接就有 ~74%(实测 14/19)—— 那测的是运气不是插入。正确判据:
        # 同一随机种子下,门=1 的 kinds 必须**恰好**比门=0 多一个 browse,
        # 且位置就在第一个 sign 前(插入不额外消耗随机数,两组可直接比)。
        import app.services.warmer as _wm_mod
        from app.services.matrix import register as _reg_pb

        pb_acc = _reg_pb(db, "tieba", f"smoke-pb-{uuid.uuid4().hex[:6]}",
                         domain="考研资料")
        _orig_pb = _wm_mod.PROB["pre_browse"]

        def _kinds_gate(seed: int, pb: float) -> list[str]:
            random.seed(seed)
            _wm_mod.PROB["pre_browse"] = pb
            try:
                return [a.kind for a in pick_actions(db, pb_acc,
                                                     get_settings())]
            finally:
                _wm_mod.PROB["pre_browse"] = _orig_pb

        bad_pos = bad_off = ""
        n_sign = 0
        for _s in range(40):
            k0 = _kinds_gate(_s, 0.0)
            k1 = _kinds_gate(_s, 1.0)
            if "sign" not in k0:
                if k1 != k0:
                    bad_off = f"seed={_s} 无 sign 却被插了:{k1} vs {k0}"
                continue
            n_sign += 1
            i = k0.index("sign")
            if k1 != k0[:i] + ["browse"] + k0[i:]:
                bad_pos = f"seed={_s} k0={k0} k1={k1}"
                break
        check("门=1:恰好在第一个 sign 前插一个 browse(同种子位置精确)",
              n_sign > 0 and not bad_pos, bad_pos or f"{n_sign} 轮有 sign")
        check("门=0 / 无 sign:一个都不插(概率门真的在读 PROB)",
              not bad_off, bad_off)

        # --- 动作池只排平台**实际支持**的(第 7 轮夜审:warm_catalog 接上读取点) ---
        #     贴吧 catalog 曾广告"回帖"、知乎广告"搜索",适配器都没实现;
        #     "翻页(page)"第 10 轮夜审接回贴吧(适配器分支 + catalog + 池 +
        #     概率门),2026-10-17 白天工单接回知乎/微博 —— 三平台都有翻页
        #     分支(下面 748 行起有断言),排出来就是 100% 失败的动作:只产失败
        #     日志、零养号效果,还把失败率搅浑(真风控被埋进噪声)。
        from app.adapters.base import get_adapter

        _supported = get_adapter(acc.platform).warm_catalog()
        _unsup = [a.kind for a in acts if a.kind not in _supported]
        check("养号动作不排平台没实现的(warm_catalog 过滤)", not _unsup,
              str(_unsup[:3]))

        # --- page 翻页全线接通(第 10 轮夜审接入贴吧;2026-10-17 白天工单接入知乎/微博)---
        # pick_actions 内部 random 不播种,单次采样可能抽不到 page —— 用
        # 多 seed 采样做**统计**断言(出现次数不写死,避免 flaky):
        # ① 贴吧能排出 page 且每个 page 都带 tid(口径);
        # ② 知乎/微博 catalog 列 page(三个平台都有翻页分支了)。
        _page_seen = 0
        _page_bad_target = 0
        for _s in range(200):
            random.seed(_s)
            for _a in pick_actions(db, acc, get_settings()):
                if _a.kind == "page":
                    _page_seen += 1
                    if not _a.target:
                        _page_bad_target += 1
        check("贴吧养号能排出 page 翻页动作(池+catalog+概率门接通)",
              _page_seen > 0, f"200 次采样出现 {_page_seen} 次")
        check("page 动作必带 tid(翻页对象是采集库里的真帖子)",
              _page_bad_target == 0, f"缺 tid 的 page {_page_bad_target} 个")
        for _plat in ("zhihu", "weibo"):
            check(f"{_plat} catalog 列 page(适配器已接翻页分支)",
                  "page" in get_adapter(_plat).warm_catalog())

        # --- comments / profile(2026-10-17 白天工单,贴吧专属)---
        # 采样统计断言同 page:出现次数不写死(200 seed 防 flaky),但
        # ① 贴吧能排出且必带 tid(comments 看楼中楼、profile 逛主页,
        #   对象都是采集库里的真帖子);② 知乎/微博 catalog **不列**这两个键
        #   ——评论区就是 page 本身、主页缺 uid,排出来只能缺参跳过。
        _cm_seen = _pf_seen = _cm_bad = _pf_bad = 0
        for _s in range(200):
            random.seed(_s)
            for _a in pick_actions(db, acc, get_settings()):
                if _a.kind == "comments":
                    _cm_seen += 1
                    if not _a.target:
                        _cm_bad += 1
                if _a.kind == "profile":
                    _pf_seen += 1
                    if not _a.target:
                        _pf_bad += 1
        check("贴吧养号能排出 comments 看评论动作(池+catalog+概率门接通)",
              _cm_seen > 0, f"200 次采样出现 {_cm_seen} 次")
        check("comments 动作必带 tid(看的是采集库真帖的评论区)",
              _cm_bad == 0, f"缺 tid 的 comments {_cm_bad} 个")
        check("贴吧养号能排出 profile 逛主页动作",
              _pf_seen > 0, f"200 次采样出现 {_pf_seen} 次")
        check("profile 动作必带 tid(从真帖子现拿楼主 uid)",
              _pf_bad == 0, f"缺 tid 的 profile {_pf_bad} 个")
        for _plat in ("zhihu", "weibo"):
            _cat = get_adapter(_plat).warm_catalog()
            check(f"{_plat} catalog 不列 comments/profile(贴吧专属,不排无效动作)",
                  "comments" not in _cat and "profile" not in _cat,
                  str(sorted(_cat)))

        # --- 日上限是真的闸:降级/兜底都不许破限(2026-10-22 夜审第 1 轮)---
        # 2026-10-18 真号实测:browse 日上限 10,当天跑了 11 次。根因是
        # `pick_actions` 里三条降级路径(撞上限的动作、四道概率门、翻页
        # 没素材)全部落到 browse,而**没有一个复查 browse 自己的上限**;
        # `warm_account` 计分又只看 SCORES 不看上限 ⇒ 第 11 次照样 +0.5
        # 分,发育度按假速度涨(风控口径被降级路径绕过)。
        # 判据:灌满 10 条今天的 browse 日志后,200 seed 采样一个 browse
        # 都不许排;没灌日志的对照组必须排得出来(否则上面是恒绿假绿)。
        from app.db.models import WarmLog
        from app.services.matrix import register as _reg_cap

        cap_acc = _reg_cap(db, "tieba", f"smoke-cap-{uuid.uuid4().hex[:6]}",
                           domain="考研资料")
        try:
            _seen_cap = 0
            for _s in range(200):
                random.seed(_s)
                _seen_cap += sum(1 for _a in pick_actions(db, cap_acc,
                                                          get_settings())
                                 if _a.kind == "browse")
            check("对照:browse 上限没满时照常排(否则下面那条是恒绿假绿)",
                  _seen_cap > 0, f"200 次采样 {_seen_cap} 个")
            # 灌满今天的 browse 日志(ok 与否都计数 —— `_under_cap` 数的就是
            # WarmLog 行数,与 warm_account 的真实记账同源)
            for _i in range(10):
                db.add(WarmLog(account_id=cap_acc.id, action="browse",
                               target=f"https://tieba.baidu.com/p/cap{_i}",
                               domain="考研资料", ok=True))
            db.commit()
            _browse_after = 0
            _kinds_after: set[str] = set()
            for _s in range(200):
                random.seed(_s)
                for _a in pick_actions(db, cap_acc, get_settings()):
                    _kinds_after.add(_a.kind)
                    if _a.kind == "browse":
                        _browse_after += 1
            check("★ browse 撞满日上限后一个都不排(降级/兜底不许破限)",
                  _browse_after == 0, f"仍排出 {_browse_after} 个")
            check("没撞限的动作照常排(闸只挡撞限的,不把养号闸死)",
                  bool(_kinds_after - {"browse"}), str(sorted(_kinds_after)))

            # --- 定向场景①:概率门全灭 + browse/sign 撞限 → 空列表 ---
            # 自然采样下"门全灭"要靠运气(85%×85%×…),用 random.random 桩
            # 钉死:choice/shuffle/randint 走 getrandbits,不受这个桩影响,
            # 只有 PROB 门全灭 ⇒ 每个动作位都降级成 browse ⇒ 被总闸滤空。
            # ★ 这正是第一版修复漏掉的路:只在循环入口查了一次上限,
            #   概率门后面又把动作改回 browse(补一处漏三处)。
            db.add(WarmLog(account_id=cap_acc.id, action="sign",
                           target="tieba-sign", domain="考研资料", ok=True))
            db.commit()
            _real_random = random.random
            random.random = lambda: 0.99        # type: ignore[assignment]
            try:
                _fb1 = [a.kind for a in pick_actions(db, cap_acc,
                                                     get_settings())]
            finally:
                random.random = _real_random     # type: ignore[assignment]
            check("★ 全撞限+概率门全灭 → 空列表(今天没什么可干),绝不破限",
                  _fb1 == [], str(_fb1))

            # --- 定向场景②:空库 + 全撞限 → 兜底池只挑没撞限的 search ---
            # 兜底池(`if not pool`)只在"每个动作位都 continue"时触发:
            # 空库时 browse 换 search 再被门打回 browse,过不了 tid 那道闸。
            # 桩 _recent_posts 造空库(用完即清),sign/browse 仍撞着限 ⇒
            # 兜底必须在 ("sign","browse","search") 里只挑没撞限的。
            _real_recent_cap = _wm38._recent_posts
            random.random = lambda: 0.99        # type: ignore[assignment]
            try:
                _wm38._recent_posts = lambda db_, plat, n=50: []   # type: ignore[assignment]
                _fb2 = [a.kind for a in pick_actions(db, cap_acc,
                                                     get_settings())]
            finally:
                random.random = _real_random     # type: ignore[assignment]
                _wm38._recent_posts = _real_recent_cap   # type: ignore[assignment]
            check("★ 空库+全撞限:兜底池挑出没撞限的 search(不排撞限的 sign/browse)",
                  _fb2 == ["search"], str(_fb2))

            # --- browse 的素材是两份:tids + urls(2026-10-22 夜审第 2 轮)---
            # 贴吧路 browse 吃 tid(`get_posts(int(target))`,还显式拒绝非数字),
            # 知乎路吃完整 URL(浏览器读页,缺 url 宁可显式失败也不猜形状),
            # 微博路干脆不吃 —— Warmer 不分平台,保守要两个池都在。
            # 以前只查 tids:知乎问题页 URL 末段是数字(有 tid)却过不了形状闸
            # (无 url),照排 browse ⇒ out-loop `random.choice(urls)`
            # IndexError(10-18 收尾闸只闸了 tids,漏了 browse 真正依赖的池)。
            _zh_acc_url = Account(platform="zhihu",
                                  label=f"smoke-zhihu-url-{uuid.uuid4().hex[:6]}",
                                  state="healthy", warm_level=30)
            db.add(_zh_acc_url)
            db.commit()
            _real_recent_url = _wm38._recent_posts
            try:
                # ① 问题页 URL:有 tid、无 url → browse 一个都不排,且不崩
                _wm38._recent_posts = lambda db_, plat, n=50: [      # type: ignore[assignment]
                    type("_R", (), {"origin_url":
                                    "https://www.zhihu.com/question/333"})()]
                _bad_url = _crash = ""
                _kinds_url: set[str] = set()
                try:
                    for _s in range(60):
                        random.seed(_s)
                        for _a in pick_actions(db, _zh_acc_url, get_settings()):
                            _kinds_url.add(_a.kind)
                            if _a.kind == "browse":
                                _bad_url = f"seed={_s} 排出了 browse"
                                break
                        if _bad_url:
                            break
                except IndexError as exc:
                    _crash = f"IndexError: {exc}"
                check("★ 有 tid 无 url 时 browse 一个都不排(且不 IndexError)",
                      not _bad_url and not _crash,
                      _bad_url or _crash or str(sorted(_kinds_url)))
                check("没 url 时有能跑的顶上(search 照常排,不是空转一轮)",
                      bool(_kinds_url), str(sorted(_kinds_url)))

                # ② 对照:正常回答 URL(tid+url 都有)→ browse 照常排,
                #    否则①是恒绿(browse 本来就排不出来)
                _wm38._recent_posts = lambda db_, plat, n=50: [      # type: ignore[assignment]
                    type("_R", (), {"origin_url":
                                    "https://www.zhihu.com/answer/7777777777777777777"})()]
                _browse_ok = 0
                for _s in range(60):
                    random.seed(_s)
                    _browse_ok += sum(1 for _a in pick_actions(
                        db, _zh_acc_url, get_settings()) if _a.kind == "browse")
                check("对照:tid+url 都有时 browse 照常排(闸不误伤)",
                      _browse_ok > 0, f"60 轮 {_browse_ok} 个")

                # ③ search 没接入的平台:兜底链换不出来就不排(第 7 轮构型)
                _orig_cat_zh = ZhihuAdapter.warm_catalog
                ZhihuAdapter.warm_catalog = lambda self: {          # type: ignore[assignment]
                    "browse": "浏览", "page": "翻页", "like": "点赞",
                    "follow": "关注"}
                try:
                    _wm38._recent_posts = lambda db_, plat, n=50: []     # type: ignore[assignment]
                    _kinds_ns: set[str] = set()
                    for _s in range(20):
                        random.seed(_s)
                        for _a in pick_actions(db, _zh_acc_url,
                                               get_settings()):
                            _kinds_ns.add(_a.kind)
                    check("★ search 不在 catalog 时一个 search 都不排"
                          "(换不成就作废,不 fall through 成 100% 失败动作)",
                          not _kinds_ns, str(sorted(_kinds_ns)))
                finally:
                    ZhihuAdapter.warm_catalog = _orig_cat_zh
            finally:
                _wm38._recent_posts = _real_recent_url       # type: ignore[assignment]
                db.delete(_zh_acc_url)
                db.commit()
        finally:
            # ★ 用完即清,按**依赖顺序**删(第 ㉛ 条 + 第 31 组 FK 教训):
            #   register() 建的号带 profile/identity,而 Account.profile
            #   关系没配 cascade —— 直接删账号会把子行 FK 置 NULL,撞
            #   account_profiles.account_id 的 NOT NULL。先删子表再删号。
            from app.db.models import (AccountProfile, Credential,
                                       Identity)

            for _mdl in (WarmLog, Credential, Identity, AccountProfile):
                db.query(_mdl).filter(
                    _mdl.account_id == cap_acc.id).delete()
            db.delete(cap_acc)
            db.commit()

        post = PublishedPost(account_id=acc.id, platform="tieba",
                             url="https://tieba.baidu.com/p/1", tid="1", alive=True,
                             published_at=datetime.now() - timedelta(hours=48))
        db.add(post)
        db.commit()
        check("活满 24h → 结果回流", maybe_feedback(db, post))
        check("同一条帖子不重复回流(巡检每 20 分钟一轮)",
              not maybe_feedback(db, post))

        # --- 回流判据就是 alive(值对不对,不是"调没调") ---
        # ★ feedback 的注释曾写着"活下来**且有互动**才算成功",但我们自己帖子
        #   的互动指标(PostMetric 表)零写入零读取 —— 判词接一个取不到的信号,
        #   每条帖子都会因"无互动数据"判失败,老虎机收不到正样本,比不接更糟。
        #   现在判据只有 alive。两条只有 alive 不同的帖子(同时段、同无目标位),
        #   把 α/β 走向锁死:哪天真接上 PostMetric 采集,先改这两条断言再改判据。
        from app.services.strategist import Bandit, arm_key

        slot_ts = (datetime.now() - timedelta(hours=48)).replace(
            minute=0, second=0, microsecond=0)
        key = arm_key("", None, slot_ts.hour)
        snap0 = {x["arm"]: (x["alpha"], x["beta"]) for x in Bandit(db).stats()}
        a0, beta0 = snap0.get(key, (1.0, 1.0))
        live2 = PublishedPost(account_id=acc.id, platform="tieba",
                              url="https://tieba.baidu.com/p/31", tid="31",
                              alive=True, published_at=slot_ts)
        dead2 = PublishedPost(account_id=acc.id, platform="tieba",
                              url="https://tieba.baidu.com/p/32", tid="32",
                              alive=False, published_at=slot_ts)
        db.add_all([live2, dead2])
        db.commit()
        check("活帖回流", maybe_feedback(db, live2))
        check("死帖回流(死满 1h 即记失败)", maybe_feedback(db, dead2))
        snap1 = {x["arm"]: (x["alpha"], x["beta"]) for x in Bandit(db).stats()}
        a1, beta1 = snap1.get(key, (1.0, 1.0))
        check("回流判据是 alive:活帖 → α+1",
              abs(a1 - a0 - 1.0) < 1e-6, f"α {a0}→{a1}")
        check("回流判据是 alive:死帖 → β+1",
              abs(beta1 - beta0 - 1.0) < 1e-6, f"β {beta0}→{beta1}")

        # --- 互动接线(M1,2026-10-17 白天工单):有快照才按 engagement 分流 ---
        # ★ live2/dead2 没有 PostMetric 快照 → 仍只按 alive 判(上面两条锁的
        #   就是这条退路:没接指标的平台/帖子不能因"无互动数据"判失败)。
        #   判据全貌:alive and (无快照 or 最新 replies+likes>0)。
        from app.db.models import PostMetric

        live3 = PublishedPost(account_id=acc.id, platform="tieba",
                              url="https://tieba.baidu.com/p/41", tid="41",
                              alive=True, published_at=slot_ts)
        live4 = PublishedPost(account_id=acc.id, platform="tieba",
                              url="https://tieba.baidu.com/p/42", tid="42",
                              alive=True, published_at=slot_ts)
        dead3 = PublishedPost(account_id=acc.id, platform="tieba",
                              url="https://tieba.baidu.com/p/43", tid="43",
                              alive=False, published_at=slot_ts)
        db.add_all([live3, live4, dead3])
        db.commit()
        db.add(PostMetric(post_id=live3.id, replies=3, likes=1, views=100))
        db.add(PostMetric(post_id=live4.id, replies=0, likes=0, views=50))
        db.add(PostMetric(post_id=dead3.id, replies=5, likes=2, views=80))
        db.commit()
        check("活帖+有互动 → 回流(α+1)", maybe_feedback(db, live3))
        check("活帖+零互动 → 回流(β+1:没人理的活帖不算好结果)",
              maybe_feedback(db, live4))
        check("死帖+有互动也回流为失败(alive 是一票否决)",
              maybe_feedback(db, dead3))
        snap2 = {x["arm"]: (x["alpha"], x["beta"]) for x in Bandit(db).stats()}
        a2, beta2 = snap2.get(key, (1.0, 1.0))
        check("回流判据:有互动 → α+1", abs(a2 - a1 - 1.0) < 1e-6,
              f"α {a1}→{a2}")
        check("回流判据:零互动 + 死帖 → β+2(两个失败各喂一次)",
              abs(beta2 - beta1 - 2.0) < 1e-6, f"β {beta1}→{beta2}")

    print("\n=== 12. 假配置清零(速率墙 / 自主度 / 签到间隔 / 错峰)===")
    with get_session_factory()() as db:
        from datetime import datetime as _dt

        from sqlalchemy import func, select

        from app.db.models import Decision, Material, PublishTask, WarmLog
        from app.services.matrix import (can_start_post, material_reuse_ok,
                                         register as _reg12,
                                         target_cooldown_ok)
        from app.infra.ratelimit import current_rpm, reset, throttle
        from app.services.strategist import AUTONOMY, Strategist, autonomy_level
        from app.services.warmer import _sign_interval_ok
        from config.settings import get_settings

        st = get_settings()
        reset()

        # --- 自主度:以前 agent_autonomy 定义了却从未被读取 ---
        check("非法自主度回落默认档", autonomy_level("L9") == "L1")
        check("空自主度回落默认档", autonomy_level("") == "L1")
        check("合法档位大小写通吃", autonomy_level("l2") == "L2")
        ag = Strategist(db)
        # ★ 自备可发帖号(2026-10-22 夜审第 4 轮):下面三档计划断言要
        #   `can_post and warm_level >= warm_post_gate` 的号 —— 以前一直
        #   隐吃第 6 组泄漏的 pro(healthy + warm_level=60),pro 用完即清
        #   后 L1/L2 两条全红。fixture a 是裸新号,过不了 can_post,
        #   所以这组自己造一个,块尾连坐清掉。
        plan_acc = _reg12(db, "tieba",
                          f"smoke-plan12-{uuid.uuid4().hex[:6]}",
                          domain="考研资料")
        plan_acc.state = "healthy"
        plan_acc.warm_level = 60
        db.add(plan_acc)
        db.commit()
        p0 = ag.plan(n=2, autonomy="L0")
        n_sug = int(db.scalar(select(func.count()).select_from(Decision).where(
            Decision.suggestion != "")) or 0)
        check("L0 只出建议、不排计划", len(p0) == 0 and n_sug > 0,
              f"入库建议 {n_sug} 条")
        p1 = ag.plan(n=2, autonomy="L1")
        check("L1 计划带 needs_confirm(账号留给人)",
              bool(p1) and all(p.needs_confirm for p in p1))
        p2 = ag.plan(n=2, autonomy="L2")
        check("L2 全自动(无需确认)",
              bool(p2) and not any(p.needs_confirm for p in p2))
        ok, why = ag.adopt_suggestion("一个从没出现过的方向", 0.99)
        check("LLM 建议未达次数门槛不采纳", not ok and "次数" in why, why)

        # --- 速率墙:rpm_limit 以前完全没实现 ---
        ok, _ = throttle("smoke-rl", 3, timeout=0.1)
        check("速率墙放行首次", ok)
        throttle("smoke-rl", 3, timeout=0.1)
        throttle("smoke-rl", 3, timeout=0.1)
        check("窗口计数准确", current_rpm("smoke-rl") == 3,
              f"rpm={current_rpm('smoke-rl')}")
        ok, why = throttle("smoke-rl", 3, timeout=0.1)
        check("满额后不硬放行", not ok and "速率墙" in why, why)
        check("rpm=0 视为不限制", throttle("smoke-rl", 0)[0])
        reset()

        # --- 签到间隔:sign_interval_min 以前零生效 ---
        acc = db.query(Account).filter(Account.state == "healthy").first()
        if acc is None:
            acc = db.query(Account).first()
        ok, why = _sign_interval_ok(db, acc, st)
        check("首次签到允许", ok, why)
        db.add(WarmLog(account_id=acc.id, action="sign", ok=True,
                       target="smoke", ts=_dt.now()))
        db.commit()
        ok, why = _sign_interval_ok(db, acc, st)
        check("签到间隔不足被拦", not ok and "间隔" in why, why)

        # --- 错峰三约束:以前一个都没接进门禁 ---
        mat = db.query(Material).first()
        ok, why = can_start_post(db, st)
        check("无运行任务时并发放行", ok, why)
        for _ in range(st.matrix_post_concurrent):
            db.add(PublishTask(material_id=mat.id, account_id=acc.id,
                               status="running"))
        db.commit()
        ok, why = can_start_post(db, st)
        check("并发达上限被拦", not ok and "上限" in why, why)
        db.query(PublishTask).filter(PublishTask.status == "running").delete()
        # ★ 2026-10-26 夜审第 3 轮:material_reuse_ok 的起算点改成"真发过"
        #   (经 PublishedPost 反查,与 target_cooldown_ok 同一把尺)。夹具
        #   随之补一条 PublishedPost —— 原来"done 任务但没有发布记录"是
        #   生产上不可达的状态(run_task 只在 publish 成功那一刻置 done),
        #   拿它当夹具测的是一个不存在的情形。
        _t12 = PublishTask(material_id=mat.id, account_id=acc.id,
                           status="done")
        db.add(_t12)
        db.commit()
        db.add(PublishedPost(task_id=_t12.id, account_id=acc.id,
                             platform=acc.platform or "tieba",
                             url="https://tieba.baidu.com/p/12001", tid="12001",
                             alive=True, published_at=datetime.now()))
        db.commit()
        ok, why = material_reuse_ok(db, mat.id, st)
        check("同素材刚投过被拦", not ok, why)
        ok, why = target_cooldown_ok(db, 999999, st)
        check("目标位无近期发帖放行", ok, why)
        # ★ 用完即清(2026-10-22 夜审第 4 轮):plan_acc 连带本组给它造的
        #   WarmLog/PublishTask 一起清 —— 清到被测查询的完整范围(第 ㉛ 条)。
        _drop_account(db, plan_acc)

    print("\n=== 13. 状态机纪律 ===")
    with get_session_factory()() as db:
        from app.db.models import Account
        from app.services.account_hub import HARMFUL_STATES, AccountHub

        hub = AccountHub(db)
        acc = db.query(Account).first()
        # ★ restricted 只能等或等人重新登录,一次成功绝不能洗白 ——
        #   否则"HARMFUL_STATES 禁止重试"就是个后门
        acc.state = "restricted"
        acc.cooldown_until = datetime.now() + timedelta(hours=6)
        db.add(acc)
        db.commit()
        after = hub.report(acc, True, "")
        check("restricted 不被一次成功洗白", after == "restricted", after)
        check("风控态仍在禁止集合", acc.state in HARMFUL_STATES)

        acc.state = "rate_limited"
        db.add(acc)
        db.commit()
        after = hub.report(acc, False, "操作过于频繁,请稍后再试")
        check("错误串映射到 rate_limited", after == "rate_limited", after)
        check("风控重罚 warm_level", acc.warm_level == 0, str(acc.warm_level))

        # ★ 验证码的唯一处置路径 = 状态机 need_verify(第 7 轮夜审:
        #   `Circuit.record_captcha` + `captcha_cooldown_min` 是零调用死代码,
        #   "验证码熔断 30 分钟"这条规则从未生效,已连配置一起删)。
        #   真实机制在这里 —— 锁死三平台映射,防止以后的"清理"把
        #   唯一的 captcha 路径也删掉,更防止有人把它接回来当轻档。
        for plat, err in (("tieba", "需要验证码"), ("zhihu", "captcha"),
                          ("weibo", "安全验证")):
            mapped = AccountHub.from_error(plat, err)
            check(f"{plat} 验证码错误 → need_verify(唯一 captcha 路径)",
                  mapped == "need_verify", mapped)
        acc.state = "need_verify"
        acc.cooldown_until = datetime.now() + timedelta(hours=12)
        db.add(acc)
        db.commit()
        after = hub.report(acc, True, "")
        check("need_verify 不被一次成功洗白", after == "need_verify", after)
        check("need_verify 冷却不清(等 12h 或人重新登录)", acc.in_cooldown)

        # 人重新登录 → 清记号(上游教训:只写得进摘不掉 = 账号永久停用)
        hub.note_relogin(acc)
        check("重新登录后恢复 healthy", acc.state == "healthy", acc.state)
        check("重新登录后冷却清空", acc.cooldown_until is None)

        acc.state = "unknown"
        db.add(acc)
        db.commit()
        after = hub.report(acc, True, "")
        check("unknown 养号成功 → healthy", after == "healthy", after)

        worst = hub.account_state_map()
        check("账号级状态聚合可用", isinstance(worst, dict), str(worst)[:60])

    print("\n=== 14. 第三轮修复(并发闭环 / 退避 / WAL / 权重恢复 / 聚合)===")
    with get_session_factory()() as db:
        import app.services.publisher as _pub_mod
        from app.adapters.base import PublishResult
        from app.db.models import Material, PublishTask, PublishedPost, Target
        from app.services import scheduler as _sch
        from app.services.matrix import can_start_post
        from app.services.publisher import _hit_sensitive
        from app.services.strategist import (_domain_survival, _recent_survival,
                                             score_slot, score_target)

        # --- WAL:--all 模式调度线程池 + Web 并发写,不开 WAL 随机
        #     database is locked,且只在并发瞬间偶发(单线程测试永远测不到)---
        from app.db.database import get_engine

        with get_engine().connect() as conn:
            mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
        check("SQLite WAL 已开", str(mode).lower() == "wal", str(mode))

        acc = db.query(Account).first()
        mat = db.query(Material).first()
        now = datetime.now()

        # --- can_start_post 排除当前任务:不排除的话,并发上限 1 时
        #     每条任务过门禁看到的都是"1 个 running(就是我自己)",全把自己拦死---
        db.query(PublishTask).filter(PublishTask.status == "running").delete()
        t_a = PublishTask(material_id=mat.id, account_id=acc.id,
                          status="running")
        t_b = PublishTask(material_id=mat.id, account_id=acc.id,
                          status="running")
        db.add_all([t_a, t_b])
        db.commit()
        ok, why = can_start_post(db, st)
        check("并发达上限被拦(含自身)", not ok, why)
        ok, why = can_start_post(db, st, exclude_id=t_a.id)
        check("排除当前任务后放行(不会自己拦自己)", ok, why)
        db.delete(t_a)
        db.delete(t_b)
        db.commit()

        # --- _run_publish 闭环一:瞬时失败(gate:)不判死,退避重排 ---
        acc.state = "healthy"
        acc.warm_level = 60
        acc.last_post_at = now            # 距上次发帖 0s → 门禁第 7 条拦
        db.add(acc)
        db.commit()
        task = PublishTask(material_id=mat.id, account_id=acc.id,
                           status="pending",
                           scheduled_at=now - timedelta(minutes=5))
        db.add(task)
        db.commit()
        _sch._run_publish()
        db.expire_all()
        t = db.get(PublishTask, task.id)
        check("瞬时失败(gate:)不判死、退避重排",
              t.status == "pending" and t.retry_count == 1
              and t.scheduled_at > now,
              f"status={t.status} retry={t.retry_count}")

        # 反复重排超过 publish_max_retries → cancelled(不许无限重排)
        for _ in range(st.publish_max_retries):
            t.scheduled_at = datetime.now() - timedelta(minutes=5)
            db.commit()
            _sch._run_publish()
        db.expire_all()
        t = db.get(PublishTask, task.id)
        check("超过 max_retries 转 cancelled", t.status == "cancelled",
              f"status={t.status} retry={t.retry_count}")

        # --- 闭环二:孤儿任务(账号/物料缺失)不再永久卡 pending ---
        # ★ 造法说明:FK 约束开着插不进去,用独立连接关掉 FK 硬插 ——
        #   这不是测试技巧,是**真实场景**:库被外部工具改过、账号被人删了,
        #   脏数据就会以这种形态存在。调度器见到它不许装死。
        import sqlite3

        raw = sqlite3.connect(str(_SMOKE_DB))
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute(
            "INSERT INTO publish_tasks (material_id, account_id, target_id,"
            " scheduled_at, status, fail_reason, retry_count, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (mat.id, 999999, None,
             (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S.%f"),
             "pending", "", 0, now.strftime("%Y-%m-%d %H:%M:%S.%f")))
        raw.commit()
        orphan_id = raw.execute("SELECT last_insert_rowid()").fetchone()[0]
        raw.close()
        _sch._run_publish()
        db.expire_all()
        o = db.get(PublishTask, orphan_id)
        check("孤儿任务标记 failed 不再卡 pending",
              o.status == "failed" and "关联缺失" in o.fail_reason,
              o.fail_reason)

        # --- 闭环三:崩溃残留 running 自动恢复 ---
        stale = PublishTask(material_id=mat.id, account_id=acc.id,
                            status="running")
        db.add(stale)
        db.commit()
        n = _sch._recover_stale_running()
        db.expire_all()
        s = db.get(PublishTask, stale.id)
        check("崩溃残留 running 恢复为 pending",
              n >= 1 and s.status == "pending", f"恢复 {n} 条")

        # --- 闭环四:硬失败(非 gate/rate)直接 failed,不退避 ---
        _orig_pub = _pub_mod.publish
        hard = PublishTask(material_id=mat.id, account_id=acc.id,
                           status="pending",
                           scheduled_at=now - timedelta(minutes=5))
        db.add(hard)
        db.commit()
        _pub_mod.publish = lambda *a, **k: PublishResult(
            False, error="adapter:未实现")
        try:
            _sch._run_publish()
        finally:
            _pub_mod.publish = _orig_pub
        db.expire_all()
        h = db.get(PublishTask, hard.id)
        check("硬失败直接 failed 不退避",
              h.status == "failed" and h.retry_count == 1,
              f"status={h.status} reason={h.fail_reason[:40]}")

        # --- 闭环五:成功路径置 running 后正确落 done ---
        good = PublishTask(material_id=mat.id, account_id=acc.id,
                           status="pending",
                           scheduled_at=now - timedelta(minutes=5))
        db.add(good)
        db.commit()
        _pub_mod.publish = lambda *a, **k: PublishResult(
            True, url="https://tieba.baidu.com/p/1", tid="1")
        try:
            _sch._run_publish()
        finally:
            _pub_mod.publish = _orig_pub
        db.expire_all()
        g = db.get(PublishTask, good.id)
        check("成功路径落 done", g.status == "done", g.status)

        # --- used_count 不双计数:publish 加一次,feedback 不再加 ---
        before = int(mat.used_count or 0)
        fb_post = PublishedPost(account_id=acc.id, platform="tieba",
                                url="https://tieba.baidu.com/p/2", tid="2",
                                alive=True, task_id=good.id,
                                published_at=now - timedelta(hours=48))
        db.add(fb_post)
        db.commit()
        from app.services.survival import maybe_feedback

        check("回流执行", maybe_feedback(db, fb_post))
        db.expire_all()
        check("feedback 不给 used_count 二次加分",
              int(db.get(Material, mat.id).used_count or 0) == before,
              f"{before} → {db.get(Material, mat.id).used_count}")

        # --- 权重:风控号减半,恢复 healthy 后逐步回血(只减不增 = 无期徒刑)---
        acc.post_weight = 1.0
        acc.state = "rate_limited"
        db.add(acc)
        db.commit()
        _sch._run_audit()
        db.expire_all()
        w1 = float(db.get(Account, acc.id).post_weight)
        check("风控号权重减半", abs(w1 - 0.5) < 0.01, str(w1))
        acc.state = "healthy"
        db.add(acc)
        db.commit()
        _sch._run_audit()
        db.expire_all()
        w2 = float(db.get(Account, acc.id).post_weight)
        check("恢复 healthy 后权重回血", w2 > w1 and w2 <= 1.0, str(w2))

        # --- strategist 改 SQL 聚合后计分仍正确 ---
        # ★ 时段桶按"一天中的小时"聚合(strftime %H,**不带日期**),而第 11 组
        #   的夹具帖 published_at=now-48h —— 小时数正好是 now.hour。
        #   这里以前写死 hour=3:冒烟在 **03:xx** 跑时,两组夹具落进同一个
        #   桶,66.67 被稀释成 71.43(第 8 轮夜审 03:44 实跑复现)—— 一种
        #   比 flaky 更隐蔽的缺陷:只在一天中的某一个小时红,换时间跑就复现不了。
        #   改法:取一个当前没有夹具的小时(now.hour+1),期望值按桶内实际存量算,
        #   断言严格度不变(查的是值,不是"调没调")。
        from sqlalchemy import case as _case, func as _func
        from sqlalchemy import select as _select

        slot_h = (now.hour + 1) % 24
        _b_total, _b_alive = db.execute(
            _select(_func.count(),
                    _func.sum(_case((PublishedPost.alive.is_(True), 1),
                                    else_=0)))
            .where(_func.strftime("%H", PublishedPost.published_at)
                   == f"{slot_h:02d}")).one()
        _b_total, _b_alive = int(_b_total or 0), int(_b_alive or 0)
        tgt = Target(platform="tieba", kind="forum",
                     key=f"smoke-forum-{uuid.uuid4().hex[:6]}",
                     domain="考研资料")
        db.add(tgt)
        db.flush()
        slot_ts = now.replace(hour=slot_h, minute=0, second=0, microsecond=0)
        for i, alive in enumerate((True, True, False)):
            db.add(PublishedPost(account_id=acc.id, platform="tieba",
                                 target_id=tgt.id, url=f"https://x/{i}",
                                 tid=f"9{i}", alive=alive,
                                 published_at=slot_ts - timedelta(days=i)))
        db.commit()
        # --- engagement/competition 无数据落中性 50(以前 0.0 被读成两个相反极端)---
        # ★ 默认 -1 = 从未采集 → 两项都按 50 算:50×0.4 + 50×0.25 + 50×0.2 = 42.5
        #   (此刻该目标位 1 死 < 2,cluster 未触发,因子 1.0)。
        check("目标位分:互动/竞争无数据落中性 50(不是 0/100 两极)",
              tgt.engagement == -1.0 and tgt.competition == -1.0
              and abs(score_target(db, tgt) - 42.5) < 0.01,
              f"score={score_target(db, tgt)}")
        # ★ 真值 0 是"测出来的最差",必须仍按 0 算 —— 修复不能把 0 和
        #   "没采集"混成一类:engage=0 记 0 分,comp=0(竞争最低)记 100 分。
        tgt.engagement, tgt.competition = 0.0, 0.0
        check("目标位分:真值 0 仍按极端算(0 与'没采集'是两回事)",
              abs(score_target(db, tgt) - 40.0) < 0.01,
              f"score={score_target(db, tgt)}")
        tgt.engagement, tgt.competition = 6.0, 4.0
        check("目标位分:有值按 10 倍量纲换算(60 / 60)",
              abs(score_target(db, tgt) - 47.0) < 0.01,
              f"score={score_target(db, tgt)}")
        tgt.engagement, tgt.competition = -1.0, -1.0   # 还原,后续 plan() 用默认值
        _expect_slot = round((_b_alive + 2) / (_b_total + 3) * 100, 2)
        check("时段分按小时聚合(2活1死)",
              abs(score_slot(db, slot_h) - _expect_slot) < 0.01,
              f"hour={slot_h:02d} 期望={_expect_slot} 实际={score_slot(db, slot_h)}")
        check("领域存活率聚合(2活1死)",
              abs(_domain_survival(db, "考研资料") - 66.67) < 0.01,
              str(_domain_survival(db, "考研资料")))
        rs = _recent_survival(db, acc)
        check("近 7 天存活率聚合可用", 0.0 <= rs <= 1.0, f"{rs:.2f}")

        # --- Target.survival_rate 以前有读无写,现在巡检后重算 ---
        from app.services.survival import _refresh_target_stats

        n_ref = _refresh_target_stats(db, {tgt.id})
        db.expire_all()
        check("巡检后重算目标位存活率",
              n_ref == 1
              and abs(db.get(Target, tgt.id).survival_rate - 0.667) < 0.01,
              str(db.get(Target, tgt.id).survival_rate))

        # --- 敏感词库:以前恒 False,开关打开了也不拦任何东西(假功能)---
        check("命中典型高危词", _hit_sensitive("澳门赌场上新了"))
        check("正常内容不误伤", not _hit_sensitive("考研资料网盘自取"))
        # ★ 用完即清(2026-10-22 夜审第 4 轮):pb_acc 只服务本组的概率门
        #   断言(要一张没被第 8 组真实养号用掉 sign 日上限的干净 WarmLog)。
        _drop_account(db, pb_acc)

    print("\n=== 15. 第四轮修复(API 共用闭环 / 养号轮转 / 频率读配置)===")
    with get_session_factory()() as db:
        import app.services.warmer as _wm2
        from app.db.models import Account, PublishTask
        from app.services import scheduler as _sch
        from app.services.matrix import register as _reg
        from app.services.scheduler import run_task

        # --- API 手动执行与调度器共用 run_task(以前 API 自己一份旧逻辑:
        #     不置 running、瞬时失败直接 failed、账号缺失直接 500)---
        acc = db.query(Account).first()
        mat = db.query(Material).first()
        acc.state = "healthy"
        acc.warm_level = 60
        acc.last_post_at = datetime.now()        # → 门禁拦截(gate: 瞬时)
        db.add(acc)
        db.commit()
        api_task = PublishTask(material_id=mat.id, account_id=acc.id,
                               status="pending",
                               scheduled_at=datetime.now() - timedelta(minutes=5))
        db.add(api_task)
        db.commit()
        status, res = run_task(db, api_task, st)
        check("run_task 瞬时失败退避(API 与调度器同一份逻辑)",
              status == "pending" and api_task.retry_count == 1,
              f"status={status} retry={api_task.retry_count}")

        import sqlite3

        raw = sqlite3.connect(str(_SMOKE_DB))
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute(
            "INSERT INTO publish_tasks (material_id, account_id, target_id,"
            " scheduled_at, status, fail_reason, retry_count, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (mat.id, 999999, None,
             (datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S.%f"),
             "pending", "", 0, datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")))
        raw.commit()
        orphan2_id = raw.execute("SELECT last_insert_rowid()").fetchone()[0]
        raw.close()
        status, res = run_task(db, db.get(PublishTask, orphan2_id), st)
        check("run_task 孤儿任务不炸、记 failed(以前 API 会 500)",
              status == "failed", f"status={status}")

        # --- 养号轮转:以前 pick() 按状态排序,排后面的号永远养不到 ---
        picked: list[int] = []
        _orig_wa = _wm2.warm_account
        _wm2.warm_account = (lambda d, a, s=None:
                             (picked.append(a.id),
                              {"account": a.id})[1])
        # ★ 账号切换间隔(2026-10-18 接线):gap 走 _nap 真睡,测试里两个都
        #   打桩(否则白等 30-120s);断言"号间真的消耗了间隔"——
        #   account_switch_min/max 曾是只有死函数在读的假配置。
        _orig_nap = _wm2._nap
        _orig_gap = _wm2.account_switch_gap
        _gaps: list[float] = []
        _wm2._nap = lambda sec: None

        def _fake_gap(st=None):
            _gaps.append(30.0)
            return 30.0

        _wm2.account_switch_gap = _fake_gap
        # ★ 先置 None:try 里在创建这三个号之前就可能抛(比如上面标记存量号
        #   那步),finally 里直接删会 NameError,把原始异常掩蔽掉(第 ② 条:
        #   except/finally 是 bookkeeping 法外之地)。
        a_never = a_old = a_new = None
        try:
            # 把所有存量号标记为"刚刚养过",只剩我造的三个候选有区分度
            for a in db.query(Account).all():
                a.last_warm_at = datetime.now()
                db.add(a)
            db.commit()
            a_never = _reg(db, "tieba", f"smoke-wr-{uuid.uuid4().hex[:6]}")
            a_old = _reg(db, "tieba", f"smoke-wr-{uuid.uuid4().hex[:6]}")
            a_new = _reg(db, "tieba", f"smoke-wr-{uuid.uuid4().hex[:6]}")
            a_never.last_warm_at = None
            a_old.last_warm_at = datetime.now() - timedelta(hours=10)
            a_new.last_warm_at = datetime.now() - timedelta(hours=1)
            for a in (a_never, a_old, a_new):
                db.add(a)
            db.commit()
            st.warm_global_concurrent = 2
            r = _wm2.warm_round(db, st)
        finally:
            _wm2.warm_account = _orig_wa
            _wm2._nap = _orig_nap
            _wm2.account_switch_gap = _orig_gap
            # ★ 用完即清(2026-10-22 夜审第 4 轮):这三个号只服务本组的
            #   轮转断言;marking 循环能把存量号刷成"刚养过",但新组再
            #   register 时池子已经被它们占着几位。
            _drop_account(db, a_never, a_old, a_new)
        check("养号按最久没养轮转(没养过的优先,再按老到新)",
              picked == [a_never.id, a_old.id],
              f"picked={picked} 期望=[{a_never.id}, {a_old.id}]")
        check("账号切换间隔真的消耗(2 个号 → 号间 1 次,不背靠背)",
              _gaps == [30.0], str(_gaps))

        # --- 养号频率读配置:以前 JOBS 里写死 "*/4",改配置无反应 ---
        class _StubSched:
            def __init__(self):
                self.jobs: list[tuple[str, dict]] = []

            def add_job(self, fn, id, name, max_instances, coalesce,
                        misfire_grace_time, **trigger):
                self.jobs.append((id, trigger))

        stub = _StubSched()
        st.warm_interval_hours = 6
        _sch.register(stub)
        warm_trig = [t for i, t in stub.jobs if i == "warm"]
        check("养号频率读 warm_interval_hours 不写死",
              bool(warm_trig) and warm_trig[0].get("hour") == "*/6",
              str(warm_trig))

    print("\n=== 16. 微博纯协议发布(第五轮:协议替换 Playwright)===")
    with get_session_factory()() as db:
        import app.infra.http as _http
        from app.adapters.base import get_adapter
        from app.services.account_hub import AccountHub
        from app.infra.credentials import set_credential
        from app.services.matrix import register as _reg

        wb = _reg(db, "weibo", f"smoke-wb-{uuid.uuid4().hex[:6]}",
                  domain="影视资源")
        # 一枚带 XSRF-TOKEN 的假 SUB cookie —— 只验请求构造,不发真请求
        set_credential(db, wb.id, "sub",
                       "SUB=_2A_fake; XSRF-TOKEN=abc123; _T_WM=x")
        adapter = get_adapter("weibo")
        captured: dict = {}

        class _FakeResp:
            def __init__(self, payload):
                self._p = payload
                self.status_code = 200

            def json(self):
                return self._p

        def _fake_post_ok(url, data=None, **kw):
            captured["url"] = url
            captured["data"] = data
            captured["headers"] = kw.get("headers") or {}
            captured["impersonate"] = kw.get("impersonate")
            return _FakeResp({"ok": 1, "data": {"id": "4900000000000001"}})

        # ★ 打在 `app.infra.http.CFFI` 上而不是 `requests.post`:协议路现在
        #   统一走 curl_cffi(带 TLS 指纹),monkeypatch 错地方就变成"没拦住 → 真发请求"
        class _FakeJar(dict):
            def set(self, k, v, **kw):
                self[k] = v

        class _FakeSession:
            """假会话:记录 impersonate / 头 / cookie jar / 请求。"""

            def __init__(self, impersonate=None, **kw):
                self.impersonate = impersonate
                self.headers: dict = {}
                self.proxies: dict = {}
                self.cookies = _FakeJar()
                self.last: dict = {}
                _sessions.append(self)

            def post(self, url, **kw):
                self.last = {"url": url, **kw}
                return _FakeResp({"ok": 1, "data": {"id": "4900000000000001"}})

            def get(self, url, **kw):
                self.last = {"url": url, **kw}
                return _FakeResp({"ok": 1})

        _sessions: list = []

        class _FakeCffi:
            Session = _FakeSession

            @staticmethod
            def post(url, **kw):
                return _fake_post_ok(url, **kw)

            @staticmethod
            def get(url, **kw):
                return _FakeResp({"ok": 1})

        _orig_cffi = _http.CFFI
        _http.CFFI = _FakeCffi
        _http.reset_sessions()
        try:
            res = adapter.publish(wb, "测试标题", "测试正文")
        finally:
            _http.CFFI = _orig_cffi
        ses = _sessions[-1] if _sessions else None
        sent = (ses.last if ses else {}) or captured
        check("★ 会话带 TLS 指纹 impersonate(不匹配 UA 就是自曝)",
              (ses.impersonate if ses else None) in
              ("chrome", "edge", "firefox", "safari"),
              str(ses.impersonate if ses else None))
        check("★ cookie 走会话 CookieJar(会响应 Set-Cookie,不会拿着旧串跑)",
              bool(ses and ses.cookies.get("SUB")),
              str(dict(ses.cookies) if ses else ""))
        check("★ 头里不再手工拼 Cookie(浏览器也不这么发)",
              "Cookie" not in (sent.get("headers") or {}),
              str(list((sent.get("headers") or {}).keys())[:6]))
        check("微博发布走 m.weibo.cn 协议(不开浏览器)",
              res.ok and "m.weibo.cn/api/statuses/update" in sent.get("url", ""),
              sent.get("url", ""))
        check("XSRF 同时进请求头和 st 表单",
              sent.get("headers", {}).get("X-XSRF-TOKEN") == "abc123"
              and sent.get("data", {}).get("st") == "abc123")
        check("标题并入正文第一行",
              "测试标题" in (sent.get("data", {}).get("content") or ""))
        check("移动端 Referer 进请求头",
              sent.get("headers", {}).get("Referer") == "https://m.weibo.cn/",
              str(sent.get("headers", {}).get("Referer")))
        check("发帖结果带 tid 与链接",
              res.tid == "4900000000000001" and res.tid in res.url, res.url)

        # 缺 XSRF → 诚实失败,不硬发(以前 NotImplementedError,现在明说缺什么)
        set_credential(db, wb.id, "sub", "SUB=_2A_fake_only")
        res2 = adapter.publish(wb, "t", "b")
        check("cookie 缺 XSRF 时明说不硬发",
              not res2.ok and "XSRF" in res2.error and res2.needs_human,
              res2.error[:50])

        # 限流响应 → 错误串必须原样带出,状态机才映射得到 rate_limited
        set_credential(db, wb.id, "sub",
                       "SUB=_2A_fake; XSRF-TOKEN=abc123")

        def _fake_post_rl(url, data=None, **kw):
            return _FakeResp({"ok": 0, "errno": 10022,
                              "msg": "操作太频繁,请稍后再试"})

        class _FakeCffiRL:
            """★ 也要有 Session:协议路走会话,没有 Session 属性会降级到
            requests.Session → 那就真发请求了(冒烟绝不能联网)"""

            class Session:
                def __init__(self, impersonate=None, **kw):
                    self.impersonate = impersonate
                    self.headers: dict = {}
                    self.proxies: dict = {}
                    self.cookies = _FakeJar()

                def post(self, url, **kw):
                    return _FakeResp({"ok": 0, "errno": 10022,
                                      "msg": "操作太频繁,请稍后再试"})

                def get(self, url, **kw):
                    return _FakeResp({"ok": 1})

            @staticmethod
            def post(url, **kw):
                return _fake_post_rl(url, **kw)

            @staticmethod
            def get(url, **kw):
                return _FakeResp({"ok": 1})

        _http.CFFI = _FakeCffiRL
        _http.reset_sessions()
        try:
            res3 = adapter.publish(wb, "t", "b")
        finally:
            _http.CFFI = _orig_cffi
        check("限流错误串原样带出(不被吞)",
              not res3.ok and "频繁" in res3.error, res3.error)
        check("限流经错误映射到 rate_limited",
              AccountHub.from_error("weibo", res3.error) == "rate_limited")
        check("未登录经错误映射到 expired",
              AccountHub.from_error("weibo", "请先登录(errno=6102)") == "expired")

        # 评论(Auto-Bump 走这条)
        # ★ 必须 reset:上面限流用的假 Session 按 (UA,代理,移动端) 缓存着,
        #   不 reset 的话评论会复用它,拿到的是限流响应 —— 断言会指向错误的方向
        captured.clear()
        _http.CFFI = _FakeCffi
        _http.reset_sessions()
        n_before = len(_sessions)
        try:
            res4 = adapter.comment(wb, "4900000000000002", "顶一下")
            res4b = adapter.comment(wb, "4900000000000002", "再顶一下")
        finally:
            _http.CFFI = _orig_cffi
        ses4 = _sessions[-1] if _sessions else None
        sent4 = (ses4.last if ses4 else {}) or captured
        check("微博评论走协议",
              res4.ok and "comments/create" in sent4.get("url", ""),
              sent4.get("url", ""))
        check("评论带上 mid 与内容",
              sent4.get("data", {}).get("id") == "4900000000000002"
              and sent4.get("data", {}).get("content") == "再顶一下")
        # ★ 会话复用:同一身份(UA+代理+移动端)两条请求只建一个会话 ——
        #   浏览器就是这么干的,一次一握手是显眼的机器特征
        check("★ 同一身份复用同一会话(keep-alive,不一次一握手)",
              len(_sessions) - n_before == 1 and res4b.ok,
              f"新增 {len(_sessions) - n_before} 个会话")
        # ★ 用完即清(2026-10-22 夜审第 4 轮):wb 带着两轮 set_credential
        #   存的假 SUB,留着既是账号池污染也是凭据池污染。
        _drop_account(db, wb)

    print("\n=== 17. 第六轮修复(告警闭环 / 心跳 / 归因 / 读接口 / 日志)===")
    with get_session_factory()() as db:
        import logging as _logging

        from sqlalchemy import func as _func
        from sqlalchemy import select as _select

        from app.db.models import Account, Alert, Decision, JobHeartbeat, Material
        from app.services import scheduler as _sch
        from app.services import publisher as _pub_mod
        from app.services.alerting import (active_alerts, raise_alert,
                                           resolve_alert)
        from app.services.strategist import Strategist

        # ★ register() 必须落冷启动标记(2026-10-24 夜审第 4 轮):没落 =
        #   停滞宽限静默失效,每次都回到"开会话就全作业报 critical"的假红。
        #   按 job_id 查(不能 db.get —— 主键是 int id,传字符串永远 None,
        #   2026-10-20 心跳冻结就是这个笔误)。
        _boot_row = db.query(JobHeartbeat).filter_by(job_id="_boot").first()
        check("register() 落 _boot 冷启动标记(没落 = 宽限静默失效)",
              _boot_row is not None, str(_boot_row))

        acc = db.query(Account).first()
        mat = db.query(Material).first()

        # --- 告警去重:同一 (kind, key) 反复出现只累加 count,不新开一条 ---
        #     (否则同一问题每 2 小时刷一条,真正的第一条被埋掉)
        db.query(Alert).delete()
        db.commit()
        raise_alert(db, "publish_fail", str(acc.id), "第一次失败")
        raise_alert(db, "publish_fail", str(acc.id), "第二次失败")
        raise_alert(db, "publish_fail", "999999", "另一个号")
        db.expire_all()
        pf = db.scalars(_select(Alert).where(Alert.kind == "publish_fail")).all()
        mine = [a for a in pf if a.key == str(acc.id)]
        check("同一 (kind,key) 告警去重不刷屏",
              len(mine) == 1 and mine[0].count == 2,
              f"条数={len(mine)} count={mine[0].count if mine else '-'}")
        check("告警消息更新为最新一次", "第二次" in (mine[0].message if mine else ""))
        check("不同 key 是各自独立的命", len(pf) == 2)

        # --- 恢复确认:不能只报坏不报好 ---
        check("resolve 对活跃告警返回 True",
              resolve_alert(db, "publish_fail", str(acc.id)))
        check("重复 resolve 返回 False(本来就没报)",
              not resolve_alert(db, "publish_fail", str(acc.id)))
        db.expire_all()
        check("恢复后 active=False 且记了 resolved_at",
              mine[0].resolved_at is not None and not mine[0].active)

        # --- 心跳停滞判据(巡检与 API 共用 stalled_jobs)---
        # ★ 2026-10-24 夜审第 4 轮:判据加了**冷启动宽限** —— register()
        #   落的 `_boot` 心跳启动后,作业还没过一个自己的判据周期
        #   (间隔×2.5+5)就不算停滞(桌面端每次开会话都隔几小时,没这段
        #   就是每次开会话的前 30~80 分钟全作业报 critical 的假红)。
        #   测"停滞"必须先把启动时间推到过去,否则测到的是宽限而不是
        #   判据本身(第 ⑯ 条:判据要锚被测代码变换后的形态)。
        def _set_boot(db, minutes):
            row = db.query(JobHeartbeat).filter_by(job_id="_boot").first()
            if row is None:
                row = JobHeartbeat(job_id="_boot")
                db.add(row)
            row.last_run_at = datetime.now() - timedelta(minutes=minutes)
            db.commit()

        _set_boot(db, 6 * 60)      # 当成"好久以前起的",宽限早过期
        hb = db.get(JobHeartbeat, "collect") or JobHeartbeat(job_id="collect")
        hb.last_run_at = datetime.now() - timedelta(minutes=120 * 2.5 + 10)
        db.add(hb)
        db.commit()
        stalled = {j for j, _, _ in _sch.stalled_jobs(db)}
        check("超过判据(间隔×2.5+5)的作业被判停滞", "collect" in stalled, str(stalled))
        # 容错:只晚一点点不许报警报成 critical,否则运营学会忽略告警
        hb.last_run_at = datetime.now() - timedelta(minutes=125)
        db.add(hb)
        db.commit()
        stalled = {j for j, _, _ in _sch.stalled_jobs(db)}
        check("未到判据不误报(容差存在)", "collect" not in stalled, str(stalled))
        # 从未跑过(刚装/刚清库)不误报
        db.query(JobHeartbeat).filter(JobHeartbeat.job_id == "survival").delete()
        db.commit()
        stalled = {j for j, _, _ in _sch.stalled_jobs(db)}
        check("从未跑过的作业不误报", "survival" not in stalled, str(stalled))

        # --- ★ 冷启动宽限(2026-10-24 夜审第 4 轮)---
        # 刚起 1 分钟:collect 判据 305 分钟,远没轮到第一班 ⇒ 不判停滞
        _set_boot(db, 1)
        hb.last_run_at = datetime.now() - timedelta(minutes=120 * 2.5 + 10)
        db.add(hb)
        db.commit()
        stalled = {j for j, _, _ in _sch.stalled_jobs(db)}
        check("★ 冷启动宽限:调度器刚起、collect 没轮到第一班,不算停滞"
              "(没这段 = 每次开会话前两小时全作业报 critical,"
              "假红比没有红更糟)",
              "collect" not in stalled, str(stalled))
        # 宽限按**每个作业自己的判据**算,不是一刀切:启动 40 分钟时,
        # monitor(判据 30')已出宽限该判判,collect(判据 305')还在宽限
        # 里,不许被 monitor 的宽限带过(反之亦然)
        _set_boot(db, 40)
        _mb = db.query(JobHeartbeat).filter_by(job_id="monitor").first()
        if _mb is None:
            _mb = JobHeartbeat(job_id="monitor")
            db.add(_mb)
        _mb.last_run_at = datetime.now() - timedelta(minutes=100)
        db.commit()
        stalled = {j for j, _, _ in _sch.stalled_jobs(db)}
        check("★ 宽限按作业自己的判据算:启动 40 分钟时 monitor(30')该判、"
              "collect(305')不连坐",
              "monitor" in stalled and "collect" not in stalled, str(stalled))
        # 宽限过期后照常判(宽限不是免死金牌)
        _set_boot(db, 6 * 60)
        stalled = {j for j, _, _ in _sch.stalled_jobs(db)}
        check("宽限过期后照常判停滞(不是永远放行)",
              "collect" in stalled and "monitor" in stalled, str(stalled))

        # --- 巡检接线:停滞 → critical 告警;心跳回来 → 消警 ---
        hb.last_run_at = datetime.now() - timedelta(minutes=120 * 2.5 + 10)
        db.add(hb)
        db.commit()
        _sch._run_monitor()
        db.expire_all()
        ja = [a for a in active_alerts(db)
              if a.kind == "job_stalled" and a.key == "collect"]
        check("巡检把停滞作业报成 critical 告警",
              bool(ja) and ja[0].level == "critical"
              and "没心跳" in ja[0].message,
              ja[0].message[:50] if ja else "无告警")
        hb.last_run_at = datetime.now()
        db.add(hb)
        db.commit()
        _sch._run_monitor()
        db.expire_all()
        ja = [a for a in active_alerts(db)
              if a.kind == "job_stalled" and a.key == "collect"]
        check("心跳恢复后巡检消警(恢复确认)", not ja)

        # --- job_fail:作业崩溃要报警,跑成要消警 ---
        _sch._job_fail("collect:tieba", "模拟贴吧采集炸了")
        db.expire_all()
        jf = [a for a in active_alerts(db)
              if a.kind == "job_fail" and a.key == "collect:tieba"]
        check("作业失败告警落库(critical)", bool(jf) and jf[0].level == "critical")
        _sch._job_ok("collect:tieba")
        db.expire_all()
        jf = [a for a in active_alerts(db)
              if a.kind == "job_fail" and a.key == "collect:tieba"]
        check("作业跑成后消警", not jf)

        # --- publisher 告警接线:硬失败 → 告警;熔断跳闸 → critical;成功 → 消警 ---
        #     (gate:/rate: 让位不报警 —— 那是设计内的"过会儿再试",报警就是狼来了)
        from app.adapters.base import PublishResult

        class _BoomAdapter:
            def publish(self, *a, **k):
                raise RuntimeError("模拟适配器炸了")

        class _OkAdapter:
            def publish(self, *a, **k):
                return PublishResult(True, url="https://tieba.baidu.com/p/999",
                                     tid="999")

        gate = _pub_mod.Gate(db, st)
        # 先记 4 次失败(未到阈值不熔断),第 5 次由 publish 触发 → 跳闸
        for _ in range(4):
            gate.circuit.record_fail("account", str(acc.id))
        _orig_check = _pub_mod.Gate.check
        _orig_getad = _pub_mod.get_adapter
        _pub_mod.Gate.check = lambda self, *a, **k: (True, "")
        _pub_mod.get_adapter = lambda plat: _BoomAdapter()
        try:
            res = _pub_mod.publish(db, acc, mat, None, st=st)
        finally:
            _pub_mod.Gate.check = _orig_check
            _pub_mod.get_adapter = _orig_getad
        check("适配器硬失败 → publish_fail 告警", not res.ok)
        db.expire_all()
        pf = [a for a in active_alerts(db)
              if a.kind == "publish_fail" and a.key == str(acc.id)]
        check("publish_fail 告警已落库", bool(pf), pf[0].message[:50] if pf else "无")
        cc = [a for a in active_alerts(db)
              if a.kind == "circuit" and a.key == str(acc.id)]
        check("第 5 次失败熔断跳闸 → circuit critical 告警",
              bool(cc) and cc[0].level == "critical" and "熔断" in cc[0].message,
              cc[0].message[:50] if cc else "无")

        _pub_mod.Gate.check = lambda self, *a, **k: (True, "")
        _pub_mod.get_adapter = lambda plat: _OkAdapter()
        try:
            res = _pub_mod.publish(db, acc, mat, None, st=st)
        finally:
            _pub_mod.Gate.check = _orig_check
            _pub_mod.get_adapter = _orig_getad
        check("发帖成功路径不炸", res.ok, res.error[:60])
        db.expire_all()
        left = [a for a in active_alerts(db)
                if a.kind in ("publish_fail", "circuit") and a.key == str(acc.id)]
        check("一次成功即消警(恢复确认:不能只报坏不报好)", not left,
              "; ".join(f"{a.kind}:{a.key}" for a in left))

        # --- 静默时段门(2026-10-23 夜审第 5 轮):跨零点配置(22→6)下也拦 ---
        #     门禁第 8 关以前是 `quiet_from <= h < quiet_to` 字面量,
        #     22→6 这种自然写法下**永远不成立** —— 凌晨照常放行发帖。
        #     现在问的是 `bionic.in_quiet_hours` 单一来源(与昼夜系数同一份)。
        #     打桩打在**真实调用点**(publisher 模块里的那个名字),两条断言:
        #     判 True 必须拦、判 False 必须放行 —— 只测"拦"测不出
        #     "是不是这一关拦的"(可能是前面某关先失败)。
        from app.services import matrix as _matrix

        _qmat = Material(title="静默门测试料", body="静默时段门禁测试正文",
                         domain="静默测试", state="pending")
        db.add(_qmat)
        db.commit()
        # ★ 自造号 + 自造料:fixture 号/料被前几组改过状态、造过任务
        #   (material_reuse 间隔门会替我先拦),用它们测不出第 8 关。
        _qacc = _matrix.register(db, "tieba",
                                 f"quiet-{uuid.uuid4().hex[:6]}",
                                 domain="静默测试")
        _qacc.state = "healthy"
        _qacc.warm_level = 50
        _qacc.cooldown_until = None
        db.add(_qacc)
        db.commit()
        _orig_qh = _pub_mod.in_quiet_hours
        try:
            _pub_mod.in_quiet_hours = lambda *a, **k: True
            _qok, _qwhy = _pub_mod.Gate(db, st).check(_qacc, _qmat)
            check("静默时段门生效(问共享判据,不是又一份字面量)",
                  (not _qok) and _qwhy == "静默时段", _qwhy)
            _pub_mod.in_quiet_hours = lambda *a, **k: False
            _qok2, _qwhy2 = _pub_mod.Gate(db, st).check(_qacc, _qmat)
            check("非静默时段同一门禁放行(证明拦的确实是这一关)",
                  _qok2, _qwhy2)
        finally:
            _pub_mod.in_quiet_hours = _orig_qh
            _drop_account(db, _qacc)
            db.delete(_qmat)
            db.commit()

        # --- 贴吧发帖/回帖未接入(第 7 轮夜审;2026-10-18 复调研)---
        #     以前每次真号发帖必炸 AttributeError,还被当账号失败罚
        #     (unknown + 熔断计数 + publish_fail 告警)—— 代码 bug 烧号。
        #     现在显式 NotImplementedError → adapter: 分支:任务失败但不罚账号。
        #     复调研结论:发帖=库方根本没有(自研 M3);回帖=master 有 add_post
        #     但未发版(等发版)。真适配器的消息断言在下面锁这些事实。
        class _NotImplAdapter:
            def publish(self, *a, **k):
                raise NotImplementedError("贴吧发帖未接入(M3)")

        _pub_mod.Gate.check = lambda self, *a, **k: (True, "")
        _pub_mod.get_adapter = lambda plat: _NotImplAdapter()
        try:
            res = _pub_mod.publish(db, acc, mat, None, st=st)
        finally:
            _pub_mod.Gate.check = _orig_check
            _pub_mod.get_adapter = _orig_getad
        check("能力未接入 → adapter: 失败(任务失败但不罚账号)",
              (not res.ok) and res.error.startswith("adapter:"), res.error[:60])
        db.expire_all()
        check("能力未接入不动账号状态(代码 bug 不是号的问题)",
              acc.state == "healthy", acc.state)
        ni = [a for a in active_alerts(db)
              if a.kind in ("publish_fail", "circuit") and a.key == str(acc.id)]
        check("能力未接入不发告警(别让代码 bug 制造狼来了)", not ni,
              "; ".join(f"{a.kind}:{a.key}" for a in ni))

        # ★ 贴吧发布 2026-10-18 改走**浏览器通道**(_BSK 由页面 JS 生成,
        #   自研协议实测必被判机器人)。断言的是**行为**:参数不全不许开
        #   浏览器、通道不可用不许罚账号、没等到帖子页**绝不当成功**。
        #   浏览器会话用假对象顶替(真浏览器要人登录,冒烟不碰)。
        import app.infra.browser as _browser_mod
        from app.adapters import tieba as _tb
        from app.infra.browser import BrowserUnavailable

        class _FakeBrowser:
            """假的浏览器会话:记录动作,可指定"提交后跳不跳转"。"""
            def __init__(self, lands_on_thread: bool = True):
                self.url = "https://tieba.baidu.com/f?kw=x"
                self.calls: list[tuple] = []
                self._lands = lands_on_thread
                self.typed: list[str] = []

            @property
            def page(self):
                return self

            def click(self, sel):
                self.calls.append(("click", sel))
                if self._lands:
                    self.url = "https://tieba.baidu.com/p/9876543210"

            def goto(self, url, timeout=None):
                self.calls.append(("goto", url))
                self.url = url
                return True

            def wait_for(self, sel, timeout=None):
                return bool(sel)            # 非空选择器一律"命中"

            def human_type(self, sel, text, per_char=None):
                self.calls.append(("type", sel))
                self.typed.append(text)
                return True

            def human_pause(self, lo=0.4, hi=1.8):
                return None

            def move_mouse(self, steps=6):
                return None

            def screenshot(self, tag=""):
                return f"/fake/{tag}.png"

        class _Ctx:
            """`open_session` 的替身:既是上下文管理器,又能直接当 session 用。"""
            def __init__(self, sess):
                self.sess = sess

            def __enter__(self):
                return self.sess

            def __exit__(self, *a):
                return None

        _ta = _tb.TiebaAdapter()
        _orig_open = _browser_mod.open_session
        _orig_wait = _tb._POST_WAIT_S
        _tb._POST_WAIT_S = 1                       # 别让"等跳转"真等 25s

        # ★ 有凭据 / 无凭据两组必须**同一颗种子**下比:凭据是这条路径的
        #   第一个闸门,打桩要打在真实调用点上(`credentials.credential_of`)
        import app.infra.credentials as _cred_mod

        _orig_cred = _cred_mod.credential_of
        _fake = _FakeBrowser()
        _browser_mod.open_session = lambda *a, **k: _Ctx(_fake)
        try:
            # ① 缺吧名 → 不开浏览器(拿不到参数就别弹窗)
            _cred_mod.credential_of = lambda a, k: "FAKE_BDUSS"
            r0 = _ta.publish(acc, "标题", "正文", target="")
            check("贴吧发帖缺吧名 → 失败且不开浏览器",
                  (not r0.ok) and _fake.calls == [], str(_fake.calls)[:60])

            # ② 缺 BDUSS → 同样不开浏览器,且标记需人工
            _cred_mod.credential_of = lambda a, k: ""
            r1 = _ta.publish(acc, "标题", "正文", target="测试吧")
            check("贴吧发帖缺 BDUSS → 失败 + needs_human(不罚账号)",
                  (not r1.ok) and r1.needs_human and _fake.calls == [],
                  r1.error[:60])

            # ③ 浏览器通道不可用(Playwright 没装)= 环境问题,**不是账号的错**
            _cred_mod.credential_of = lambda a, k: "FAKE_BDUSS"
            def _boom(*a, **k):
                raise BrowserUnavailable("未安装 Playwright")

            _browser_mod.open_session = _boom
            r2 = _ta.publish(acc, "标题", "正文", target="测试吧")
            check("浏览器通道不可用 → 失败 + needs_human(不把环境问题记到账号上)",
                  (not r2.ok) and r2.needs_human
                  and "浏览器通道不可用" in r2.error, r2.error[:60])

            # ④ 正常流程:真等到 /p/{tid} → 成功且带 tid
            _ok = _FakeBrowser(lands_on_thread=True)
            _browser_mod.open_session = lambda *a, **k: _Ctx(_ok)
            r3 = _ta.publish(acc, "标题", "正文内容", target="测试吧")
            check("浏览器发帖成功 → 返回 tid 与帖子 URL",
                  r3.ok and r3.tid == "9876543210" and "/p/9876543210" in r3.url,
                  f"{r3.tid}/{r3.url[:40]}")
            check("发帖是真的把标题和正文打进了页面(不是空跑)",
                  "标题" in _ok.typed and "正文内容" in _ok.typed,
                  str(_ok.typed)[:60])

            # ⑤ ★ 提交后没跳到帖子页 = 结果未知,**绝不当成功**
            #    (假成功比失败危险:系统会以为发成功了,继续烧这个号的额度)
            _bad = _FakeBrowser(lands_on_thread=False)
            _browser_mod.open_session = lambda *a, **k: _Ctx(_bad)
            r4 = _ta.publish(acc, "标题", "正文", target="测试吧")
            check("提交后没等到帖子页 → 不假成功(结果未知)",
                  (not r4.ok) and r4.needs_human and "未知" in r4.error,
                  r4.error[:60])

            # ⑥ 回帖:tid 非数字 → 直接失败,不开浏览器
            _nb = _FakeBrowser()
            _browser_mod.open_session = lambda *a, **k: _Ctx(_nb)
            r5 = _ta.comment(acc, "abc", "顶一下")
            check("贴吧回帖 tid 非数字 → 失败且不开浏览器",
                  (not r5.ok) and _nb.calls == [], r5.error[:60])
        finally:
            _browser_mod.open_session = _orig_open
            _cred_mod.credential_of = _orig_cred
            _tb._POST_WAIT_S = _orig_wait

        # --- 每日归因:无 LLM 不造假建议 ---
        st.llm_base_url = ""
        st.llm_api_key = ""
        ag = Strategist(db)
        d = ag.digest()
        check("digest 产出数据包(只摆事实不下结论)",
              isinstance(d, dict) and "account_states" in d and "posts_7d" in d,
              str(sorted(d))[:80])
        r = ag.llm_attribution()
        check("无 LLM 时不造假建议(建议栏留空+注明原因)",
              r.get("suggestions") == [] and "note" in r, str(r)[:80])
        n_sug_before = int(db.scalar(_select(_func.count()).select_from(
            Decision).where(Decision.suggestion != "")) or 0)
        _sch._run_attribution()
        n_sug_after = int(db.scalar(_select(_func.count()).select_from(
            Decision).where(Decision.suggestion != "")) or 0)
        check("归因作业不往库里塞假建议", n_sug_before == n_sug_after,
              f"{n_sug_before} → {n_sug_after}")

        # --- 有 LLM:建议走 llm_suggestion 单一实现入库(2026-10-18 去重复实现) ---
        # 以前 llm_attribution 内联了一份 `Decision(suggestion=...)`,专用方法
        # `llm_suggestion` 反而零调用 —— 同一逻辑两处,改一处必漏一处。
        # 打桩 _chat 返回两条建议,断言 ①建议真的落库(查值)②走的是
        # llm_suggestion(打桩计数,防内联副本复活)。
        import vendor.llm_client as _llm_mod

        _orig_chat = _llm_mod._chat

        def _fake_chat(base, key, model, sys_p, user_p, **kw):
            return ('{"suggestions": [{"direction": "影视资源吧删帖率高", '
                    '"confidence": 0.8, "reason": "近7天3条被删"}, '
                    '{"direction": "凌晨发帖存活差", "confidence": 0.6, '
                    '"reason": "2-5点存活率低"}]}')

        _llm_mod._chat = _fake_chat
        st.llm_base_url = "http://127.0.0.1:9/v1"
        st.llm_api_key = "k"
        _orig_ls = Strategist.llm_suggestion
        _ls_calls: list = []

        def _fake_ls(self, payload):
            _ls_calls.append(payload)
            return _orig_ls(self, payload)

        Strategist.llm_suggestion = _fake_ls
        try:
            r2 = ag.llm_attribution(d)
        finally:
            Strategist.llm_suggestion = _orig_ls
            _llm_mod._chat = _orig_chat
            st.llm_base_url = ""
            st.llm_api_key = ""
        n_sug_real = int(db.scalar(_select(_func.count()).select_from(
            Decision).where(Decision.suggestion != "")) or 0)
        check("有 LLM 时建议真的入库(查值:2 条)",
              len(r2.get("suggestions") or []) == 2
              and n_sug_real == n_sug_after + 2,
              f"返回 {len(r2.get('suggestions') or [])} 条,"
              f"库 {n_sug_after}→{n_sug_real}")
        check("建议入库走 llm_suggestion 单一实现(内联副本不许复活)",
              len(_ls_calls) == 2
              and _ls_calls[0]["direction"] == "影视资源吧删帖率高",
              str([c.get("direction") for c in _ls_calls]))

        # --- webhook:配了就真发,且失败不许拖崩主流程 ---
        import requests as _rq2

        _orig_post2 = _rq2.post
        sent: dict = {}

        def _fake_hook(url, json=None, **kw):
            sent["url"] = url
            sent["json"] = json
            return type("R", (), {"status_code": 200})()

        st.alert_webhook_url = "http://127.0.0.1:9999/hook"
        _rq2.post = _fake_hook
        try:
            raise_alert(db, "smoke_hook", "k1", "测试 webhook")
        finally:
            _rq2.post = _orig_post2
            st.alert_webhook_url = ""
        check("配了 webhook 就真发(含 kind/key/level)",
              sent.get("json", {}).get("kind") == "smoke_hook"
              and sent.get("json", {}).get("key") == "k1", str(sent.get("json"))[:80])
        # 恢复也要发 —— "只报坏不报好"会让运营养成无视告警的习惯
        # ★ 上面 finally 里把 alert_webhook_url 清回了空串,这里必须重设:
        #   空串 = 只落日志不发送,那这条断言就变成在测"空配置不发",而不是测恢复
        st.alert_webhook_url = "http://127.0.0.1:9999/hook"
        sent.clear()
        _rq2.post = _fake_hook
        try:
            resolve_alert(db, "smoke_hook", "k1")
        finally:
            _rq2.post = _orig_post2
            st.alert_webhook_url = ""
        check("恢复也发 webhook(不能只报坏不报好)",
              sent.get("json", {}).get("kind") == "smoke_hook_resolved",
              str(sent.get("json"))[:80])

        def _boom_hook(url, json=None, **kw):
            raise RuntimeError("告警通道自己挂了")

        st.alert_webhook_url = "http://127.0.0.1:9999/hook"
        _rq2.post = _boom_hook
        try:
            r = raise_alert(db, "smoke_hook", "k2", "通道挂了也要落库")
            ok_hook = r is not None
        finally:
            _rq2.post = _orig_post2
            st.alert_webhook_url = ""
        check("webhook 挂了不影响落库与主流程", ok_hook)

        # --- 号池卡死要报警(expired/rate_limited 只有人能救,不报 = 静默除名)---
        acc.state = "expired"
        db.add(acc)
        db.commit()
        _sch._run_audit()
        db.expire_all()
        sa = [a for a in active_alerts(db)
              if a.kind == "account_stuck" and a.key == str(acc.id)]
        check("号卡死(需人救)→ account_stuck 告警",
              bool(sa) and "expired" in sa[0].message,
              sa[0].message[:60] if sa else "无")
        check("卡死的号权重被下调", float(db.get(Account, acc.id).post_weight) > 0)
        acc.state = "healthy"
        db.add(acc)
        db.commit()
        _sch._run_audit()
        db.expire_all()
        sa = [a for a in active_alerts(db)
              if a.kind == "account_stuck" and a.key == str(acc.id)]
        check("号恢复可用 → 消警", not sa)

        # --- 已恢复的旧告警要清,表不能无限长 ---
        old = Alert(kind="old", key="k", message="很久以前", level="warning",
                    count=1, created_at=datetime.now() - timedelta(days=40),
                    last_at=datetime.now() - timedelta(days=40),
                    resolved_at=datetime.now() - timedelta(days=31))
        db.add(old)
        db.commit()
        # ★ 先存 id 再查:行被删掉之后访问 `old.id` 会抛 ObjectDeletedError
        #   (SQLAlchemy 认出这个实例对应的行已经不在了),断言自己的错会被
        #   误读成"清理功能坏了"
        old_id = old.id
        _sch._run_audit()
        db.expire_all()
        check("已恢复满 30 天的旧告警被清掉",
              db.get(Alert, old_id) is None)
        fresh = Alert(kind="fresh", key="k", message="刚恢复", level="warning",
                      count=1, created_at=datetime.now(),
                      last_at=datetime.now(), resolved_at=datetime.now())
        db.add(fresh)
        db.commit()
        _sch._run_audit()
        db.expire_all()
        check("刚恢复的告警不被误清", db.get(Alert, fresh.id) is not None)

        # --- 只读接口可调 ---
        from app.api import views as _views

        r_tasks = _views.tasks(status="", limit=10, db=db)
        check("GET /api/tasks 可调", r_tasks["total"] >= 0 and "items" in r_tasks)
        r_posts = _views.posts(alive=None, limit=10, db=db)
        check("GET /api/posts 可调", r_posts["total"] >= 0 and "items" in r_posts)
        r_mats = _views.materials(state="", limit=10, db=db)
        check("GET /api/materials 可调", r_mats["total"] >= 0 and "items" in r_mats)
        check("物料列表只回长度不回全文(看板不被正文卡死)",
              all("body" not in it and "body_len" in it for it in r_mats["items"]))
        r_dec = _views.decisions(limit=10, db=db)
        check("GET /api/decisions 可调", r_dec["total"] >= 0 and "items" in r_dec)
        r_alt = _views.alerts(active_only=True, hours=24, limit=10, db=db)
        check("GET /api/alerts 可调", r_alt["total"] >= 0 and "items" in r_alt)
        r_jobs = _views.jobs(db=db)
        check("GET /api/jobs 可调", r_jobs["total"] == len(_sch._JOB_INTERVALS),
              f"{r_jobs['total']} 个作业")
        # 看板与巡检判据一致:两处各写一遍迟早漂移,然后看板说正常、巡检在报警
        api_stalled = {it["job"] for it in r_jobs["items"] if it["stalled"]}
        check("看板停滞判定与巡检判据一致", api_stalled ==
              {j for j, _, _ in _sch.stalled_jobs(db)}, str(api_stalled))

        # --- 路由真的注册进了 app(白注册 = 前端 404)---
        import app.platform as _plat

        # ★ 走 openapi 路径表而不是 `app.routes`:新版本 Starlette 把
        #   include_router 包成了 `_IncludedRouter`,顶层对象**没有 .path**
        #   —— 直接遍历 routes 会得出"一个接口都没注册"的错误结论
        #   (断言自己的错被当成断言失败,是最难查的那种红)
        paths = set(_plat.app.openapi()["paths"])
        need = ("/api/tasks", "/api/posts", "/api/materials", "/api/decisions",
                "/api/alerts", "/api/jobs", "/api/suggestions/adopt")
        missing = [p for p in need if p not in paths]
        check("读接口已注册进 FastAPI", not missing, str(missing))
        # ★ 回归护栏:健康检查以前不在免鉴权白名单里(路径写成 /api/system/health,
        #   实际是 /api/health),设了 web_password 后监控探活每 30 秒吃一个 401
        check("健康检查在免鉴权白名单", "/api/health" in _plat._PUBLIC,
              str(sorted(_plat._PUBLIC)))

        # --- 日志落盘:守护进程跑几天,stdout 滚过去就没了 ---
        from app import logs as _logs

        n_h = len(_logging.getLogger().handlers)
        _logs.setup_logging()
        check("重复初始化不叠 handler(幂等)",
              len(_logging.getLogger().handlers) == n_h,
              f"{n_h} → {len(_logging.getLogger().handlers)}")
        marker = f"smoke-g17-{uuid.uuid4().hex[:8]}"
        _logging.getLogger("smoke.g17").info("日志落盘自检 %s", marker)
        for h in _logging.getLogger().handlers:
            h.flush()
        try:
            # ★ errors="replace":桌面启动器用**二进制追加**子进程 stdout,
            #   万一哪次混进了非 UTF-8 字节(Windows 上 Python 的 stdout 是
            #   GBK),读日志不该把整个冒烟炸掉 —— 判据只关心标记在不在。
            on_disk = marker in _logs.LOG_FILE.read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            on_disk = False
        check("日志真实落盘(logs/matrix.log)", on_disk, str(_logs.LOG_FILE))

    print("\n=== 18. 纯协议风控(第七轮:TLS 指纹 + 请求头完整性 + 降级)===")
    with get_session_factory()() as db:
        import app.infra.http as _http2
        from app.adapters.base import get_adapter
        from app.infra.egress import request_context
        from app.infra.identity import load_headers
        from app.services.matrix import register as _reg2

        tb = _reg2(db, "tieba", f"smoke-tb-{uuid.uuid4().hex[:6]}")
        ctx_nav = request_context(tb)
        ctx_xhr = request_context(tb, xhr=True)
        ctx_m = request_context(tb, mobile=True, xhr=True)

        # --- 头完整性:以前只发 3~5 个(UA + Accept-Language + sec-ch-ua),
        #     浏览器实际发 12~15 个,缺 sec-fetch-* / Accept 就是脚本特征 ---
        need = ("User-Agent", "Accept", "Accept-Language", "Accept-Encoding",
                "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site")
        miss = [k for k in need if k not in ctx_nav.headers]
        check("导航请求头齐全(不再只有 UA)", not miss, str(miss))
        check("请求头数量够(>=8)", len(ctx_nav.headers) >= 8,
              f"{len(ctx_nav.headers)} 个")
        check("桌面端带 sec-ch-ua(与 UA 同源)",
              "sec-ch-ua" in ctx_nav.headers and "sec-ch-ua-platform" in ctx_nav.headers)
        # 移动端 Safari/iOS 不发 sec-ch-ua —— 发了反而是自曝
        check("移动端不发 sec-ch-ua(移动端 Safari 特征)",
              "sec-ch-ua" not in ctx_m.headers)
        check("移动端用移动端 UA", "iPhone" in ctx_m.ua or "Android" in ctx_m.ua,
              ctx_m.ua[:40])

        # --- 头集必须跟请求类型一致:接口请求不能带"打开页面"的头 ---
        check("接口请求用 AJAX 头集(sec-fetch-mode=cors)",
              ctx_xhr.headers.get("sec-fetch-mode") == "cors"
              and ctx_xhr.headers.get("X-Requested-With") == "XMLHttpRequest",
              str(ctx_xhr.headers.get("sec-fetch-mode")))
        check("导航请求用导航头集(sec-fetch-mode=navigate)",
              ctx_nav.headers.get("sec-fetch-mode") == "navigate",
              str(ctx_nav.headers.get("sec-fetch-mode")))

        # --- TLS 指纹:impersonate 必须真的传到 curl_cffi,不能只是个字段 ---
        seen: dict = {}

        class _FakeCffi2:
            @staticmethod
            def request(method, url, **kw):
                seen.update(kw)
                return type("R", (), {"status_code": 200, "text": "",
                                      "json": staticmethod(lambda: {})})()

            @staticmethod
            def get(url, **kw):
                seen.update(kw)
                return type("R", (), {"status_code": 200, "text": "",
                                      "json": staticmethod(lambda: {})})()

        _orig2 = _http2.CFFI
        _http2.CFFI = _FakeCffi2
        try:
            _http2.get(ctx_nav, "https://example.com/x")
        finally:
            _http2.CFFI = _orig2
        check("impersonate 真的传给了 curl_cffi(TLS 指纹接线)",
              seen.get("impersonate") == ctx_nav.impersonate,
              str(seen.get("impersonate")))
        check("代理与头一起进请求",
              seen.get("headers", {}).get("User-Agent") == ctx_nav.ua)

        # --- 降级:curl_cffi 不在也不能把链路搞崩(丢指纹但不崩) ---
        _http2.CFFI = None
        try:
            import requests as _rq3

            # ★ 打 `requests.request` 而不是 `.get` —— 降级路径调的是
            #   `requests.request(method, url, **kw)`,桩打错就变成真发请求
            _orig_req3 = _rq3.request

            def _fake_req(method, url, **kw):
                seen.clear()
                seen.update(kw)
                return type("R", (), {"status_code": 200, "text": ""})()

            _rq3.request = _fake_req
            try:
                ok_down = _http2.get(ctx_nav, "https://example.com/y").status_code == 200
            finally:
                _rq3.request = _orig_req3
        finally:
            _http2.CFFI = _orig2
        check("curl_cffi 不可用时降级到 requests(不崩)", ok_down)
        check("降级时不带 impersonate 参数(requests 不认)",
              "impersonate" not in seen)

        # --- 静态护栏:适配器不许再用裸 requests(用了就没 TLS 指纹) ---
        bad2 = []
        for f in (ROOT / "app" / "adapters").glob("*.py"):
            t = f.read_text(encoding="utf-8")
            if "import requests" in t and "app.infra.http" not in t:
                bad2.append(f.name)
        check("适配器无裸 requests(否则 TLS 指纹丢失)", not bad2, str(bad2))
        check("贴吧走 aiotieba 协议(UA/指纹由协议库管)",
              "aiotieba.Client" in (ROOT / "app" / "adapters" / "tieba.py"
                                    ).read_text(encoding="utf-8"))
        # ★ 用完即清(2026-10-22 夜审第 4 轮):tb 只服务本组的头/TLS 断言。
        _drop_account(db, tb)

    print("\n=== 19. 规避自动化脚本特征(第八轮)===")
    with get_session_factory()() as db:
        # --- ★ 作业抖动:cron `*/10` 是**整点触发**,真人不会准点刷贴吧 ---
        class _StubSched2:
            def __init__(self):
                self.jobs: list[dict] = []

            def add_job(self, fn, id, name, max_instances, coalesce,
                        misfire_grace_time, jitter=0, **trigger):
                self.jobs.append({"id": id, "jitter": jitter, **trigger})

        stub2 = _StubSched2()
        _sch.register(stub2)
        no_jit = [j["id"] for j in stub2.jobs if not j.get("jitter")]
        check("每个作业都带触发抖动(不再整点跑)", not no_jit, str(no_jit))
        # 抖动必须远小于停滞判据容错(间隔×2.5+5 分钟),否则告警自伤
        over = []
        for j in stub2.jobs:
            interval = _sch._JOB_INTERVALS.get(j["id"], 10)
            tol = interval * 2.5 + 5
            if j.get("jitter", 0) / 60 > tol * 0.5:
                over.append((j["id"], j["jitter"], tol))
        check("抖动量小于停滞判据容错(不会自伤报警)", not over, str(over))
        check("抖动上限 5 分钟(打散但不影响调度)",
              max(j.get("jitter", 0) for j in stub2.jobs) <= 300,
              str(max(j.get("jitter", 0) for j in stub2.jobs)))

        # --- 行为层:拟人延迟/停留时长/作息已在第 2、11 组断言,这里查配置口径 ---
        from app.services.bionic import bionic_delay

        ds2 = [bionic_delay(60, 300) for _ in range(200)]
        import statistics as _sts

        check("延迟有分布而非定值(禁止固定 sleep)",
              _sts.pstdev(ds2) > 20, f"标准差={_sts.pstdev(ds2):.0f}")

        # --- 指纹层静态护栏 ---
        bad3 = []
        for f in (ROOT / "app" / "adapters").glob("*.py"):
            t = f.read_text(encoding="utf-8")
            if "_UA" in t or '"User-Agent": "Mozilla' in t:
                bad3.append(f.name)
        check("适配器无硬编码 UA/UA 池", not bad3, str(bad3))
        # ★ 查的不是"有没有 sleep"(拟人等待当然要睡),而是**间隔值写没写死**。
        #   `_nap(30)` 这种常数就是机器节奏,必须是 `_nap(warm_gap(st))` 这种随机值
        import re

        wm_txt = (ROOT / "app" / "services" / "warmer.py").read_text(encoding="utf-8")
        fixed = re.findall(r"_nap\(\s*[\d.]+\s*\)", wm_txt)
        check("养号间隔不写死数字(必须来自拟人模型)", not fixed, str(fixed))
        check("养号间隔确实调用了随机源",
              "warm_gap(" in wm_txt and "page_read_time(" in wm_txt)

    print("\n=== 20. 探测失败 ≠ 存活(第九轮:check_alive 假绿复查)===")
    with get_session_factory()() as db:
        import app.infra.http as _http3
        import vendor._compat as _vc
        from app.adapters.base import get_adapter
        from app.adapters.tieba import TiebaAdapter
        from app.db.models import Account, PublishedPost
        from app.services.survival import check_post, sweep

        # --- 适配器层:探测异常必须报 probe_failed,不许吞成 (True, "") ---
        # ★ 本轮修的 bug:微博/知乎的 check_alive 曾把异常吞成"活着",
        #   贴吧修过的那两份复制忘了跟着改 —— 同一逻辑复制三份、
        #   改一处漏一处的典型。三个平台口径必须一致。
        def _boom(*a, **kw):
            raise ConnectionError("模拟网络故障")

        _orig_rv = _http3.request_via
        _http3.request_via = _boom
        try:
            # ★ 知乎 probe 只认 `/answer/{id}` 路径(2026-10-18):非回答
            #   形状的 URL 在发请求前就短路(不指标),打桩必须打在真实
            #   调用点上 —— 用通用 example.com URL 等于没打到桩。
            _probe_urls = {
                "weibo": "https://example.com/p/1",
                "zhihu": "https://www.zhihu.com/question/123/answer/456",
            }
            for plat in ("weibo", "zhihu"):
                alive, reason = get_adapter(plat).check_alive(
                    _probe_urls[plat], cookie="c", account=None)
                check(f"{plat} 探测失败报 probe_failed(不吞成存活)",
                      alive is True and reason == "probe_failed",
                      f"{alive}/{reason}")
        finally:
            _http3.request_via = _orig_rv

        _orig_ra = _vc.run_async

        def _boom_async(coro, *a, **kw):
            # 桩先抛异常 → 协程没人 await,主动 close 掉免得 RuntimeWarning
            # 混在输出里(警告看多了人就会开始忽略输出)
            try:
                coro.close()
            except Exception:  # noqa: BLE001
                pass
            raise TimeoutError("模拟探测超时")

        _vc.run_async = _boom_async
        try:
            alive, reason = get_adapter("tieba").check_alive(
                "https://tieba.baidu.com/p/123456", account=None)
        finally:
            _vc.run_async = _orig_ra
        check("tieba 探测失败报 probe_failed(不吞成存活)",
              alive is True and reason == "probe_failed", f"{alive}/{reason}")

        # --- 存活层:probe_failed 不判死、不留死因、不回流 ---
        acc = db.query(Account).first()
        # ★ 清到被测查询的完整范围(第 ㉛ 条):第 14 组造过一条"死帖 +
        #   没回流"的夹具(2 天前),sweep 末尾新增的"死帖补回流"通道会把
        #   它喂回来 —— 不清,下面两条 feedback==0 断言测的就不是本组
        #   这两条 probe_failed 帖了。补回流而不是删行:这正是修复后
        #   生产环境会发生的事。
        from app.services.survival import maybe_feedback as _mf20

        for _p20 in db.query(PublishedPost).filter(
                PublishedPost.alive.is_(False),
                PublishedPost.feedback_at.is_(None)).all():
            _mf20(db, _p20)
        db.expire_all()
        post = PublishedPost(account_id=acc.id, platform="tieba",
                             url="https://tieba.baidu.com/p/999001",
                             tid="999001", alive=True,
                             published_at=datetime.now() - timedelta(hours=48))
        db.add(post)
        db.commit()
        # ★ Survival 走 adapter.probe()(存活+指标一次拿全,M1),打桩目标
        #   从 check_alive 换成 probe —— 默认 probe 虽然包 check_alive,但
        #   贴吧**覆写**了 probe,桩必须打在真实调用点上(第 10 轮教训:
        #   保护要放在离破坏点最近处,别打在没人走的路径上)。
        _orig_probe = TiebaAdapter.probe
        TiebaAdapter.probe = (
            lambda self, url, cookie="", account=None: (True, "probe_failed", None))
        try:
            alive, reason = check_post(db, post)
            # ★ 帖子已活满 48h:若探测失败被当成"活着",这一轮就会回流
            #   (alive=True 且过 24h 线) → 老虎机收到假成功。
            #   正确纪律:sweep 见到 probe_failed 直接 continue,不回流。
            stat = sweep(db, limit=10)
        finally:
            TiebaAdapter.probe = _orig_probe
        check("存活层:探测失败不判死", alive and reason == "probe_failed",
              f"{alive}/{reason}")
        check("存活层:探测失败不留死亡原因(区别于真死)",
              post.death_reason == "probe_failed", str(post.death_reason))
        check("存活层:探测失败也更新 checked_at(不饿死其他帖)",
              post.checked_at is not None)
        check("存活层:探测失败的帖子不回流(老虎机不收假信号)",
              stat["feedback"] == 0, str(stat))
        check("存活层:探测失败不计入死亡(不误杀)",
              stat["died"] == 0, str(stat))

        # --- 存活层:适配器**自己抛异常**(不是返回 probe_failed)也按探测失败
        #     处理,且 bookkeeping 必须与 probe_failed 分支一致 —— 注释里声明
        #     "checked_at 在分支之前统一置",except 分支就不能偷偷跳过 ---
        post2 = PublishedPost(account_id=acc.id, platform="tieba",
                              url="https://tieba.baidu.com/p/999002",
                              tid="999002", alive=True,
                              published_at=datetime.now() - timedelta(hours=48))
        db.add(post2)
        db.commit()

        def _boom_probe(self, url, cookie="", account=None):
            raise ConnectionError("模拟探测链路整体故障")

        TiebaAdapter.probe = _boom_probe
        try:
            alive2, reason2 = check_post(db, post2)
            stat2 = sweep(db, limit=10)
        finally:
            TiebaAdapter.probe = _orig_probe
        check("存活层:适配器抛异常不判死(按探测失败处理)",
              alive2 is True and reason2 == "probe_failed", f"{alive2}/{reason2}")
        check("存活层:适配器抛异常也更新 checked_at(与分支注释一致)",
              post2.checked_at is not None)
        check("存活层:适配器抛异常也留死亡原因痕迹",
              post2.death_reason == "probe_failed", str(post2.death_reason))
        check("存活层:适配器抛异常不回流(老虎机不收假信号)",
              stat2["feedback"] == 0, str(stat2))

        # --- 首发就死的帖子也要回流(2026-10-23 夜审第 6 轮)---
        #     sweep 原来只选 alive=True 的帖,而 maybe_feedback 的死帖
        #     分支要"死满 1h"—— 首发 1 小时内就死掉的帖此后再不进任何
        #     一轮 sweep,老虎机系统性丢失"死得最快"的负样本(判词接不到
        #     信号,比不接更糟)。修法:sweep 末尾对"死帖+没回流+死满 1h"
        #     补一轮直接回流,**不重探**(死亡早已探明,重探是白打一次
        #     网盘接口)。
        _qd_old = PublishedPost(account_id=acc.id, platform="tieba",
                                url="https://tieba.baidu.com/p/999004",
                                tid="999004", alive=False,
                                published_at=datetime.now()
                                - timedelta(minutes=90))
        _qd_new = PublishedPost(account_id=acc.id, platform="tieba",
                                url="https://tieba.baidu.com/p/999005",
                                tid="999005", alive=False,
                                published_at=datetime.now()
                                - timedelta(minutes=30))
        db.add_all([_qd_old, _qd_new])
        db.commit()

        def _boom_probe2(self, url, cookie="", account=None):
            raise ConnectionError("模拟探测链路整体故障")

        _orig_probe3 = TiebaAdapter.probe
        TiebaAdapter.probe = _boom_probe2
        try:
            # ★ 主循环(活帖)仍走打桩的探测:证明补回流通道不依赖探测,
            #   也不被探测失败连坐(probe_failed 的活帖照样不回流)。
            _stat3 = sweep(db, limit=10)
        finally:
            TiebaAdapter.probe = _orig_probe3
        check("首发 90 分钟就死的帖子也回流(不再被 alive 过滤器漏掉)",
              _stat3["feedback"] >= 1 and _qd_old.feedback_at is not None,
              str(_stat3))
        check("死帖未满 1h 仍不回流(延迟判据还在)",
              _qd_new.feedback_at is None, str(_qd_new.feedback_at))
        check("死帖补回流不重探(不打探活请求,只补记账)",
              _qd_new.checked_at is None, str(_qd_new.checked_at))

    print("\n=== 21. 错误传播(第十轮:aiotieba .err 接回 Warmer)===")
    with get_session_factory()() as db:
        # ★ 第 8 轮夜审修的断裂:aiotieba 的 handle_exception 把服务端异常
        #   (限流/验证码)吞进响应 .err、返回空对象,适配器 bool() 一转全丢 →
        #   Warmer 的 hub.report 永远只收到写死的"养号全部动作失败" →
        #   ERROR_MAP 一个关键词都跑不到 → 号被限流也只判 unknown(5 分钟)。
        #   本组把整条链锁死:_unwrap → 适配器上抛 → Warmer 接住 → from_error。
        from aiotieba.exception import BoolResponse, TiebaServerError, TiebaValueError

        from app.adapters.base import WarmAction
        from app.adapters.tieba import TiebaAdapter, _unwrap
        from app.db.models import AccountEvent
        from app.services.warmer import warm_account

        # --- _unwrap 单测:.err 原样抛出,无错不误伤 ---
        boom = TiebaServerError(23, "您操作的频率过快,请稍后再试")
        br = BoolResponse()
        br.err = boom
        try:
            _unwrap(br)
            raised = None
        except Exception as exc:  # noqa: BLE001
            raised = exc
        check("_unwrap 把 .err 原样抛出(就是那个异常对象,不是包装)",
              raised is boom, repr(raised))
        try:
            _unwrap(BoolResponse())
            clean = True
        except Exception:  # noqa: BLE001
            clean = False
        check("_unwrap 对无错响应静默通过(不误伤成功路径)", clean)

        # --- 适配器层:假 aiotieba Client(不联网),错误必须带真实原因上抛 ---
        class _FakePosts(list):
            """假 get_posts/search 返回值:可迭代 + 可挂 .err(同 aiotieba)。"""

        class _FakeForum:
            def __init__(self, fname):
                self.fname = fname

        class _FakeClient:
            def __init__(self, **kw):
                self.kw = kw

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get_posts(self, tid, pn=1, with_comments=True,
                                comment_rn=4):
                r = _FakePosts(["post"])
                r.err = self.kw.get("posts_err")
                return r

            async def search_global(self, keyword, *a, **kw):
                r = _FakePosts(["thread"])
                r.err = self.kw.get("search_err")
                return r

            async def get_self_follow_forums(self):
                r = _FakePosts([_FakeForum("考研吧")])
                r.err = self.kw.get("forums_err")
                return r

            async def sign_forum(self, fname):
                r = BoolResponse()
                r.err = self.kw.get("sign_err")
                return r

            async def agree(self, tid, pid=0, is_comment=False):
                r = BoolResponse()
                r.err = self.kw.get("agree_err")
                return r

            async def follow_forum(self, fname):
                r = BoolResponse()
                r.err = self.kw.get("follow_err")
                return r

        acc = db.query(Account).first()
        _orig_client = TiebaAdapter._client
        _orig_bduss = TiebaAdapter._bduss
        TiebaAdapter._bduss = lambda self, account: "FAKE-BDUSS"

        def _mk(**kw):
            TiebaAdapter._client = (
                lambda self, bduss, proxy_url="": _FakeClient(**kw))

        def _catch(fn):
            try:
                fn()
                return None
            except Exception as exc:  # noqa: BLE001
                return exc

        try:
            # like 被限流:以前 bool() 吞成 False,真实原因到不了状态机
            _mk(agree_err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            got = _catch(lambda: TiebaAdapter().warm(
                acc, WarmAction(kind="like", target="123456")))
            check("贴吧 like 限流 → 真实原因上抛(不再吞成裸 False)",
                  isinstance(got, TiebaServerError) and "频率过快" in str(got),
                  repr(got))

            # browse 探测失败 ≠ 空帖
            _mk(posts_err=TiebaServerError(28, "服务内部错误"))
            got = _catch(lambda: TiebaAdapter().warm(
                acc, WarmAction(kind="browse", target="123456")))
            check("贴吧 browse 失败 → 真实原因上抛(空帖不再冒充结果)",
                  isinstance(got, TiebaServerError), repr(got))

            # --- page 翻页(第 10 轮夜审接入):命中 get_posts 且 pn ∈ {2,3} ---
            class _PageClient(_FakeClient):
                """假 Client:记录 get_posts 的 pn,复刻翻页调用现场。"""

                def __init__(self, **kw):
                    super().__init__(**kw)
                    self.pns = []

                async def get_posts(self, tid, pn=1, with_comments=True):
                    self.pns.append(pn)
                    r = _FakePosts(["post"])
                    r.err = self.kw.get("posts_err")
                    return r

            _pc = _PageClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _pc
            ok_page = TiebaAdapter().warm(acc, WarmAction(kind="page",
                                                          target="123456"))
            check("贴吧 page 翻页 → 读第 2-3 页且成功返回 True",
                  ok_page is True and bool(_pc.pns)
                  and all(pn in (2, 3) for pn in _pc.pns), str(_pc.pns))

            # page 被限流:同 browse,真实原因必须上抛(吞了状态机就判不出 rate_limited)
            _mk(posts_err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            got = _catch(lambda: TiebaAdapter().warm(
                acc, WarmAction(kind="page", target="123456")))
            check("贴吧 page 失败 → 真实原因上抛(翻页不吞成裸 False)",
                  isinstance(got, TiebaServerError) and "频率过快" in str(got),
                  repr(got))

            # page 缺 tid:显式跳过,**不发请求**(参数口径不对比失败更糟)
            _pc2 = _PageClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _pc2
            ok_no_tid = TiebaAdapter().warm(acc, WarmAction(kind="page",
                                                            target=""))
            check("贴吧 page 缺 tid → 跳过且不发请求",
                  ok_no_tid is False and _pc2.pns == [], str(_pc2.pns))

            # --- comments 看评论区(2026-10-17 白天工单,贴吧专属)---
            # 复刻真实调用现场:get_posts(with_comments=True, comment_rn=10)。
            # 判据同 browse(帖子可读即成功)—— 楼中楼为空≠失败,没人盖楼
            # 很正常,拿"评论数>0"当判据会把正常帖判成失败。
            class _CommentsClient(_FakeClient):
                """假 Client:记录 get_posts 的 with_comments / comment_rn。"""

                def __init__(self, **kw):
                    super().__init__(**kw)
                    self.calls = []

                async def get_posts(self, tid, pn=1, with_comments=True,
                                    comment_rn=4):
                    self.calls.append({"with_comments": with_comments,
                                       "comment_rn": comment_rn})
                    r = _FakePosts(["post"])
                    r.err = self.kw.get("posts_err")
                    return r

            _cc = _CommentsClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _cc
            ok_cm = TiebaAdapter().warm(acc, WarmAction(kind="comments",
                                                        target="123456"))
            check("贴吧 comments 看评论 → with_comments=True 拉楼中楼且成功",
                  ok_cm is True and bool(_cc.calls)
                  and _cc.calls[0]["with_comments"] is True,
                  str(_cc.calls))

            _mk(posts_err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            got = _catch(lambda: TiebaAdapter().warm(
                acc, WarmAction(kind="comments", target="123456")))
            check("贴吧 comments 失败 → 真实原因上抛(看评论不吞成裸 False)",
                  isinstance(got, TiebaServerError) and "频率过快" in str(got),
                  repr(got))

            _cc2 = _CommentsClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _cc2
            ok_cm_no = TiebaAdapter().warm(acc, WarmAction(kind="comments",
                                                           target=""))
            check("贴吧 comments 缺 tid → 跳过且不发请求",
                  ok_cm_no is False and _cc2.calls == [], str(_cc2.calls))

            # --- profile 逛楼主主页(2026-10-17 白天工单,贴吧专属)---
            # 两连请求:get_posts 现拿 Posts.thread.author_id(已匿名实证),
            # 再 get_user_posts(author_id)。uid=0(拿不到作者)必须显式
            # 跳过 —— 拿 0 硬发要么报错要么返回无关内容,都是假动作。
            class _ProfileThread:
                def __init__(self, author_id):
                    self.author_id = author_id

            class _FakeUserPostss(list):
                """假 get_user_posts 返回值:可迭代 + 可挂 .err。"""

                def __init__(self, objs, err=None):
                    super().__init__(objs)
                    self.err = err

            class _ProfileClient(_FakeClient):
                """假 Client:复刻 profile 两连请求现场。"""

                def __init__(self, author_id=7097968096, **kw):
                    super().__init__(**kw)
                    self.author_id = author_id
                    self.seq = []

                async def get_posts(self, tid, pn=1, with_comments=True,
                                    comment_rn=4):
                    self.seq.append("get_posts")
                    r = _FakePosts(["post"])
                    r.thread = _ProfileThread(self.author_id)
                    r.err = self.kw.get("posts_err")
                    return r

                async def get_user_posts(self, id_, pn=1, rn=20):
                    self.seq.append(("get_user_posts", id_))
                    return _FakeUserPostss(["upost"] * 3,
                                           self.kw.get("user_err"))

            _pc3 = _ProfileClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _pc3
            ok_pf = TiebaAdapter().warm(acc, WarmAction(kind="profile",
                                                        target="123456"))
            check("贴吧 profile 逛主页 → 先拿 author_id 再翻用户历史(两连都成功)",
                  ok_pf is True
                  and _pc3.seq == ["get_posts", ("get_user_posts", 7097968096)],
                  str(_pc3.seq))

            _pc4 = _ProfileClient(author_id=0)
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _pc4
            ok_pf0 = TiebaAdapter().warm(acc, WarmAction(kind="profile",
                                                         target="123456"))
            check("贴吧 profile 拿不到 author_id → 跳过且不发第二次请求",
                  ok_pf0 is False and _pc4.seq == ["get_posts"],
                  str(_pc4.seq))

            _pc5 = _ProfileClient(
                user_err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _pc5
            got = _catch(lambda: TiebaAdapter().warm(
                acc, WarmAction(kind="profile", target="123456")))
            check("贴吧 profile 第二跳限流 → 真实原因上抛(两连请求都不吞)",
                  isinstance(got, TiebaServerError) and "频率过快" in str(got),
                  repr(got))

            _pc6 = _ProfileClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _pc6
            ok_pf_no = TiebaAdapter().warm(acc, WarmAction(kind="profile",
                                                           target=""))
            check("贴吧 profile 缺 tid → 跳过且不发请求",
                  ok_pf_no is False and _pc6.seq == [], str(_pc6.seq))

            # --- follow 关注吧(2026-10-22 夜审第 7 轮)---
            #   现在 follow 只剩贴吧一条路(知乎/微博因目标形状不可知已摘除),
            #   而它以前**只有池层锁**("follow 动作带 forum"),适配器层的
            #   `follow_forum` 桩从来没被调用过 —— follow_forum 收到的是
            #   **吧名还是 tid** 没人验。拿 tid 去关注会静默失败(两种错误
            #   长得一样),所以适配器显式拒绝缺吧名/传 tid。
            class _FollowClient(_FakeClient):
                """假 Client:记录 follow_forum 收到的 fname。"""

                def __init__(self, **kw):
                    super().__init__(**kw)
                    self.fnames = []

                async def follow_forum(self, fname):
                    self.fnames.append(fname)
                    r = BoolResponse()
                    r.err = self.kw.get("follow_err")
                    return r

            _fc = _FollowClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _fc
            ok_ff = TiebaAdapter().warm(acc, WarmAction(
                kind="follow", target="123456", forum="考研吧"))
            check("★ 贴吧 follow 拿**吧名**去关注(不是 tid —— 拿 tid 会静默失败)",
                  ok_ff is True and _fc.fnames == ["考研吧"],
                  f"ok={ok_ff} 收到={_fc.fnames}")

            # 对照:只有 tid 没有吧名 → 显式跳过,**不发请求**(缺参纪律)
            _fc2 = _FollowClient()
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _fc2
            ok_ff2 = TiebaAdapter().warm(acc, WarmAction(
                kind="follow", target="123456", forum=""))
            check("follow 缺吧名(只给 tid)→ 跳过且不发请求(参数口径不对比失败更糟)",
                  ok_ff2 is False and _fc2.fnames == [], str(_fc2.fnames))

            # 风控:与 like/page 同一纪律 —— 真实原因上抛,不吞成裸 False
            _mk(follow_err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            got = _catch(lambda: TiebaAdapter().warm(
                acc, WarmAction(kind="follow", target="123456",
                                forum="考研吧")))
            check("贴吧 follow 限流 → 真实原因上抛(不吞成裸 False)",
                  isinstance(got, TiebaServerError) and "频率过快" in str(got),
                  repr(got))

            # ★ 签到假绿(本轮最高价值):拿关注吧列表失败时,以前 for 循环
            #   不跑、return 初始值 True —— 签到"成功"、+2 分、还被洗白
            _mk(forums_err=TiebaServerError(23, "网络不给力"))
            got = _catch(lambda: TiebaAdapter().sign(acc))
            check("签到拿关注吧列表失败 → 抛异常(不再返回 True 假绿)",
                  isinstance(got, TiebaServerError), repr(got))

            # 单个吧撞限流:立刻停 + 上抛(以前 except 吞掉继续签,挨个撞墙)
            # ★ 用贴吧**真实限流文案**("频率过快"):ERROR_MAP 第 8 轮才补上
            #   这个整词 —— 以前只收"频繁",服务端原文来了也匹配不上
            _mk(sign_err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            got = _catch(lambda: TiebaAdapter().sign(acc))
            check("单吧签到撞限流 → 立刻停并上抛(HARMFUL 禁止重试)",
                  isinstance(got, TiebaServerError) and "频率过快" in str(got),
                  repr(got))

            # "已签过"(bonus=0)是良性:不当失败,继续签完剩下的吧
            _mk(sign_err=TiebaValueError("sign_bonus_point is 0"))
            ok_benign = TiebaAdapter().sign(acc)
            check("已签过(bonus=0)按良性跳过,签到仍成功", ok_benign is True,
                  str(ok_benign))

            # 成功路径不能被打断
            _mk()
            ok_sign = TiebaAdapter().sign(acc)
            check("签到全成功仍返回 True(修复没把路堵死)", ok_sign is True,
                  str(ok_sign))
            ok_like = TiebaAdapter().warm(acc, WarmAction(kind="like",
                                                          target="123456"))
            check("点赞成功仍返回 True", ok_like is True, str(ok_like))

            # 存活探测:失败 → probe_failed,不再是 (False,"deleted") 误杀活帖
            _mk(posts_err=TiebaServerError(28, "服务内部错误"))
            alive, reason = TiebaAdapter().check_alive(
                "https://tieba.baidu.com/p/123456", account=None)
            check("存活探测失败 → probe_failed(不再误判 deleted 误杀活帖)",
                  alive is True and reason == "probe_failed",
                  f"{alive}/{reason}")
            _mk()
            alive, reason = TiebaAdapter().check_alive(
                "https://tieba.baidu.com/p/123456", account=None)
            check("活帖探测成功仍判活", alive is True and reason == "",
                  f"{alive}/{reason}")

            class _EmptyClient(_FakeClient):
                async def get_posts(self, tid, pn=1, with_comments=True):
                    r = _FakePosts()
                    r.err = None
                    return r

            TiebaAdapter._client = (
                lambda self, bduss, proxy_url="": _EmptyClient())
            alive, reason = TiebaAdapter().check_alive(
                "https://tieba.baidu.com/p/123456", account=None)
            check("真空帖(无错)才判 deleted(删帖判定没错杀)",
                  alive is False and reason == "deleted", f"{alive}/{reason}")
        finally:
            TiebaAdapter._client = _orig_client
            TiebaAdapter._bduss = _orig_bduss

        # --- Warmer 层:全挂时真实原因进 hub.report → ERROR_MAP 判 rate_limited ---
        # 第 17 组给账号#1 喂过 5 连败(测熔断告警),熔断状态是单例持久的,
        # 不复位的话 warm_account 直接"熔断中"跳过,上报链根本跑不到
        from app.infra.circuit import reset_circuit

        reset_circuit()
        acc2 = db.query(Account).first()
        acc2.state = "healthy"
        acc2.cooldown_until = None
        db.add(acc2)
        db.commit()
        _orig_warm = TiebaAdapter.warm

        def _warm_rl(self, account, action):
            raise TiebaServerError(23, "您操作的频率过快,请稍后再试")

        TiebaAdapter.warm = _warm_rl
        import app.services.warmer as _wm2

        _real_nap = _wm2._nap
        _wm2._nap = lambda sec: None
        try:
            r21 = warm_account(db, acc2)
        finally:
            _wm2._nap = _real_nap
            TiebaAdapter.warm = _orig_warm
        # ★ 查的是**值**:没有本链路,这里只会是 unknown(5 分钟冷却),
        #   号会继续拿头撞限流墙;接上后才判 rate_limited(3 小时)
        check("养号全挂 → 账号判 rate_limited(真实原因进了 ERROR_MAP)",
              acc2.state == "rate_limited", f"{acc2.state} / {str(r21)[:60]}")
        ev = db.query(AccountEvent).filter_by(account_id=acc2.id).order_by(
            AccountEvent.id.desc()).first()
        check("状态事件里留了真实原因(不是写死的'养号全部动作失败')",
              ev is not None and "频率过快" in (ev.note or ""),
              (ev.note or "")[:80] if ev else "无事件")

    print("\n=== 22. 采集路径 .err(第 9 轮:vendor 搜索吞异常 → app 侧零结果复核)===")
    with get_session_factory()() as db:
        # ★ 第 8 轮修的是适配器**直接调用**的 4 个 aiotieba 消费点;采集走
        #   `vendor/tieba_search.py`,它的 `_search_async` 没接 `.err` ——
        #   `handle_exception` 失败时返回空对象 + 异常塞 `.err`,`list(res)`
        #   一转,限流被读成"0 条结果":违反该模块纪律 1("绝不返回空列表"),
        #   也正是 harvester 纪律 1 防的假阴性(采集"成功"、0 条、无告警)。
        #   vendor 禁改(redian 上游)→ 适配器 `search()` 包一层零结果复核
        #   (`_probe_empty`)。本组打桩 `aiotieba.Client` 复现缺陷现场,
        #   走**真实的 vendor 代码**把整条链锁死。
        import aiotieba
        from aiotieba.exception import TiebaServerError

        from app.adapters.tieba import TiebaAdapter
        from app.services.harvester import harvest
        from vendor.tieba_search import TiebaSearchError

        class _FakeSearchRes(list):
            """假 `SearchGlobals`:可迭代 + 可挂 `.err`(复刻 handle_exception 契约)。"""

        class _FakeThread:
            """假搜索结果对象:`_row` 要的字段都在(与 aiotieba 对齐)。"""

            def __init__(self, tid: str = "123456789") -> None:
                self.tid = tid
                self.title = "考研资料 网盘"
                self.content = "摘要里通常没有链"
                self.author_name = "smoke-author"
                self.author_id = "10086"
                self.post_num = 3
                self.create_time = 1700000000
                self.forum_name = "考研吧"

        def _mk_fake(objs: list, err):
            """造假 `aiotieba.Client`:`search_global` 返回 `objs` 并挂 `err`。

            返回 (类, 调用记录) —— 记录用来断言"复核探测真的补了一次"
            以及"有结果时没有额外请求"。
            """
            calls: list[str] = []

            class _FakeClient:
                def __init__(self, bduss="", proxy=False):
                    self.bduss = bduss
                    self.proxy = proxy

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def search_global(self, keyword, pn=1, rn=20, **kw):
                    calls.append(keyword)
                    r = _FakeSearchRes(list(objs))
                    r.err = err
                    r.has_more = False
                    return r

            return _FakeClient, calls

        _orig_client_cls = aiotieba.Client
        try:
            # ① 限流现场:.err 非空 → vendor 读成 0 条 → 复核必须抛
            _C, calls = _mk_fake([], TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            aiotieba.Client = _C
            try:
                TiebaAdapter().search(["考研资料 网盘"], account=None)
                got = None
            except Exception as exc:  # noqa: BLE001
                got = exc
            check("贴吧采集中限流(.err)→ 抛 TiebaSearchError(不再静默返回 0 条)",
                  isinstance(got, TiebaSearchError), repr(got)[:80])
            check("抛出的错误带真实原因(服务端原文,不是空消息)",
                  "频率过快" in str(got), str(got)[:80])
            check("复核探测真的补了一次(vendor 空结果之后)",
                  len(calls) == 2, f"search_global 共 {len(calls)} 次")

            # ② 合法空结果:无 .err → 返回 [],不误伤
            _C2, _calls2 = _mk_fake([], None)
            aiotieba.Client = _C2
            rows2 = TiebaAdapter().search(["不存在的词 xyz"], account=None)
            check("真空结果(无 .err)→ 返回 [] 不抛(合法答案不误伤)",
                  rows2 == [], str(rows2)[:60])

            # ③ 有结果 → 不触发复核(不打额外请求)
            _C3, calls3 = _mk_fake([_FakeThread()], None)
            aiotieba.Client = _C3
            rows3 = TiebaAdapter().search(["考研资料 网盘"], account=None)
            check("有结果时不触发复核探测(不放大请求量)",
                  len(calls3) == 1 and len(rows3) == 1,
                  f"search_global {len(calls3)} 次 / {len(rows3)} 条")

            # ④ harvester 纪律 1:硬失败必须抛,不能 0 条落库冒充没人发资源
            _C4, _calls4 = _mk_fake(
                [], TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            aiotieba.Client = _C4
            try:
                harvest(db, "tieba", ["考研资料 网盘"], "", limit=5)
                got4 = None
            except Exception as exc:  # noqa: BLE001
                got4 = exc
            check("harvester 收到硬失败就抛(不吞成 0 条落库)",
                  isinstance(got4, TiebaSearchError), repr(got4)[:80])

            # ⑤ 逐词循环(2026-10-18 待办⑥):部分词被挡不再静默 ——
            #    kw1 有结果,kw2 零产出且复核被挡 → kw1 数据照常返回,
            #    kw2 记 WARNING(该词本轮无覆盖)。打桩按关键词分叉。
            def _mk_fake_by_kw(table: dict):
                """按关键词分叉的假 Client:`table = {词: (objs, err 或 异常类)}`。

                err 位置放异常**类** = 让 search_global 直接抛(复现硬失败),
                放异常**实例** = 挂 `.err`(复现 handle_exception 吞异常契约)。
                """
                calls: list[str] = []

                class _FakeClient:
                    def __init__(self, bduss="", proxy=False):
                        self.bduss = bduss
                        self.proxy = proxy

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *a):
                        return False

                    async def search_global(self, keyword, pn=1, rn=20, **kw):
                        calls.append(keyword)
                        objs, err = table.get(keyword, ([], None))
                        if isinstance(err, type) and issubclass(err, Exception):
                            raise err("网络炸了")
                        r = _FakeSearchRes(list(objs))
                        r.err = err
                        r.has_more = False
                        return r

                return _FakeClient, calls

            import app.adapters.tieba as _tieba_mod

            _orig_gap = _tieba_mod._KW_GAP
            _tieba_mod._KW_GAP = 0.0            # 测试不真睡 2s
            try:
                _C5, calls5 = _mk_fake_by_kw({
                    "考研资料 网盘": ([_FakeThread()], None),
                    "不存在的词": ([], TiebaServerError(23, "频率过快")),
                })
                aiotieba.Client = _C5
                rows5 = TiebaAdapter().search(
                    ["考研资料 网盘", "不存在的词"], account=None)
                check("部分词被挡:好词数据照常返回(不整轮陪葬)",
                      len(rows5) == 1 and rows5[0]["keyword"] == "考研资料 网盘",
                      f"{len(rows5)} 条")
                check("部分词被挡:复核探测真的补了一次(kw2 的)",
                      len(calls5) == 3, f"search_global 共 {len(calls5)} 次:{calls5}")

                # ⑥ 单词硬失败(网络/依赖)→ 中止剩余词(rate_limited 禁重试),
                #    已采到的照常返回;没试过的词不探测(反风控)
                _C6, calls6 = _mk_fake_by_kw({
                    "考研资料 网盘": ([_FakeThread()], None),
                    "中途炸裂": ([], RuntimeError),
                    "不会再试": ([_FakeThread("999")], None),
                })
                aiotieba.Client = _C6
                rows6 = TiebaAdapter().search(
                    ["考研资料 网盘", "中途炸裂", "不会再试"], account=None)
                check("硬失败后中止剩余词(不锤平台)",
                      len(calls6) == 2 and "不会再试" not in calls6,
                      f"calls={calls6}")
                check("硬失败时已采数据不丢",
                      len(rows6) == 1 and rows6[0]["keyword"] == "考研资料 网盘",
                      f"{len(rows6)} 条")

                # ⑥b 单关键词硬失败且零数据:原样上抛真实原因,
                #     不补探测锤第二遍(calls 只有 1 次)
                #     ⚠️ 关键词别带空格:适配器会 strip,分叉表按 strip 后的键查
                _C6b, calls6b = _mk_fake_by_kw({"solo炸裂": ([], RuntimeError)})
                aiotieba.Client = _C6b
                try:
                    TiebaAdapter().search(["solo炸裂"], account=None)
                    got6b = None
                except Exception as exc:  # noqa: BLE001
                    got6b = exc
                check("单关键词硬失败 → 原样上抛(不补探测锤第二遍)",
                      isinstance(got6b, TiebaSearchError)
                      and "网络炸了" in str(got6b) and len(calls6b) == 1,
                      f"calls={calls6b} err={repr(got6b)[:60]}")

                # ⑦ 跨词去重:同一个 tid 被两个词都搜到 → 只落一行
                _C7, _calls7 = _mk_fake_by_kw({
                    "考研资料 网盘": ([_FakeThread("123456789")], None),
                    "考研资料 分享": ([_FakeThread("123456789")], None),
                })
                aiotieba.Client = _C7
                rows7 = TiebaAdapter().search(
                    ["考研资料 网盘", "考研资料 分享"], account=None)
                check("跨词去重(同一 tid 两词命中只落一行)",
                      len(rows7) == 1, f"{len(rows7)} 条")

                # ⑧ 全零但合法(无 .err):复核不误伤,静默返回空
                _C8, calls8 = _mk_fake_by_kw({
                    "词甲": ([], None), "词乙": ([], None),
                })
                aiotieba.Client = _C8
                rows8 = TiebaAdapter().search(["词甲", "词乙"], account=None)
                check("全零且无 .err → 返回 [] 不抛(合法答案)",
                      rows8 == [], str(rows8)[:60])
                check("全零复核只探一次(第一个尝试过的词)",
                      len(calls8) == 3, f"calls={calls8}")

                # ⑨ 词间间隔带抖动(2026-10-23 夜审第 3 轮):固定 sleep 是
                #    机器特征(与退避重试/cron jitter 同一纪律)。桩打在真实
                #    调用点上:换掉适配器模块里的 time,记录每次 sleep 秒数。
                class _RecTime:
                    """假 time 模块:只记 sleep,不真睡。"""

                    def __init__(self):
                        self.slept: list[float] = []

                    def sleep(self, sec):
                        self.slept.append(sec)

                    def time(self):
                        return 0.0

                _rt = _RecTime()
                _orig_time_mod = _tieba_mod.time
                _tieba_mod._KW_GAP = 0.001          # 基值压到毫秒级,不拖测试
                _tieba_mod.time = _rt
                try:
                    _C9, _calls9 = _mk_fake_by_kw({
                        "抖动词甲": ([_FakeThread()], None),
                        "抖动词乙": ([_FakeThread()], None),
                        "抖动词丙": ([_FakeThread()], None),
                        "抖动词丁": ([_FakeThread()], None),
                    })
                    aiotieba.Client = _C9
                    TiebaAdapter().search(
                        ["抖动词甲", "抖动词乙", "抖动词丙", "抖动词丁"],
                        account=None)
                finally:
                    _tieba_mod.time = _orig_time_mod
                    _tieba_mod._KW_GAP = _orig_gap
                _gaps = _rt.slept
                check("词间间隔仍然存在(4 词睡 3 次,礼貌间隔没被删)",
                      len(_gaps) == 3, f"{_gaps}")
                check("词间间隔带抖动(不再准点一个值 —— 固定间隔是机器特征)",
                      len(set(_gaps)) > 1, f"{_gaps}")
                check("抖动不放宽礼貌幅度(都落在 0.8~1.2 倍基值内)",
                      all(0.001 * 0.8 - 1e-12 <= g <= 0.001 * 1.2 + 1e-12
                          for g in _gaps), f"{_gaps}")
            finally:
                _tieba_mod._KW_GAP = _orig_gap
        finally:
            aiotieba.Client = _orig_client_cls

    print("\n=== 23. 知乎/微博 page 翻页(2026-10-17 白天工单)===")
    with get_session_factory()() as db:
        import app.infra.http as _http2
        from app.adapters.base import WarmAction, get_adapter
        from app.db.models import SourcePost
        from app.infra.credentials import set_credential
        from app.services.matrix import register as _reg2
        from app.services.warmer import pick_actions
        from config.settings import get_settings

        class _Resp:
            def __init__(self, payload=None, status=200):
                self.status_code = status
                self._p = payload or {}

            def json(self):
                return self._p

        class _Jar(dict):
            def set(self, k, v, **kw):
                self[k] = v

        class _Sess:
            """假会话:记录每次调用(url/params),不发真请求。

            ★ `_router`(URL 子串 → (状态码, JSON))给 probe 类测试造
            404/403/结构异常现场;空路由时保持默认 200(老测试不受影响)。
            """

            def __init__(self, impersonate=None, **kw):
                self.impersonate = impersonate
                self.headers: dict = {}
                self.proxies: dict = {}
                self.cookies = _Jar()
                self.last: dict = {}
                self.calls: list = []
                _sess.append(self)

            def get(self, url, **kw):
                call = {"url": url, **kw}
                self.last = dict(call)
                self.calls.append(call)
                for pat, (code, payload) in _router.items():
                    if pat in url:
                        return _Resp(payload, code)
                return _Resp({"ok": 1, "data": []})

            def post(self, url, **kw):
                call = {"url": url, **kw}
                self.last = dict(call)
                self.calls.append(call)
                return _Resp({"ok": 1})

            def close(self):
                pass

        _sess: list = []
        _router: dict = {}

        class _Cffi:
            @staticmethod
            def Session(**kw):
                return _Sess(**kw)

        _orig_cffi = _http2.CFFI
        _http2.CFFI = _Cffi
        _http2.reset_sessions()
        zh = wb = None        # finally 里要删:先置 None 防建号失败时 NameError 掩蔽
        try:
            zh = _reg2(db, "zhihu", f"smoke-zh-{uuid.uuid4().hex[:6]}",
                       domain="考研资料")
            wb = _reg2(db, "weibo", f"smoke-wb2-{uuid.uuid4().hex[:6]}",
                       domain="影视资源")
            set_credential(db, zh.id, "cookie", "z_c0=fake-cookie")
            set_credential(db, wb.id, "sub", "SUB=_2A_fake; XSRF-TOKEN=abc123")
            zh_ad, wb_ad = get_adapter("zhihu"), get_adapter("weibo")

            # --- 知乎:翻回答评论第 2-3 页(协议 GET,无需 x-zse 签名)---
            _http2.reset_sessions()
            ok_zh = zh_ad.warm(zh, WarmAction(kind="page", target="123456"))
            s_zh = _sess[-1].last
            p_zh = s_zh.get("params") or {}
            check("知乎 page → 请求回答评论第 2-3 页(offset 20/40)",
                  ok_zh is True
                  and "/api/v4/answers/123456/comments" in s_zh.get("url", "")
                  and p_zh.get("offset") in (20, 40) and p_zh.get("limit") == 20,
                  f"offset={p_zh.get('offset')} limit={p_zh.get('limit')}")

            # --- 微博:翻那条微博的评论第 2-3 页 ---
            _http2.reset_sessions()
            ok_wb = wb_ad.warm(wb, WarmAction(kind="page", target="4900000000000001"))
            s_wb = _sess[-1].last
            p_wb = s_wb.get("params") or {}
            check("微博 page → 请求评论第 2-3 页(id=mid,page=2/3)",
                  ok_wb is True
                  and s_wb.get("url", "").endswith("/api/comments/show")
                  and p_wb.get("id") == "4900000000000001"
                  and p_wb.get("page") in (2, 3),
                  f"id={p_wb.get('id')} page={p_wb.get('page')}")

            # --- 知乎 search:复用 vendor search_v3(打桩,不联网)---
            from vendor import zhihu_search as _zh_mod

            _orig_zh = _zh_mod.search
            _calls: list = []

            def _fake_zh(keywords, cookie="", limit=20, gap=2.0, ua="", proxies=None):
                _calls.append({"kw": keywords, "cookie": cookie, "limit": limit,
                               "ua": ua})
                return [{"platform": "zhihu", "url": "https://x/answer/1"}]

            _zh_mod.search = _fake_zh
            try:
                ok_s = zh_ad.warm(zh, WarmAction(kind="search", payload="考研资料"))
            finally:
                _zh_mod.search = _orig_zh
            _zh_call = _calls[-1] if _calls else {}
            check("知乎 search → 调 vendor search_v3(关键词/cookie/limit=10)",
                  ok_s is True and _zh_call.get("kw") == ["考研资料"]
                  and _zh_call.get("cookie") == "z_c0=fake-cookie"
                  and _zh_call.get("limit") == 10,
                  f"kw={_zh_call.get('kw')} limit={_zh_call.get('limit')}")

            _zh_mod.search = lambda *a, **k: []
            try:
                ok_s0 = zh_ad.warm(zh, WarmAction(kind="search", payload="无结果词"))
            finally:
                _zh_mod.search = _orig_zh
            check("知乎 search 搜不到内容 → 判失败(与贴吧 bool(结果) 同一口径)",
                  ok_s0 is False)

            _zh_mod.search = _fake_zh
            try:
                _calls.clear()
                ok_sk = zh_ad.warm(zh, WarmAction(kind="search", payload=""))
            finally:
                _zh_mod.search = _orig_zh
            check("知乎 search 缺关键词 → 跳过且不调 vendor",
                  ok_sk is False and not _calls)
            check("知乎 catalog 列 search(分支补上了才写回 catalog)",
                  "search" in zh_ad.warm_catalog())

            # --- 知乎 like:投票打 answers/{id}/voters(2026-10-22 夜审第 5 轮)---
            # ★ 同文件另外三个端点(probe 的 voters GET、_page 的 comments、
            #   _comment_url 的 comments)全都带 `answers/` 资源前缀 —— 以前
            #   _like 是 `api/v4/{target}/voters`,裸 id 缺前缀必 404,
            #   "协议可做"实为"排出来必失败"(第 7 轮构型)。GET 同形端点已
            #   真号校准(probe),投票 POST 与它同一个 URL。判据锚**真实链路
            #   产出**(假会话抓到的 URL),不手写形状(第 ⑲ 条)。
            _http2.reset_sessions()
            ok_like = zh_ad.warm(zh, WarmAction(kind="like", target="123456"))
            _s_like = _sess[-1].last if _sess else {}
            check("★ 知乎点赞打 api/v4/answers/{id}/voters(缺 answers/ 前缀必 404)",
                  ok_like is True
                  and _s_like.get("url", "").endswith(
                      "/api/v4/answers/123456/voters"),
                  _s_like.get("url", ""))

            # --- 知乎 probe:存活 + 点赞/评论数(2026-10-18 白天工单)---
            # 指标源=两个公开 GET(`voters`/`comments`,limit=1 只拿
            # paging.totals,均已匿名实证),**同时充当存活探测**:
            # 404「资源不存在」= 删帖;403(风控/限流)/结构异常 → probe_failed
            # (不判死不判活);URL 末段不是回答 id → 同贴吧口径不指标。
            # ★ datetime/timedelta 用主函数级绑定(group 11 局部导入,
            #   见该处踩坑记录):这里再 import 一份就是新的 redefinition 告警。
            from app.db.models import PostMetric
            from app.db.models import PublishedPost as _PP
            from app.services.survival import check_post as _check_post

            _url_zh = "https://www.zhihu.com/question/123/answer/456789"

            def _probe_with(router_map, url=_url_zh):
                _router.clear()
                _router.update(router_map)
                _http2.reset_sessions()
                _sess.clear()
                return zh_ad.probe(url, cookie="z_c0=fake", account=zh)

            def _new_calls():
                return [c for s in _sess for c in s.calls]

            _a, _r, _m = _probe_with({
                "/voters": (200, {"paging": {"totals": 321, "data": []}}),
                "/comments": (200, {"paging": {"totals": 7, "data": []}}),
            })
            _cs = _new_calls()
            check("知乎 probe 活帖 → alive 且带回点赞/评论数(查值)",
                  _a is True and _r == ""
                  and _m == {"likes": 321, "replies": 7},
                  f"{_a}/{_r}/{_m}")
            check("知乎 probe 两个指标请求都是 limit=1(只拿 totals 不拉正文)",
                  len(_cs) == 2
                  and all(c.get("params", {}).get("limit") == 1 for c in _cs)
                  and any("/voters" in c["url"] for c in _cs)
                  and any("/comments" in c["url"] for c in _cs),
                  str([(c["url"].rsplit("/", 1)[-1], c.get("params")) for c in _cs]))
            check("知乎 probe 不放 views 键(平台不公开浏览量,不拿 0 装采集)",
                  "views" not in (_m or {}), str(_m))

            # 删帖: voters 404 就够,不再补第二刀(省一次请求)
            _a, _r, _m = _probe_with({"/voters": (404, {"error": "资源不存在"})})
            _cs = _new_calls()
            check("知乎 probe 删帖 → deleted 且不带指标(404 即删帖签名)",
                  _a is False and _r == "deleted" and _m is None
                  and len(_cs) == 1 and not any("/comments" in c["url"] for c in _cs),
                  f"{_a}/{_r}/{_m} calls={len(_cs)}")

            # 限流/风控 403:未知,不判死不判活(吞成活着就是假绿)
            _a, _r, _m = _probe_with({"/voters": (403, {"error": "unhuman"})})
            check("知乎 probe 403 风控 → probe_failed(不判死不判活)",
                  _a is True and _r == "probe_failed" and _m is None,
                  f"{_a}/{_r}/{_m}")

            # 200 但结构不对(paging.totals 没了):宁可不指标,不当存活信号
            _a, _r, _m = _probe_with({"/voters": (200, {"data": []}),
                                      "/comments": (200, {"data": []})})
            check("知乎 probe 结构异常(无 totals)→ probe_failed 不装懂",
                  _a is True and _r == "probe_failed" and _m is None,
                  f"{_a}/{_r}/{_m}")

            # URL 认不出回答 id:同贴吧口径,不指标、零请求。
            # ★ 两个 case 都要锁:①专栏页 `/p/{纯数字}`(末段是数字但路径不对,
            #   早期版本拿它打 answers API 会 404 → 活着的专栏文被误判删帖)
            #   ②末段非数字(话题页等)。
            _router.clear()
            _http2.reset_sessions()
            _sess.clear()
            _a1, _r1, _m1 = zh_ad.probe("https://zhuanlan.zhihu.com/p/123456",
                                        cookie="z_c0=fake", account=zh)
            _a2, _r2, _m2 = zh_ad.probe("https://www.zhihu.com/topic/19552619",
                                        cookie="z_c0=fake", account=zh)
            check("知乎 probe 认不出回答 id → 不指标且零请求(专栏页不误判删帖)",
                  _a1 is True and _r1 == "" and _m1 is None
                  and _a2 is True and _r2 == "" and _m2 is None
                  and not _sess,
                  f"{_a1}/{_r1}/{_m1} | {_a2}/{_r2}/{_m2}")

            # check_alive 两元组契约:委托 probe,不复制第二份存活逻辑
            _router.clear()
            _router.update({"/voters": (200, {"paging": {"totals": 1}}),
                            "/comments": (200, {"paging": {"totals": 1}})})
            _http2.reset_sessions()
            _sess.clear()
            _ca_alive, _ca_reason = zh_ad.check_alive(_url_zh,
                                                      cookie="z_c0=fake",
                                                      account=zh)
            check("知乎 check_alive 两元组契约不变(委托 probe 单一实现)",
                  _ca_alive is True and _ca_reason == "",
                  f"{_ca_alive}/{_ca_reason}")

            # --- 存活层:知乎帖子落快照查值 ---
            _router.clear()
            _router.update({
                "/voters": (200, {"paging": {"totals": 321}}),
                "/comments": (200, {"paging": {"totals": 7}}),
            })
            _http2.reset_sessions()
            _sess.clear()
            _zp = _PP(account_id=zh.id, platform="zhihu", url=_url_zh,
                      tid="456789", alive=True,
                      published_at=datetime.now() - timedelta(hours=48))
            db.add(_zp)
            db.commit()
            _z_alive, _z_reason = _check_post(db, _zp)
            _zm = db.query(PostMetric).filter_by(post_id=_zp.id).all()
            check("知乎活帖巡检 → 落一条快照且查值(likes/replies)",
                  _z_alive is True and _z_reason == "" and len(_zm) == 1
                  and _zm[0].likes == 321 and _zm[0].replies == 7,
                  f"{_z_alive}/{_z_reason} rows={len(_zm)}")
            check("知乎快照 views=0 是'平台不公开'口径(schema NOT NULL)",
                  len(_zm) == 1 and _zm[0].views == 0, str(_zm[0].views if _zm else None))

            _router.clear()
            _router.update({"/voters": (404, {"error": "资源不存在"})})
            _http2.reset_sessions()
            _sess.clear()
            _zd = _PP(account_id=zh.id, platform="zhihu", url=_url_zh,
                      tid="456790", alive=True,
                      published_at=datetime.now() - timedelta(hours=48))
            db.add(_zd)
            db.commit()
            _zd_alive, _zd_reason = _check_post(db, _zd)
            _zdm = db.query(PostMetric).filter_by(post_id=_zd.id).all()
            check("知乎死帖巡检 → 判 deleted 且不落快照(0 互动不是没互动)",
                  _zd_alive is False and _zd_reason == "deleted" and not _zdm,
                  f"{_zd_alive}/{_zd_reason} rows={len(_zdm)}")

            # --- 缺 tid:显式跳过,**不发请求**(参数口径不对比失败更糟)---
            _http2.reset_sessions()
            n0 = len(_sess)
            ok_zh_no = zh_ad.warm(zh, WarmAction(kind="page", target=""))
            ok_wb_no = wb_ad.warm(wb, WarmAction(kind="page", target=""))
            check("知乎/微博 page 缺 tid → 跳过且不发请求",
                  ok_zh_no is False and ok_wb_no is False and len(_sess) == n0,
                  f"新会话 {len(_sess) - n0} 个")

            # --- 动作池:两个平台都能排出 page 且必带 tid ---
            db.add(SourcePost(platform="zhihu",
                              origin_url="https://www.zhihu.com/question/1/answer/123456"))
            db.add(SourcePost(platform="weibo",
                              origin_url="https://m.weibo.cn/detail/4900000000000001"))
            # ★ 再种一条**专栏**(2026-10-22 夜审第 5 轮):知乎 like 与 page
            #   共用 `/answer/` 收窄池 —— 回答和专栏 id 都是 19 位数字,
            #   裸 id 分不出类型(第 ㊱ 条),拿专栏 id 打 answers API 必 404。
            #   没有这条"错误形态候选",下面的断言就是恒绿。
            db.add(SourcePost(platform="zhihu",
                              origin_url="https://zhuanlan.zhihu.com/p/9876543210987654321"))
            db.commit()
            # like 的 warm_level 门是 40(GATE):不开够高它一次都排不出来
            zh.warm_level = 40
            wb.warm_level = 40
            db.add(zh)
            db.add(wb)
            db.commit()
            for _pf, _acc_p in (("zhihu", zh), ("weibo", wb)):
                _seen = _bad = 0
                _s_seen = _s_bad = 0
                _like_tids: list[str] = []
                for _s in range(200):
                    random.seed(_s)
                    for _a in pick_actions(db, _acc_p, get_settings()):
                        if _a.kind == "page":
                            _seen += 1
                            if not _a.target:
                                _bad += 1
                        if _a.kind == "search":
                            _s_seen += 1
                            if not _a.payload:
                                _s_bad += 1
                        if _a.kind == "like":
                            _like_tids.append(_a.target)
                check(f"{_pf} 动作池能排出 page 且带 tid",
                      _seen > 0 and _bad == 0,
                      f"200 次采样出现 {_seen} 次/缺 tid {_bad}")
                if _pf == "zhihu":
                    check("zhihu 动作池能排出 search 且带关键词",
                          _s_seen > 0 and _s_bad == 0,
                          f"200 次采样出现 {_s_seen} 次/缺关键词 {_s_bad}")
                    # ★ like 的 target 必须来自**回答**池(2026-10-22 第 5 轮):
                    #   通用池里混着专栏 id,喂进 answers/{id}/voters 必 404
                    #   = 每轮白丢一个动作,还把失败率搅浑(第 7 轮构型)。
                    check("★ 知乎 like 的 target 只来自回答池(专栏 id 混进来必 404)",
                          bool(_like_tids)
                          and all(t == "123456" for t in _like_tids),
                          f"{len(_like_tids)} 个 like,"
                          f"靶标={sorted(set(_like_tids))}")
                    # 摘 follow 的连带锁:catalog 不列 ⇒ 一个都不排
                    check("★ 知乎 catalog 不列 follow(目标形状不可知,摘除)",
                          "follow" not in zh_ad.warm_catalog())
                else:
                    # 对照:微博没有 PAGE_TARGET_PATH,like 走通用 tid 池
                    # (page_tids 就是 tids)—— 第 5 轮的收窄不许误伤别的平台
                    check("对照:微博 like 照常排且 target 是微博 mid"
                          "(收窄只对知乎生效)",
                          bool(_like_tids)
                          and all(t == "4900000000000001"
                                  for t in _like_tids),
                          f"{len(_like_tids)} 个 like,"
                          f"靶标={sorted(set(_like_tids))}")
                    # ★ 微博 follow 同款摘除(2026-10-22 夜审第 6 轮):uid 在
                    #   数据模型里没有来源(采集行只有 mid),target 还恒空 ——
                    #   与知乎 follow 同一个根因(第 ⑨ 条:跨路径一起修)。
                    check("★ 微博 catalog 不列 follow(uid 无来源,同款摘除)",
                          "follow" not in wb_ad.warm_catalog())
        finally:
            _http2.CFFI = _orig_cffi
            _http2.reset_sessions()
            # ★ 用完即清(2026-10-22 夜审第 4 轮):zh/wb 带假 cookie,
            #   后面 25/26 组还要按平台查号,池子留着它们说不清。
            _drop_account(db, zh, wb)

    print("\n=== 24. 效果快照 PostMetric(M1 数据回流:探活顺带取指标)===")
    with get_session_factory()() as db:
        # 2026-10-17 白天工单:PostMetric 从"整表死代码"接上真链路 ——
        # 巡检探活那一次请求顺带取指标(贴吧 Posts.thread 已实证回传),
        # feedback 判据升级为"alive and (无快照 or 有互动)"(第 11 组锁判据)。
        # 本组锁:① probe 三元组契约与查值 ② 失败路径不带指标
        # ③ 未接指标的平台不装懂 ④ 存活层落快照查值 ⑤ 探活失败不落快照。
        import app.infra.http as _http4
        from aiotieba.exception import TiebaServerError

        from app.adapters.base import get_adapter
        from app.adapters.tieba import TiebaAdapter
        from app.db.models import Account, PostMetric, PublishedPost
        from app.services.survival import check_post

        acc = db.query(Account).first()

        class _FakeThread:
            """假 Posts.thread:复刻真实响应的指标字段(2026-10-17 实证回传)。"""

            def __init__(self, view, reply, agree):
                self.view_num = view
                self.reply_num = reply
                self.agree = agree

        class _MetricPosts(list):
            """假 get_posts 返回值:可迭代 + 可挂 .err / .thread(同 aiotieba)。"""

            def __init__(self, items, thread=None, err=None):
                super().__init__(items)
                self.thread = thread
                self.err = err

        class _MetricClient:
            """假 Client:get_posts 回带 thread 指标;记录调用次数。"""

            def __init__(self, thread=None, err=None, empty=False):
                self.thread = thread
                self.err = err
                self.empty = empty
                self.calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get_posts(self, tid, pn=1, with_comments=True):
                self.calls += 1
                if self.empty:
                    return _MetricPosts([], thread=None, err=None)
                return _MetricPosts(["post"], thread=self.thread, err=self.err)

        _orig_client = TiebaAdapter._client
        try:
            # ① 活帖:一次请求拿全存活 + 指标(查值,不是查"调没调")
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _MetricClient(
                thread=_FakeThread(1234, 5, 2))
            alive, reason, metrics = TiebaAdapter().probe(
                "https://tieba.baidu.com/p/777001", account=None)
            check("贴吧 probe 一次拿全:存活 + 指标(查值)",
                  alive is True and reason == ""
                  and metrics == {"views": 1234, "replies": 5, "likes": 2},
                  f"{alive}/{reason}/{metrics}")

            # ② 死帖:不带指标(thread 信息没了,"0 互动"不是没互动的真信号)
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _MetricClient(
                empty=True)
            alive, reason, metrics = TiebaAdapter().probe(
                "https://tieba.baidu.com/p/777002", account=None)
            check("死帖 probe → deleted 且不带指标",
                  alive is False and reason == "deleted" and metrics is None,
                  f"{alive}/{reason}/{metrics}")

            # ③ 限流:probe_failed,指标也没有(探测失败 ≠ 没数据)
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _MetricClient(
                thread=_FakeThread(9, 9, 9),
                err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            alive, reason, metrics = TiebaAdapter().probe(
                "https://tieba.baidu.com/p/777003", account=None)
            check("限流 probe → probe_failed 且 metrics=None",
                  alive is True and reason == "probe_failed" and metrics is None,
                  f"{alive}/{reason}/{metrics}")

            # ④ check_alive 两元组契约不变(委托 probe,不复制逻辑)
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _MetricClient(
                thread=_FakeThread(9, 9, 9))
            alive, reason = TiebaAdapter().check_alive(
                "https://tieba.baidu.com/p/777004", account=None)
            check("check_alive 两元组契约不变(委托 probe)",
                  alive is True and reason == "", f"{alive}/{reason}")
        finally:
            TiebaAdapter._client = _orig_client

        # ⑤ 未接指标的平台:默认 probe 包一层 check_alive,metrics=None ——
        #    不装懂(知乎 M6 / 微博 M7 再接;回流判据对"没快照"有退路)
        class _ProbeResp:
            status_code = 200
            text = "ok"

        _orig_rv4 = _http4.request_via
        _http4.request_via = lambda *a, **kw: _ProbeResp()
        try:
            for plat in ("zhihu", "weibo"):
                r = get_adapter(plat).probe("https://example.com/p/1",
                                            cookie="c", account=None)
                check(f"{plat} 默认 probe → 三元组且 metrics=None(未接不装懂)",
                      len(r) == 3 and r[2] is None, str(r))
        finally:
            _http4.request_via = _orig_rv4
            _http4.reset_sessions()

        # ⑥ 存活层:探活成功 + 有指标 → 落一条 PostMetric 快照(查值)
        post = PublishedPost(account_id=acc.id, platform="tieba",
                             url="https://tieba.baidu.com/p/777010",
                             tid="777010", alive=True,
                             published_at=datetime.now() - timedelta(hours=48))
        db.add(post)
        db.commit()
        _orig_client = TiebaAdapter._client
        try:
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _MetricClient(
                thread=_FakeThread(2000, 7, 3))
            alive, reason = check_post(db, post)
        finally:
            TiebaAdapter._client = _orig_client
        rows = db.query(PostMetric).filter(
            PostMetric.post_id == post.id).all()
        check("探活成功且有指标 → 落一条 PostMetric 快照", len(rows) == 1,
              f"{len(rows)} 行")
        check("快照查值(views/replies/likes/alive 全落,不是只落条数)",
              bool(rows) and rows[0].views == 2000 and rows[0].replies == 7
              and rows[0].likes == 3 and rows[0].alive is True,
              str((rows[0].views, rows[0].replies, rows[0].likes,
                   rows[0].alive) if rows else None))

        # ⑦ 未接指标的平台:不落快照(没有就没有,不造假)
        zpost = PublishedPost(account_id=acc.id, platform="zhihu",
                              url="https://www.zhihu.com/question/1/answer/2",
                              tid="2", alive=True,
                              published_at=datetime.now() - timedelta(hours=48))
        db.add(zpost)
        db.commit()
        _orig_rv4 = _http4.request_via
        _http4.request_via = lambda *a, **kw: _ProbeResp()
        try:
            check_post(db, zpost)
        finally:
            _http4.request_via = _orig_rv4
            _http4.reset_sessions()
        zrows = db.query(PostMetric).filter(
            PostMetric.post_id == zpost.id).all()
        check("未接指标的平台不落快照(没数据不造假)", zrows == [],
              f"{len(zrows)} 行")

        # ⑧ 探活失败:不落快照(probe_failed 不是"零互动"的信号)
        fpost = PublishedPost(account_id=acc.id, platform="tieba",
                              url="https://tieba.baidu.com/p/777011",
                              tid="777011", alive=True,
                              published_at=datetime.now() - timedelta(hours=48))
        db.add(fpost)
        db.commit()
        _orig_client = TiebaAdapter._client
        try:
            TiebaAdapter._client = lambda self, bduss, proxy_url="": _MetricClient(
                thread=_FakeThread(9, 9, 9),
                err=TiebaServerError(23, "您操作的频率过快,请稍后再试"))
            check_post(db, fpost)
        finally:
            TiebaAdapter._client = _orig_client
        frows = db.query(PostMetric).filter(
            PostMetric.post_id == fpost.id).all()
        check("探活失败不落快照(probe_failed 不是零互动)", frows == [],
              f"{len(frows)} 行")

    print("\n=== 25. 登录抓取 + 浏览器发布底座 + Web 控制台(账号到手那天的入口)===")
    # ★ 自己的会话(2026-10-23 夜审第 2 轮):以前整组跑在第 24 组
    #   with 退出后留下的**已关闭会话**上(Session.close 后仍能凑合用,
    #   所以一直没人发现)—— 说不清是哪组的会话,排查时第一件事就跑偏。
    with get_session_factory()() as db:
        # ★ 明天给账号后第一件事就是这两条路径:登录抓凭据、浏览器发帖。
        #   这里测的是**纯逻辑 + 契约一致性**(真浏览器要人登录,冒烟不碰)。
        import app.infra.browser as _brow2
        import tools.login_capture as _lc
        from app.adapters.tieba import TiebaAdapter as _TBA
        from app.adapters.weibo import WeiboAdapter as _WBA
        from app.adapters.zhihu import ZhihuAdapter as _ZHA
        from app.infra.credentials import set_credential as _set_cred
        from app.services.matrix import register as _reg

        # ① 库里的凭据 → 浏览器 cookie 的还原
        tb_ck = _brow2.cookies_for("tieba", "FAKE_BDUSS_VALUE")
        check("贴吧凭据(BDUSS **值**)还原成一条 .baidu.com cookie",
              len(tb_ck) == 1 and tb_ck[0]["name"] == "BDUSS"
              and tb_ck[0]["domain"] == ".baidu.com", str(tb_ck)[:80])
        wb_ck = _brow2.cookies_for("weibo", "SUB=abc; XSRF-TOKEN=xyz")
        check("整串 cookie 逐条还原,微博落在 **.weibo.cn**(m 站才发 XSRF-TOKEN)",
              len(wb_ck) == 2 and all(c["domain"] == ".weibo.cn" for c in wb_ck),
              str(wb_ck)[:80])
        check("空凭据 → 空 cookie 列表(不抛、不造假)",
              _brow2.cookies_for("weibo", "") == [])
        check("同名 cookie 后者覆盖前者(不留过期值)",
              _brow2.parse_cookie_str("a=1; a=2") == {"a": "2"})

        # ② 登录抓取:收域 / 取值 / 硬校验
        mixed = [{"name": "BDUSS", "value": "v", "domain": ".baidu.com"},
                 {"name": "_ga", "value": "third", "domain": ".google.com"}]
        check("只收本域 cookie(第三方 cookie 混进协议请求 = 自曝)",
              [c["name"] for c in _lc.filter_cookies("tieba", mixed)] == ["BDUSS"])
        check("贴吧取 BDUSS **值** 而非整串(aiotieba 吃值,传串静默失效)",
              _lc.extract_value("tieba", mixed) == "v")
        ok_wb, why_wb = _lc.validate("weibo", "SUB=abc")
        check("微博缺 XSRF-TOKEN **硬失败**并点名 m.weibo.cn"
              "(别让它拖到两天后发帖才炸)",
              (not ok_wb) and "m.weibo.cn" in why_wb, why_wb[:60])
        check("未知平台不静默通过(validate 必须否)",
              not _lc.validate("douyin", "x=1")[0])
        check("脱敏预览不留明文", "FAKE_BDUSS_VALUE" not in _lc.mask("FAKE_BDUSS_VALUE"))

        # ③ ★ 防漂移:登录工具写的 kind,必须是适配器**真的去读**的那个 kind。
        #    两处一旦漂移,症状是"库里有凭据,号却还是匿名" —— 最难查的那类。
        _login_accs: list = []
        for _pn, _ad, _getter, _val in (
                ("tieba", _TBA(), "_bduss", "FAKE_BDUSS"),
                ("zhihu", _ZHA(), "_cookie", "z_c0=fake"),
                ("weibo", _WBA(), "_cookie", "SUB=fake; XSRF-TOKEN=t")):
            _a2 = _reg(db, _pn, f"smoke-login-{_pn}-{uuid.uuid4().hex[:6]}",
                       "考研资料")
            _login_accs.append(_a2)
            _set_cred(db, _a2.id, _lc.PLATFORMS[_pn].kind, _val)
            _got = getattr(_ad, _getter)(_a2)
            check(f"{_pn}:登录工具存的 kind 就是适配器读的 kind(值取得回来)",
                  _got == _val, f"{_got[:18]}/{_lc.PLATFORMS[_pn].kind}")
        # ★ 用完即清(2026-10-22 夜审第 4 轮):三个平台各留一个带假凭据的号,
        #   后面 26 组起还有按平台查号的断言,池子说不清。
        _drop_account(db, *_login_accs)

        # ④ ★ Web 控制台:交付物写的是"本地 Web 控制台",以前只有 JSON API,
        #    浏览器打开 `/` 是 404 —— 人只能 curl 看。用 TestClient 真发一次
        #    请求(比"源码里有没有这行"强:路由挂没挂、文件在不在一次验完)。
        from fastapi.testclient import TestClient

        import app.platform as _pf

        _client = TestClient(_pf.create_app())
        try:
            _r = _client.get("/")
            check("控制台 `/` 返回页面(不是 404 —— 交付物是 Web 控制台)",
                  _r.status_code == 200 and "网盘资源矩阵系统" in _r.text,
                  f"HTTP {_r.status_code}")
            check("控制台页面真的引用了看板 API(不是空壳)",
                  "/api/dashboard" in _r.text and "/api/alerts" in _r.text)
            check("健康检查免鉴权(监控探活不能被口令挡在门外)",
                  _client.get("/api/health").status_code == 200)
        finally:
            _client.close()

    print("\n=== 26. 真号实证那一轮修的五个缺陷(2026-10-18)===")
    # 这一组是**知乎真号第一次真跑**踩出来的:全是"测试用假数据绿、
    # 真数据一跑就废"的那类缺陷,每条断言都锚在真号实证过的形状上。
    # ★ 2026-10-22:URL 归一规则已从 adapters.zhihu 下沉到 app/urls.py
    #   (db 迁移与采集侧共用同一份;以前 db 要反向 import 适配器)
    from app.adapters.zhihu import ZhihuAdapter
    from app.urls import zhihu_web_url

    # ① origin_url 归一:vendor 给的是 API 端点,不是网页地址
    check("知乎 article:API 端点 → 专栏网页 URL",
          zhihu_web_url("https://api.zhihu.com/articles/1916517486192484648")
          == "https://zhuanlan.zhihu.com/p/1916517486192484648",
          zhihu_web_url("https://api.zhihu.com/articles/1916517486192484648"))
    check("知乎 answer:API 端点 → 回答网页 URL(复数 answers 也要认)",
          zhihu_web_url("https://api.zhihu.com/answers/1926294005093738175")
          == "https://www.zhihu.com/answer/1926294005093738175",
          zhihu_web_url("https://api.zhihu.com/answers/1926294005093738175"))
    check("认不出的 URL 原样返回(不动没把握的东西)",
          zhihu_web_url("https://www.zhihu.com/question/1/answer/2")
          == "https://www.zhihu.com/question/1/answer/2")
    check("id 非数字不转(别拼出半截 URL)",
          zhihu_web_url("https://api.zhihu.com/articles/abc")
          == "https://api.zhihu.com/articles/abc")

    # ② 归一必须发生在**采集出口**,不是只在数据库里补
    import vendor.zhihu_search as _zhs

    _orig_zhs = _zhs.search
    _zhs.search = lambda *a, **k: [
        {"url": "https://api.zhihu.com/articles/111", "snippet": "s"}]
    try:
        _got = ZhihuAdapter().search(["考研资料"], cookie="z_c0=fake")
        check("采集出口就归一(不是等落库再补)",
              _got[0]["url"] == "https://zhuanlan.zhihu.com/p/111",
              _got[0]["url"])
    finally:
        _zhs.search = _orig_zhs

    # ③ probe 认 `answers`(复数)—— 修之前真号 14 条 **一条指标都取不到**
    import app.infra.http as _http_mod

    class _R:
        status_code = 200

        def json(self):
            return {"paging": {"totals": 7}}

    _orig_rv = _http_mod.request_via
    _http_mod.request_via = lambda *a, **k: _R()
    try:
        _a1, _r1, _m1 = ZhihuAdapter().probe(
            "https://api.zhihu.com/answers/1926294005093738175", cookie="z_c0=f")
        check("probe 认复数 answers → 真取到指标(修前恒 None)",
              _m1 is not None and _m1.get("replies") == 7, str(_m1))
        # 专栏页 /p/{数字} 末段也是数字,拿它打 answers API 会 404 → 误杀
        _a2, _r2, _m2 = ZhihuAdapter().probe(
            "https://zhuanlan.zhihu.com/p/1916517486192484648", cookie="z_c0=f")
        check("专栏页不误判删帖(活着、无指标)",
              _a2 and _r2 == "" and _m2 is None, f"{_a2}/{_r2!r}/{_m2}")
    finally:
        _http_mod.request_via = _orig_rv

    # ④ SourcePost.title 接线 / content 删除(纪律⑬:假配置只有接线或删除)
    from app.db.models import SourcePost as _SP
    from app.services.harvester import _row_title

    check("content 列已删(零写入点 + 与 snippet 重复,不留着冒充已实现)",
          "content" not in {c.name for c in _SP.__table__.columns},
          str(sorted(c.name for c in _SP.__table__.columns)))
    check("title 接线:平台给了就用平台的",
          _row_title({"title": "真标题"}, "摘要") == "真标题")
    check("title 接线:平台没给就从 snippet 截(两家 vendor 都是标题在前)",
          _row_title({}, "标题在前 正文在后") == "标题在前 正文在后"[:64])

    # ⑤ 目标位必须按平台过滤:贴吧的"吧"不许派给知乎账号
    from app.services.strategist import targets_by_platform

    from app.db.models import Target as _T26

    # ★ 不打数据库:`targets` 被 published_posts 外键引用,删不干净会炸;
    #   而这条断言考的是**分组函数本身**,用内存对象测就够(也更快)。
    _by_plat = targets_by_platform([
        _T26(platform="tieba", kind="forum", key="考研吧"),
        _T26(platform="zhihu", kind="topic", key="考研"),
        _T26(platform="tieba", kind="forum", key="资料吧")])
    check("目标位按平台分组(贴吧的吧不会落进知乎账号的候选里)",
          [t.key for t in _by_plat.get("zhihu", [])] == ["考研"]
          and sorted(t.key for t in _by_plat.get("tieba", []))
          == ["考研吧", "资料吧"],
          str({k: [t.key for t in v] for k, v in _by_plat.items()}))
    check("没有该平台目标位时 → 空(调用方落到 None,不拿别人的平台凑)",
          targets_by_platform([]) == {} and "weibo" not in _by_plat)

    # ⑥ 知乎发布:未实现分支不许 fall through,缺凭据/环境故障不罚账号
    _zh26b = ZhihuAdapter()
    _zh26 = type("_FakeAcc", (), {"platform": "zhihu", "id": 0})()
    try:
        _cred_mod.credential_of = lambda a, k: ""
        r26a = _zh26b.publish(_zh26, "标题", "正文")
        check("知乎发文章缺 cookie → 失败 + needs_human",
              (not r26a.ok) and r26a.needs_human, r26a.error[:60])
        _cred_mod.credential_of = lambda a, k: "z_c0=fake"
        r26b = _zh26b.publish(_zh26, "标题", "正文", target="某问题")
        check("知乎发**回答**未接 → 明确失败,不许当文章发",
              (not r26b.ok) and "未接" in r26b.error, r26b.error[:60])

        def _boom26(*a, **k):
            raise BrowserUnavailable("未安装 Playwright")

        _browser_mod.open_session = _boom26
        r26c = _zh26b.publish(_zh26, "标题", "正文")
        check("知乎浏览器通道不可用 → needs_human(环境问题不记账号头上)",
              (not r26c.ok) and r26c.needs_human
              and "浏览器通道不可用" in r26c.error, r26c.error[:60])
    finally:
        _cred_mod.credential_of = _orig_cred
        _browser_mod.open_session = _orig_open

    print("\n=== 27. 养号不许空转(2026-10-18 真号养号才发现)===")
    # ★ 这一组的由来:真号跑了第一轮养号,6 个动作里 5 个是 browse ——
    #   而知乎的 browse 当时**只打一行日志就 return True**,一个请求都不发。
    #   结果是 warm_level 照涨(0→2)、账号还从 unknown 变 healthy,但平台侧
    #   **看不到任何活跃行为**。涨到 40 分解锁发帖 = 零活跃度的新号直接发帖。
    from app.adapters.base import WarmAction
    from app.adapters.zhihu import ZhihuAdapter

    _zh27 = ZhihuAdapter()

    class _Acc27:
        platform = "zhihu"
        id = 0

    # ① 没给完整 URL → **必须失败**,不许"记个日志就算养过了"
    check("知乎 browse 缺完整 URL → False(不许空转冒充成功)",
          _zh27.warm(_Acc27(), WarmAction(kind="browse", target="123456")) is False)
    check("知乎 browse 拿到裸 id 也不许猜形状(猜错=404 会被读成成功)",
          _zh27.warm(_Acc27(), WarmAction(kind="browse", target="1915367856540980466",
                                          url="")) is False)

    # ② 通道不可用 → 也是 False(环境故障不能算养号成功)
    _orig_open27 = _browser_mod.open_session
    _cred_mod.credential_of = lambda a, k: "z_c0=fake"

    def _boom27(*a, **k):
        raise BrowserUnavailable("未安装 Playwright")

    _browser_mod.open_session = _boom27
    try:
        check("知乎 browse 通道不可用 → False(空转就是这么来的)",
              _zh27.warm(_Acc27(), WarmAction(
                  kind="browse", url="https://zhuanlan.zhihu.com/p/1")) is False)
    finally:
        _browser_mod.open_session = _orig_open27

    # ③ 通道可用 → **真的打开页面滚一滚**(不是记日志)
    class _Sess27:
        def __init__(self):
            self.reads: list[str] = []

        def read_page(self, url, scrolls=2, dwell=(1, 2), **kw):
            self.reads.append(url)
            return True

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    _s27 = _Sess27()
    _browser_mod.open_session = lambda *a, **k: _s27
    try:
        ok27 = _zh27.warm(_Acc27(), WarmAction(
            kind="browse", url="https://zhuanlan.zhihu.com/p/1915367856540980466"))
        check("知乎 browse 真走浏览器读页(不是记日志)",
              ok27 and _s27.reads == ["https://zhuanlan.zhihu.com/p/1915367856540980466"],
              str(_s27.reads)[:70])
    finally:
        _browser_mod.open_session = _orig_open27
        _cred_mod.credential_of = _orig_cred

    # ④ 素材池:browse 拿到的必须是**完整 URL**(裸 id 拼不出回答/专栏)
    #   ★ 场景自己造:冒烟库里没有知乎源帖,先插两条(一专栏一回答),
    #     不能指望前序采集的结果(依赖前序网络结果 = flaky,第 17 条)。
    #   ⚠️ 2026-10-21:第三条原来是当"脏形状"反例插的(19 位 id 拼 /answer/),
    #     实测证明那是**合法的雪花 id 回答**(200+正文)—— 判据错了,
    #     夹具跟着错。现在它当**正例**:长 id 也必须进 URL 池。
    from app.db.models import SourcePost as _SP27
    from app.services.warmer import pick_thread_ids, pick_thread_urls

    _db27 = get_session_factory()()
    _good_col27 = "https://zhuanlan.zhihu.com/p/1915367856540980466"
    _good_ans27 = "https://www.zhihu.com/answer/192629400"
    _long_ans27 = "https://www.zhihu.com/answer/2086212542125314845"   # 19 位雪花 id
    _sp27 = [
        _SP27(platform="zhihu", origin_url=_good_col27, title="专栏", snippet="s"),
        _SP27(platform="zhihu", origin_url=_good_ans27, title="回答", snippet="s"),
        _SP27(platform="zhihu", origin_url=_long_ans27, title="长id回答", snippet="s"),
    ]
    _db27.add_all(_sp27)
    _db27.commit()
    try:
        _u27 = pick_thread_urls(_db27, "zhihu")
        _i27 = pick_thread_ids(_db27, "zhihu")
    finally:
        # 用完即清(第 ⑭ 条):这几条抢的是"最近 N 条"名额,留着会替别组
        # 决定 browse 素材。
        for _r27 in _sp27:
            _db27.delete(_r27)
        _db27.commit()
        _db27.close()
    # ★ 不写死条数:冒烟库里可能有前面各组留下的源帖(写死数量 = 一加夹具
    #   就红,第 14 条教训)。判据是"我刚插的**必须**在里面 + 全部合规"。
    _mine27 = {_good_col27, _good_ans27, _long_ans27}
    check("browse 素材给完整 URL(回答/专栏形状不同,裸 id 拼不出来)",
          _mine27 <= set(_u27) and all(u.startswith("http") for u in _u27),
          str(_u27))
    check("browse 素材不拿 id 长度卡人(19 位雪花 id 回答也必须过闸)",
          _long_ans27 in _u27, str(_u27))
    check("协议接口那条路仍拿裸 id(get_posts 只吃 tid,两个字段各管一段)",
          {"1915367856540980466", "192629400", "2086212542125314845"} <= set(_i27)
          and all(t.isdigit() for t in _i27), str(_i27))

    print("\n=== 28. 带认证代理 + 浏览器(2026-10-19 真代理实测)===")
    # ★ 由来:#1 绑代理后养号 6 个 browse 全失败,#2 走本机全成功。
    #   三次取证:curl 走该代理 HTTPS 302 正常;chromium 走同一代理
    #   **HTTP 通、HTTPS 全超时**(CONNECT 的 Proxy-Authorization 不被接受);
    #   Playwright 对 socks5 更是直接拒绝带认证。
    #   ⇒ 解法:本机起免认证转发桥,认证由我们这侧补。
    import base64
    import socket as _sock
    import socketserver
    import threading
    import time as _tm

    from app.infra.browser import playwright_proxy

    _px = playwright_proxy(
        "http://gmvp1014hi1001:qHd_20261014@tx01.tianxingip.com:47890")
    check("Playwright 代理必须拆成 server/username/password 三字段",
          _px == {"server": "http://tx01.tianxingip.com:47890",
                  "username": "gmvp1014hi1001", "password": "qHd_20261014"},
          str(_px))
    check("密码里的 %40 要反解成 @(否则认证必失败)",
          playwright_proxy("http://u:p%40ss@1.2.3.4:1080").get("password") == "p@ss")
    check("免认证代理只给 server(多塞字段会被拒)",
          playwright_proxy("http://1.2.3.4:8080") == {"server": "http://1.2.3.4:8080"})

    # 用**假上游**验证桥真的把认证补上了(不依赖外网,最可靠)
    _seen: list[bytes] = []

    class _FakeUpstream(socketserver.BaseRequestHandler):
        def handle(self):
            head = b""
            while b"\r\n\r\n" not in head:
                c = self.request.recv(4096)
                if not c:
                    return
                head += c
            _seen.append(head)
            self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            try:
                d = self.request.recv(1024)
                if d:
                    self.request.sendall(d)
            except OSError:
                pass

    _up = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _FakeUpstream)
    _up.daemon_threads = True
    threading.Thread(target=_up.serve_forever, daemon=True).start()
    _up_port = _up.server_address[1]

    from app.infra.proxy_bridge import ProxyBridge

    try:
        with ProxyBridge(f"http://u1:p%40ss@127.0.0.1:{_up_port}") as _srv_url:
            check("桥给浏览器的是**本机免认证**地址",
                  _srv_url.startswith("http://127.0.0.1:"), _srv_url)
            _bp = int(_srv_url.rsplit(":", 1)[1])
            _c = _sock.create_connection(("127.0.0.1", _bp), timeout=10)
            _c.sendall(b"CONNECT example.com:443 HTTP/1.1\r\n"
                       b"Host: example.com:443\r\n\r\n")
            _resp = _c.recv(1024)
            _c.close()
            check("桥对 CONNECT 回 200 Connection Established",
                  b"200" in _resp.split(b"\r\n")[0], _resp[:40].decode("latin-1"))
            _tm.sleep(0.3)
            _head = (_seen[0] if _seen else b"").lower()
            check("上游真收到 Proxy-Authorization(认证由桥补,非浏览器)",
                  b"proxy-authorization: basic " in _head)
            _b64 = base64.b64encode(b"u1:p@ss").decode()
            check("补的认证是反解后的明文口令(%40 → @)",
                  _b64.encode() in (_seen[0] if _seen else b""), _b64)
    finally:
        _up.shutdown()
        _up.server_close()

    print("\n=== 29. 队列不许被\"配置缺失\"吃掉 + 写锁不许被整轮独占(2026-10-19)===")
    # ★ 由来:两个缺陷在真服上撞在一起。
    #   (1) 没配网盘 cookie 时 `_fail` 把链记成 `failed`,而 `failed`
    #       不参与 `pending` 选取 ⇒ 调度器每 30 分钟啃 10 条,几小时后
    #       队列被吃空;真填了 cookie 那一刻已经一条 pending 都没有了。
    #   (2) SQLite `database is locked`:养号 loop 里 `db.add(WarmLog(...))`
    #       之后要到轮末才 commit,中间每个动作开浏览器跑 18-40 秒 ——
    #       写锁被整轮独占几分钟,转存作业写心跳时直接撞锁,作业被
    #       APScheduler 记成异常(业务其实已经跑完了)。
    from sqlalchemy import func as _f29
    from sqlalchemy import select as _s29

    from app.db.models import PanLink as _PL29
    from app.services.pan_bridge import bridge_pending, cookie_ready
    from config.settings import Settings as _S29

    _empty = _S29(pan_baidu_cookie="", pan_quark_cookie="")
    check("无 cookie 时 cookie_ready 判否(百度)", not cookie_ready("baidu", _empty))
    check("无 cookie 时 cookie_ready 判否(夸克)", not cookie_ready("quark", _empty))
    check("配了 cookie 就判是",
          cookie_ready("baidu", _S29(pan_baidu_cookie="BDUSS=abc")))

    def _n_pending(db) -> int:
        return int(db.scalar(_s29(_f29.count()).select_from(_PL29)
                             .where(_PL29.status == "pending")) or 0)

    with get_session_factory()() as _db29:
        # 造两条 pending(形状与真实一致:百度分享链)
        for _i in range(2):
            _db29.add(_PL29(origin_url=f"https://pan.baidu.com/s/1smoke29{_i}",
                            kind="baidu", status="pending"))
        _db29.commit()
        _before = _n_pending(_db29)
        _r = bridge_pending(_db29, n=10, st=_empty)
        _after = _n_pending(_db29)
        check("无 cookie 时转存整轮跳过(total=0)", _r["total"] == 0, str(_r)[:80])
        check("跳过时带 skipped 说明(不是静默)",
              "cookie" in (_r.get("skipped") or ""), (_r.get("skipped") or "")[:40])
        check("★ 本轮**没有**把 pending 消耗成 failed", _before == _after,
              f"{_before} → {_after}")
        # 收尾:清掉夹具(第 14 条纪律:别让测试数据改变被测池子的组成)
        _db29.query(_PL29).filter(
            _PL29.origin_url.like("%1smoke29%")).delete(synchronize_session=False)
        _db29.commit()

    # (2) 逐条提交:WarmLog 写完应当**立刻**离开写事务。
    #     ★ 判据不看"有没有 commit 这句话"(静态看得到),看**并发能不能写**:
    #       另开一条连接去抢写锁,抢不到就是写锁还被占着。
    import sqlite3 as _sq

    _path29 = str(_SMOKE_DB)
    _other = _sq.connect(_path29, timeout=2.0)
    try:
        _other.execute("BEGIN IMMEDIATE")   # 拿写锁,拿不到就抛 locked
        _other.rollback()
        check("另一连接能立刻拿到写锁(写事务没被长时间独占)", True)
    except _sq.OperationalError as _e:
        check("另一连接能立刻拿到写锁(写事务没被长时间独占)", False, str(_e))
    finally:
        _other.close()

    # (3) `_flush_log` 之后**真的**出事务了 —— 用"别人能不能抢到写锁"验,
    #     而不是看代码里有没有那句 commit(静态断言等于没测)。
    from app.db.models import WarmLog as _WL29
    from app.services import warmer as _wm29

    _did_commit = False
    with get_session_factory()() as _db29c:
        _db29c.add(_WL29(account_id=1, action="smoke29", target="x", ok=True))
        _wm29._flush_log(_db29c, 1, "smoke29")
        _probe = _sq.connect(_path29, timeout=2.0)
        try:
            _probe.execute("BEGIN IMMEDIATE")
            _probe.rollback()
            _did_commit = True
        except _sq.OperationalError:
            _did_commit = False
        finally:
            _probe.close()
    check("`_flush_log` 之后别的连接能立刻拿写锁(日志已落盘且出事务)",
          _did_commit)

    # (4) `_beat` 撞锁不许外抛。打桩在**真实调用点**上(scheduler.get_session_factory),
    #     并断言它确实被等到重试,而不是"没抛异常就算过"。
    from app.services import scheduler as _sch29

    _calls = {"n": 0}
    _real_gsf = _sch29.get_session_factory

    class _Boom:
        def __call__(self):
            raise _sq.OperationalError("database is locked")

    def _flaky():
        _calls["n"] += 1
        return _Boom()

    _sch29.get_session_factory = _flaky          # type: ignore[assignment]
    try:
        _beat_raised = False
        try:
            _sch29._beat("smoke29")
        except Exception:  # noqa: BLE001
            _beat_raised = True
        check("`_beat` 撞锁不把作业带崩(不外抛)", not _beat_raised)
        check("`_beat` 撞锁会重试(不是一次就放弃)", _calls["n"] >= 2,
              f"调了 {_calls['n']} 次")
    finally:
        _sch29.get_session_factory = _real_gsf    # type: ignore[assignment]

    # 收尾:清夹具
    with get_session_factory()() as _db29d:
        _db29d.query(_WL29).filter(_WL29.action == "smoke29").delete(
            synchronize_session=False)
        _db29d.commit()

    # (5) 网盘 cookie 写 `.env` 的三条硬要求(2026-10-19:网盘通道接进
    #     login_capture)。最贵的一条是"别弄丢 SECRET_KEY" —— 丢了库里
    #     凭据全废,而且**症状是下次开库才炸**。
    import tempfile as _tf

    from tools.login_capture import write_env_cookie as _wec

    _tmpd = Path(_tf.mkdtemp())
    _envp = _tmpd / "t.env"
    _envp.write_text("# 注释\nSECRET_KEY=abc\nPAN_BAIDU_COOKIE=old\n# 尾\n",
                     encoding="utf-8")
    _bak = _wec("PAN_BAIDU_COOKIE", "BDUSS=xx#yy; STOKEN=zz", _envp)
    _txt = _envp.read_text(encoding="utf-8")
    check("写 .env 有备份(丢 SECRET_KEY = 库里凭据全废)", Path(_bak).exists())
    check("写 .env 只改目标行,注释与其它键原样", "# 注释" in _txt
          and "# 尾" in _txt and "SECRET_KEY=abc" in _txt)
    check("cookie 里的 `#` 不被当注释截断",
          "BDUSS=xx#yy; STOKEN=zz" in _txt)
    for _f in _tmpd.glob("*"):
        _f.unlink()
    _tmpd.rmdir()

    print("\n=== 30. 三盘互通资源库 + 转存前判重(2026-10-19)===")
    # ★ 由来:用户要求"先检索盘里有什么,再决定要不要转存"。
    #   转存不可撤销(占空间 + 一次平台侧暴露),所以判重必须发生在**转存之前**,
    #   依据是那条分享**里面装了什么**(只读 list_share_files)。
    #   三层:我建过链 → 复用;我盘有文件没链 → 不转存但不冒充可用;
    #         都没有 → 照旧转存。
    from app.db.models import PanFile as _PF30
    from app.db.models import PanLink as _PL30
    from app.services import pan_accounts as _pa30
    from app.services import pan_bridge as _pb30
    from app.services import pan_library as _lib30
    from vendor import baidupan_transfer as _bd30

    # (1) 字段归一:两个盘一个叫 server_filename/isdir,一个叫 file_name/dir。
    #     不归一 → 同一份资源在两个盘算不出同一个指纹 ⇒ "互通"是空话。
    _b = _lib30.normalize([{"server_filename": "考研数学.zip", "size": "1024",
                            "isdir": 0, "fs_id": 11}])
    _q = _lib30.normalize([{"file_name": "考研数学.zip", "size": 1024,
                            "dir": 0, "fid": "22"}])
    check("百度/夸克条目归一成同一形状", _b[0]["name"] == _q[0]["name"]
          and _b[0]["size"] == _q[0]["size"] == 1024, f"{_b[0]} / {_q[0]}")
    check("★ 同一份资源在两个盘算出同一个 resource_key(互通的锚点)",
          _lib30.resource_key(_b) == _lib30.resource_key(_q),
          _lib30.resource_key(_b))
    check("指纹与条目顺序无关",
          _lib30.resource_key([{"name": "a", "size": 1, "is_dir": False},
                               {"name": "b", "size": 2, "is_dir": False}])
          == _lib30.resource_key([{"name": "b", "size": 2, "is_dir": False},
                                  {"name": "a", "size": 1, "is_dir": False}]))

    _MAN = [{"name": "资料A.zip", "size": 100, "is_dir": False, "md5": "",
             "fs_id": "1", "path": "/x/资料A.zip"},
            {"name": "资料B.zip", "size": 200, "is_dir": False, "md5": "",
             "fs_id": "2", "path": "/x/资料B.zip"}]

    with get_session_factory()() as db30:
        # (2) 判重只比文件、不比目录;覆盖率按"命中/总数"
        db30.add(_PF30(kind="baidu", path="/x/资料A.zip", name="资料A.zip",
                       size=100, is_dir=False))
        db30.commit()
        cov = _lib30.already_have(db30, "baidu", _MAN)
        check("判重覆盖率 = 命中/总数(1/2 = 0.5)",
              abs(cov["ratio"] - 0.5) < 1e-6, str(cov))
        check("名字对但**大小不同**不算命中(同名不同版本是两份东西)",
              cov["matched"] == 1, str(cov["matched_names"]))

        # (3) 三层判重。打桩在**真实调用点**上(模块属性),
        #     并数"到底有没有真的去转存" —— 只断言状态是看不出省没省的
        _calls = {"transfer": 0}

        def _fake_transfer(url, st, pwd="", cookie=""):
            _calls["transfer"] += 1
            _calls.setdefault("pwds", []).append(pwd)
            return {"share_url": "https://pan.baidu.com/s/1OURS", "password": "8888"}

        _real_tr = _pb30._transfer_baidu
        _pb30._transfer_baidu = _fake_transfer          # type: ignore[assignment]
        _real_man = _lib30.share_manifest
        _real_qi30 = _bd30.quota_info
        # ★★ 2026-10-20 修:这一组原来 `bridge(db30, _p1)` **不传 settings**
        #    ⇒ 用真实 `.env`。而库里配了真百度 cookie ⇒ `quota_state` 会**真打**
        #    百度配额接口;实测盘是"SVIP 过期超额"状态 ⇒ 返回 blocked ⇒
        #   ③/④ 两条拿到 `quota_hold` 而不是 `done`,**一配 cookie 就红**
        #   (教训㉕:测试读真实 .env 必红,同第 17 条"依赖前序网络结果必 flaky")。
        #   修法=显式造 Settings + 把配额探针也打桩(判据测的是判重/转存行为,
        #   不是"今天盘满没满")。
        from config.settings import Settings as _St30

        _st30 = _St30(pan_baidu_cookie="smoke30", pan_quark_cookie="",
                      pan_dup_ratio=0.8, pan_retry_max=5, pan_space_recheck_h=24,
                      pan_verify_enabled=True, pan_verify_content=True,
                      pan_verify_ttl_h=6)
        _bd30.quota_info = lambda ck, timeout=30.0: {
            "ok": True, "total": 8 * 1024 ** 4, "used": 1024 ** 3, "left": 7 * 1024 ** 4,
            "expire": False, "blocked": False, "reason": ""}
        _pa30._QUOTA_CACHE.clear()

        try:
            # (3a) 我建过这条链 → 复用,不转存
            _key = _lib30.resource_key(_MAN)
            _lib30.remember_share(db30, "baidu", _key,
                                  "https://pan.baidu.com/s/1OLD", "1234", _MAN)
            _lib30.share_manifest = lambda k, u, s=None, **kw: {
                "ok": True, "entries": _MAN, "key": _key}   # type: ignore[assignment]
            _p1 = _PL30(origin_url="https://pan.baidu.com/s/1AAA", kind="baidu",
                        status="pending")
            db30.add(_p1)
            db30.commit()
            _r1 = _pb30.bridge(db30, _p1, _st30)
            check("① 我建过这条链 → status=reused", _r1["status"] == "reused",
                  str(_r1)[:80])
            check("① 复用来的链带我们自己的地址与提取码",
                  _p1.our_url.endswith("1OLD") and _p1.pwd == "1234",
                  f"{_p1.our_url} / {_p1.pwd}")
            check("★ ① 复用**没有**真的去转存", _calls["transfer"] == 0,
                  f"转了 {_calls['transfer']} 次")
            check("① 复用来的链算可用链(link_ready)",
                  _pb30.link_ready(_p1))

            # (3b) 我盘有文件、但没有链 → 不转存,也不许冒充可用
            _MAN2 = [{"name": "资料A.zip", "size": 100, "is_dir": False,
                      "md5": "", "fs_id": "1", "path": "/x/资料A.zip"}]
            _lib30.share_manifest = lambda k, u, s=None, **kw: {
                "ok": True, "entries": _MAN2,
                "key": _lib30.resource_key(_MAN2)}   # type: ignore[assignment]
            _p2 = _PL30(origin_url="https://pan.baidu.com/s/1BBB", kind="baidu",
                        status="pending")
            db30.add(_p2)
            db30.commit()
            _r2 = _pb30.bridge(db30, _p2, _st30)
            check("② 我盘已有全覆盖 → status=duplicate",
                  _r2["status"] == "duplicate", str(_r2)[:80])
            check("★ ② 已有全覆盖也**没有**真的去转存",
                  _calls["transfer"] == 0, f"转了 {_calls['transfer']} 次")
            check("★ ② 但有文件≠有链:不许算可用链(否则发不出去还显示正常)",
                  not _pb30.link_ready(_p2), f"status={_p2.status}")

            # (3c) 全新资源(我盘没有、也没建过链)→ 照旧转存,并**自动登记**
            _MAN3 = [{"name": "资料C.zip", "size": 300, "is_dir": False,
                      "md5": "", "fs_id": "3", "path": "/x/资料C.zip"}]
            _lib30.share_manifest = lambda k, u, s=None, **kw: {
                "ok": True, "entries": _MAN3,
                "key": _lib30.resource_key(_MAN3)}   # type: ignore[assignment]
            _p3 = _PL30(origin_url="https://pan.baidu.com/s/1CCC", kind="baidu",
                        status="pending", src_pwd="ab12")
            db30.add(_p3)
            db30.commit()
            _r3 = _pb30.bridge(db30, _p3, _st30)
            check("③ 全新资源 → 真的去转存了",
                  _r3["status"] == "done" and _calls["transfer"] == 1,
                  f"{_r3['status']} / 转了 {_calls['transfer']} 次")
            check("★ 原分享的提取码真的传到了转存调用(不是空串)",
                  (_calls.get("pwds") or [""])[0] == "ab12",
                  str(_calls.get("pwds")))
            _hit = _lib30.find_share(db30, "baidu", _lib30.resource_key(_MAN3))
            check("③ 转存成功会自动登记分享链(下次同资源第一层就命中)",
                  bool(_hit) and _hit.share_url.endswith("1OURS"),
                  str(_hit.share_url if _hit else ""))

            # (3d) 清单读不到 → 不许判重,照旧转存(拿不到 ≠ 我没有);
            #      而且**不能**登记一个空指纹的链
            _lib30.share_manifest = lambda k, u, s=None, **kw: {
                "ok": False, "entries": [], "key": "", "reason": "需要提取码"}  # type: ignore[assignment]
            _p4 = _PL30(origin_url="https://pan.baidu.com/s/1DDD", kind="baidu",
                        status="pending")
            db30.add(_p4)
            db30.commit()
            _r4 = _pb30.bridge(db30, _p4, _st30)
            check("④ 清单读不到 → 照旧转存(不把'未知'读成'已有')",
                  _r4["status"] == "done" and _calls["transfer"] == 2,
                  f"{_r4['status']} / 转了 {_calls['transfer']} 次")
            check("④ 清单读不到时不登记空指纹的链",
                  _lib30.find_share(db30, "baidu", "") is None)
            _ov = _lib30.overview(db30)
            check("资源库总览能给出各盘文件数与链数",
                  "per_kind" in _ov and _ov["shares"] >= 1, str(_ov)[:110])

            # (3e) ★ 跨盘复用(2026-10-22 接线):同一份资源我在**另一个盘**
            #   建过链,这个盘就不必再转一次。现在百度被锁(SVIP 过期+超额)
            #   而夸克还没配 cookie,正是"能不能换个盘的链用"的场景。
            _MANX = [{"name": "跨盘资料.zip", "size": 700, "is_dir": False,
                      "md5": "", "fs_id": "9", "path": "/x/跨盘资料.zip"}]
            _keyX = _lib30.resource_key(_MANX)
            _lib30.share_manifest = lambda k, u, s=None, **kw: {
                "ok": True, "entries": _MANX, "key": _keyX}   # type: ignore[assignment]
            _lib30.remember_share(db30, "quark", _keyX,
                                  "https://pan.quark.cn/s/1QQQQ", "qq11", _MANX)
            _n0 = _calls["transfer"]
            _px = _PL30(origin_url="https://pan.baidu.com/s/1XXX", kind="baidu",
                        status="pending")
            db30.add(_px)
            db30.commit()
            _rx = _pb30.bridge(db30, _px, _st30)
            check("跨盘复用:夸克已有这条链 → 百度链直接复用,**没有**再转一次",
                  _rx["status"] == "reused" and _px.our_url.endswith("1QQQQ")
                  and _calls["transfer"] == _n0,
                  f"{_rx['status']} / {_px.our_url} / 转了 {_calls['transfer'] - _n0} 次")
            check("跨盘复用必须写清用的是哪个盘的链(人一眼能看出不是本盘的)",
                  "quark" in (_px.dead_reason or ""), str(_px.dead_reason))

            # (3f) ★ 反向:那个盘**现在被锁** → 不许复用。
            #   复用到一条打不开的链,比不复用更糟 —— 死链人点一次就走,
            #   错链让人怀疑我们发的每一条。
            _MANY = [{"name": "被锁盘资料.zip", "size": 800, "is_dir": False,
                      "md5": "", "fs_id": "10", "path": "/x/被锁盘资料.zip"}]
            _keyY = _lib30.resource_key(_MANY)
            _lib30.share_manifest = lambda k, u, s=None, **kw: {
                "ok": True, "entries": _MANY, "key": _keyY}   # type: ignore[assignment]
            _lib30.remember_share(db30, "baidu", _keyY,
                                  "https://pan.baidu.com/s/1LOCK", "lk99", _MANY)
            _bd30.quota_info = lambda ck, timeout=30.0: {
                "ok": True, "total": 2 * 1024 ** 4, "used": 2 * 1024 ** 4,
                "left": 0, "expire": True, "blocked": True, "reason": "超额"}
            _pa30._QUOTA_CACHE.clear()
            _ny = _calls["transfer"]
            _py = _PL30(origin_url="https://pan.quark.cn/s/1YYY", kind="quark",
                        status="pending")
            db30.add(_py)
            db30.commit()
            _ry = _pb30.bridge(db30, _py, _st30)
            check("★ 跨盘复用:那个盘被锁 → 不许复用(不发打不开的链)",
                  _ry["status"] != "reused"
                  and (_py.our_url or "") != "https://pan.baidu.com/s/1LOCK",
                  f"status={_ry['status']} / our_url={_py.our_url}")
            check("★ 跨盘复用被拒时不许吃掉转存次数(那次根本没打转存请求)",
                  _calls["transfer"] == _ny,
                  f"转了 {_calls['transfer'] - _ny} 次")
            # ★ 顺带坐实:这条链走到了"没配夸克 cookie"这道门。
            #   未配 cookie 是**配置缺失**,绝不能记成 failed ——
            #   记 failed 会吃掉重试次数,试满就把链判死,等用户真配上
            #   cookie 时它已经不在队列里了(第 ㉗ 条)。
            check("★ 未配 cookie 的盘型:记 no_cookie 而**不是** failed"
                  "(配置缺失不是业务失败)",
                  _ry["status"] == "no_cookie", f"status={_ry['status']}")
            check("★ no_cookie 不许吃掉重试次数(配好 cookie 还得能接着做)",
                  int(_py.tries or 0) == 0, f"tries={_py.tries}")
            # 还原配额桩(后面的组还要用"盘是好的"这个前提)
            _bd30.quota_info = lambda ck, timeout=30.0: {
                "ok": True, "total": 8 * 1024 ** 4, "used": 1024 ** 3,
                "left": 7 * 1024 ** 4, "expire": False, "blocked": False,
                "reason": ""}
            _pa30._QUOTA_CACHE.clear()

        finally:
            _pb30._transfer_baidu = _real_tr            # type: ignore[assignment]
            _lib30.share_manifest = _real_man           # type: ignore[assignment]
            _bd30.quota_info = _real_qi30
            _pa30._QUOTA_CACHE.clear()
            # 收夹具:这些行不属于冒烟要验的任何业务状态,留着会污染后续判重。
            # ★ 只删**我造的**几条(按 url 前缀),不能 `query().delete()` 全表 ——
            #   pan_links 被 materials 外键引用,全表删会撞 FK 约束把冒烟打断。
            from app.db.models import PanShare as _PS30

            for _url30 in ("https://pan.baidu.com/s/1AAA",
                           "https://pan.baidu.com/s/1BBB",
                           "https://pan.baidu.com/s/1CCC",
                           "https://pan.baidu.com/s/1DDD",
                           # ★ (3e)(3f) 造的行也要清:`find_share_anywhere`
                           #   按 resource_key 跨盘查,留着会让别的组"命中"
                           #   到本组造的链上(第 ㉛ 条:受控池要清到被测查询
                           #   的完整范围,不只删自己那张表)。
                           "https://pan.baidu.com/s/1XXX",
                           "https://pan.quark.cn/s/1YYY"):
                db30.query(_PL30).filter(_PL30.origin_url == _url30).delete(
                    synchronize_session=False)
            db30.query(_PF30).filter(_PF30.path.like("/x/%")).delete(
                synchronize_session=False)
            db30.query(_PS30).filter(_PS30.share_url.like("%1OLD%")).delete(
                synchronize_session=False)
            db30.query(_PS30).filter(_PS30.share_url.like("%1OURS%")).delete(
                synchronize_session=False)
            db30.query(_PS30).filter(_PS30.share_url.like("%1QQQQ%")).delete(
                synchronize_session=False)
            db30.query(_PS30).filter(_PS30.share_url.like("%1LOCK%")).delete(
                synchronize_session=False)
            db30.commit()

    # (6) 提取码必须**逐链**取,不能"整段搜第一个"
    #     —— 一帖多链时整段搜会把第一条链的码返给所有链,
    #     转存报"提取码错误"还会被错误分类读成"链接失效"而永久废弃。
    from app.services.pan_codes import code_for_link as _cfl

    _t1 = ("英语 https://pan.baidu.com/s/1peVKscYqE2Cx36Gq_jIt4w?pwd=1314 "
           "提取码: 1314数学 https://pan.baidu.com/s/1_xQpZBQWhd0NbHEsOTgnjA "
           "提取码: ab12")
    check("提取码:URL 内嵌 ?pwd= 优先",
          _cfl(_t1, "https://pan.baidu.com/s/1peVKscYqE2Cx36Gq_jIt4w") == "1314")
    check("★ 提取码按**链的邻近窗口**取,不吃别人的码",
          _cfl(_t1, "https://pan.baidu.com/s/1_xQpZBQWhd0NbHEsOTgnjA") == "ab12")
    check("提取码取不到就空着(宁可空,不猜)",
          _cfl(_t1, "https://pan.baidu.com/s/1ZZZZZZZZZZZ") == "")
    check("提取码认中文冒号「：」",
          _cfl("链接 https://pan.baidu.com/s/1BZtVxEKoCNd9tLuCHBaK6Q 提取码：1eh5",
               "https://pan.baidu.com/s/1BZtVxEKoCNd9tLuCHBaK6Q") == "1eh5")
    # ★ 夸克/迅雷也要逐链取码(2026-10-24 夜审第 1 轮):share id 定位以前
    #   只认百度 `/s/1` 开头 —— 夸克分享 id 不恒以 1 开头,正文码永远
    #   取不到,而夸克分享**能设提取码**(vendor sharepage/token 收
    #   passcode):带码链转存必 401,报"提取码错误"反复重试。
    _tq = ("数学 https://pan.quark.cn/s/abc123DEF 提取码:a1b2 "
           "英语 https://pan.quark.cn/s/zz99yy88XX 提取码:c3d4")
    check("★ 夸克链逐链取码(取码定位不再只认百度 /s/1)",
          _cfl(_tq, "https://pan.quark.cn/s/abc123DEF") == "a1b2"
          and _cfl(_tq, "https://pan.quark.cn/s/zz99yy88XX") == "c3d4",
          f"{_cfl(_tq, 'https://pan.quark.cn/s/abc123DEF')!r} / "
          f"{_cfl(_tq, 'https://pan.quark.cn/s/zz99yy88XX')!r}")
    check("夸克链的窗口遇下一条链就截断(不吃别人的码)",
          _cfl("A https://pan.quark.cn/s/aaa111 https://pan.quark.cn/s/bbb222 "
               "提取码:zz99", "https://pan.quark.cn/s/aaa111") == "")
    check("夸克链正文没码 ⇒ 空着(宁可空,不猜)",
          _cfl("链接 https://pan.quark.cn/s/abc123DEF 失效不补",
               "https://pan.quark.cn/s/abc123DEF") == "")
    check("迅雷链同样逐链取码(转存接入后即用)",
          _cfl("电影 https://pan.xunlei.com/s/KaBbCcDd 提取码:e5f6",
               "https://pan.xunlei.com/s/KaBbCcDd") == "e5f6")
    # 回归闸:定位规则推广后,百度的窗口行为必须逐字不变(下面两条旧断言
    # 已在跑,这里再钉"等价性"—— 尾部 10 字落在 id 第 10 字之后同一位置)
    check("回归:百度链取码行为不变(推广后等价)",
          _cfl(_t1, "https://pan.baidu.com/s/1peVKscYqE2Cx36Gq_jIt4w") == "1314"
          and _cfl(_t1, "https://pan.baidu.com/s/1_xQpZBQWhd0NbHEsOTgnjA") == "ab12"
          and _cfl(_t1, "https://pan.baidu.com/s/1ZZZZZZZZZZZ") == "")
    # 回归闸:vendor 曾把正文截到 255 字,提取码几乎都在其后。
    # 若哪天重新抽取把截断改回去,这一条会红。
    from vendor._compat import SNIPPET_MAX as _SM30

    from vendor import tieba_search as _ts30
    from vendor import weibo_search as _ws30
    from vendor import zhihu_search as _zs30

    check("★ 采集正文保留长度 > 255(否则提取码永远落在截断之外)",
          _SM30 > 255, f"SNIPPET_MAX={_SM30}")
    check("三家 vendor 都用了同一个 SNIPPET_MAX(不是各留一份)",
          all(getattr(m, "SNIPPET_MAX", None) == _SM30
              for m in (_ts30, _zs30, _ws30)))

    # ==================== 第 31 组:配额门 + 分享清单递归 ====================
    # 这一组全部是 2026-10-19 真机上暴露出来的**静默**缺陷:
    #   ① `isdir` 是字符串 "0"/"1",`bool("0")` 为 True ⇒ 递归一个文件都收不到;
    #   ② 分享顶层只有一个目录 ⇒ 判重拿不到文件名 ⇒ 永远判不重(不报错);
    #   ③ SVIP 过期后百度拒绝一切转存 ⇒ 527 条链会被逐条记 failed,试满判死;
    #   ④ `share/list` 的 errno=-21 没翻成"失效" ⇒ 死链每轮重试。
    print("\n[31] 配额门 / 分享清单递归 / 盘链接错误码")
    from types import SimpleNamespace as _NS31

    from vendor import baidupan_transfer as _bd31

    # (1) 字符串 isdir 陷阱 —— 静默:不报错,只是清单为空
    check("isdir 字符串 '0' 判为 False(否则递归一个文件都收不到)",
          _bd31._is_dir_flag("0") is False)
    check("isdir 字符串 '1' 判为 True", _bd31._is_dir_flag("1") is True)
    check("isdir 整数 0/1 同样正确",
          _bd31._is_dir_flag(0) is False and _bd31._is_dir_flag(1) is True)

    # (2) share/list 错误码必须翻成**下游认得出**的措辞
    check("errno=-21 翻成「分享已失效」(否则死链每轮重试)",
          "失效" in _bd31._share_list_error(-21))
    check("普通 errno 不被误翻成失效(免得把好链判死)",
          "失效" not in _bd31._share_list_error(2))

    # (3) ★ share_manifest 必须走**递归**,不是读顶层目录
    from app.services import pan_library as _pl31

    class _FakeClient31:
        def __init__(self) -> None:
            self.calls = 0

        def walk_share(self, url, pwd="", **kw):
            self.calls += 1
            return [{"server_filename": "a.pdf", "size": 10, "isdir": "0"},
                    {"server_filename": "b.pdf", "size": 20, "isdir": "0"}]

        def list_share_files(self, url, password=""):   # 不该被调
            raise AssertionError("share_manifest 还在用顶层清单(判重会永远比不中)")

    _fc31 = _FakeClient31()
    _real_client31 = _pl31._client
    # ★ 2026-10-25(多号池):_client 多了 db 形参(要按账号池取 cookie),
    #   桩必须跟着收下它 —— 否则这组直接 TypeError,看着像"功能坏了"
    _pl31._client = lambda kind, st, db=None: _fc31
    _st31 = _NS31(pan_baidu_cookie="smoke", pan_quark_cookie="",
                  pan_dup_ratio=0.8, pan_retry_max=5)
    try:
        _m31 = _pl31.share_manifest("baidu", "https://pan.baidu.com/s/1XX",
                                    _st31, password="abcd")
        check("share_manifest 走递归展开(walk_share),不再只读顶层",
              _fc31.calls == 1 and _m31.get("ok") is True, f"ok={_m31.get('ok')}")
        check("递归后指纹算自真实文件(2 个,不是 0 个空指纹)",
              _m31.get("n_files") == 2)
    finally:
        _pl31._client = _real_client31

    # (4) ★ 配额门:blocked 时整轮不碰队列(tries 不变、状态不变)
    from app.db.models import PanLink as _PL31
    from app.services import pan_accounts as _pa31
    from app.services import pan_bridge as _pb31

    _real_qi31 = _bd31.quota_info
    _real_sm31 = _pl31.share_manifest
    _bd31.quota_info = lambda ck, timeout=30.0: {
        "ok": True, "blocked": True, "reason": "空间不足(smoke)"}
    # 判重这层要打桩:它是只读的,但会真打网络。配额门必须在它之后。
    _pl31.share_manifest = lambda *a, **kw: {
        "ok": False, "entries": [], "key": "", "reason": "smoke 不打网络"}
    _pa31._QUOTA_CACHE.clear()
    try:
        _ok31, _why31 = _pb31.quota_ready("baidu", _st31)
        check("配额 blocked 时 quota_ready 返回 False",
              _ok31 is False, str(_why31)[:60])

        with get_session_factory()() as _db31:
            # ★★ 2026-10-20 修:**这一组以前从来没跑完过**(绿色基准停在 29 组)。
            #    原来是 `_db31.query(_PL31).delete()` 全表删盘链,而第 5 组
            #    `make_material(pan_link=...)` 造的素材正指着第 4 采到的链
            #    (`Material.pan_link_id` 外键),库又显式开了 `foreign_keys=ON`
            #    ⇒ `FOREIGN KEY constraint failed`,整组红着躺到现在。
            #    修法=**按依赖顺序清池**(posts.task_id → publish_tasks →
            #    materials → pan_links):
            #    - 2026-10-26 夜审第 3 轮再补第一级:直接无过滤删任务会留下
            #      悬垂 `task_id`(第 14 组永生夹具 fb_post 指着 task 5),
            #      靠 truncate 优化+孤儿行静默跳过 FK 检查蒙混,rowid 复用后
            #      把第 48 组的清理撞崩 —— 先 `_detach_task_refs` 解引用,
            #      清池才是真的 FK 一致(详见该函数 docstring)。
            #    - 素材/任务清掉不影响后面的组:它们只用**自己造的**料
            #      (46/47/48 组各自 register + 造料,已 grep 确认);而"受控
            #      队列"这个意图必须保住 —— 只删自己那两行的话,第 4 组采到的
            #      pending 链会和桩行抢 `bridge_pending` 的选取名额,断言就会
            #      跑到别人的链上(测了现象、没测插入)。
            from app.db.models import Material as _MAT31
            from app.db.models import PublishTask as _PT31

            _detach_task_refs(_db31)
            _db31.query(_PT31).delete()
            _db31.query(_MAT31).delete()
            _db31.query(_PL31).delete()
            _db31.add(_PL31(origin_url="https://pan.baidu.com/s/1SMOKE31AA",
                            kind="baidu", status="pending", src_pwd="abcd",
                            tries=0))
            _db31.add(_PL31(origin_url="https://pan.baidu.com/s/1SMOKE31BB",
                            kind="baidu", status="pending", src_pwd="abcd",
                            tries=0))
            _db31.commit()
            _stat31 = _pb31.bridge_pending(_db31, n=2, kind="baidu", st=_st31)
            _rows31 = _db31.query(_PL31).all()
            _n_pending31 = sum(1 for r in _rows31 if r.status == "pending")
            _tries31 = [int(r.tries or 0) for r in _rows31]
            check("配额被挡时**不吃队列**(状态仍是 pending)",
                  _n_pending31 == 2, f"pending={_n_pending31}")
            check("配额被挡时**不消耗重试次数**(续费后还能做)",
                  _tries31 == [0, 0], f"tries={_tries31}")
            check("被挡的计入 quota_hold 而不是 failed(界面别显示成全失败)",
                  _stat31.get("quota_hold") == 2
                  and _stat31.get("failed") == 0, str(_stat31))

        # (5) 平台自己回 -32 时:同样要回滚 tries,且把配额缓存置 blocked
        _pa31._QUOTA_CACHE.clear()
        with get_session_factory()() as _db31b:
            _p31 = _PL31(origin_url="https://pan.baidu.com/s/1SMOKE31CC",
                         kind="baidu", status="failed", src_pwd="abcd", tries=3)
            _db31b.add(_p31)
            _db31b.commit()
            _pb31._fail(_p31, "BaiduPanError: 转存失败(errno=-32 剩余空间不足，无法转存)",
                        _db31b)
            check("errno=-32 不计入重试次数(tries 由 3 回滚到 2)",
                  int(_p31.tries or 0) == 2, f"tries={_p31.tries}")
            check("errno=-32 被标注成「配额不足」而不是普通失败",
                  "配额不足" in (_p31.dead_reason or ""),
                  (_p31.dead_reason or "")[:50])
        check("撞到 -32 之后配额缓存被置 blocked(后续整轮不再傻打请求)",
              any(v[1].get("blocked") for v in _pa31._QUOTA_CACHE.values()))
    finally:
        _bd31.quota_info = _real_qi31
        _pl31.share_manifest = _real_sm31
        _pa31._QUOTA_CACHE.clear()

    # ==================== 第 32 组:空间精细判定 + 内容体检 + 转存链自检 ====================
    # 2026-10-20。这一组一半是**新能力**,一半是接线时挖出来的**真 bug**:
    #   ① 空指纹:分享顶层只有目录时,两条**完全不同**的资源算出同一个指纹
    #      ⇒ `find_share` 互相命中 ⇒ 把 A 的链复用给 B(实测坐实,见下)
    #   ② 夸克判重只读顶层、不递归 ⇒ 对夸克永远判不重(且不报错)
    #   ③ "盘满"与"单包太大"混在同一个 errno=-32 里 ⇒ 两者修法相反
    #   ④ 心跳 `db.get(JobHeartbeat, job_id)` 用错了键 ⇒ last_run_at 冻结
    #      ⇒ `stalled_jobs()` 把所有作业误判成停滞(matrix.log 里 6 条 UNIQUE,
    #      生产库 4 条 job_stalled critical 全是它造成的假红)
    print("\n[32] 空间精细判定 / 内容体检(货不对版) / 转存链自检 / 心跳修复")
    from datetime import datetime as _dt32, timedelta as _td32
    from types import SimpleNamespace as _NS32

    from sqlalchemy import select as _sel32

    from app.db.models import Alert as _AL32
    from app.db.models import JobHeartbeat as _JH32
    from app.db.models import PanLink as _PL32
    from app.db.models import PanShare as _PS32
    from app.services import link_audit as _la32
    from app.services import pan_accounts as _pa32
    from app.services import pan_bridge as _pb32
    from app.services import pan_health as _ph32
    from app.services import pan_library as _lib32
    from app.services import pan_space as _ps32
    from app.services import scheduler as _sch32
    from vendor import baidupan_transfer as _bd32

    #: 本组的"受控池"清理。**必须删全部盘链**(不是只删 %SMOKE32% 桩行):
    #   31 组按依赖顺序清池后留下了 SMOKE31AA/BB/CC(pending/failed),它们会进
    #   `bridge_pending` 的队列池抢名额 —— 5d/5e 实测被它们带跑(死链率分母、
    #   `.first()` 都落到别人的行上);(5a) 转存成功登记的 PanShare 也会让
    #   后面的场景误命中 `reused`(单包预判拿到 reused 而不是 space_short)。
    #   FK 安全靠**依赖顺序**(posts.task_id → publish_tasks → materials →
    #   pan_links),与 31 组同一套办法:先 `_detach_task_refs` 解掉帖子对
    #   任务的引用,再删任务 —— 否则悬垂 task_id 会靠 truncate 优化的怪癖
    #   蒙混过关,rowid 复用后把后面组的清理撞崩(2026-10-26 第 48 组实锤)。
    #   32 组之后仍有组造任务/帖子(46/47/48),但它们各造各的、互不引用。
    def _wipe32(db):
        from app.db.models import Material as _MAT32
        from app.db.models import PublishTask as _PT32

        _detach_task_refs(db)
        db.query(_PT32).delete()
        db.query(_MAT32).delete()
        db.query(_PL32).delete()
        db.query(_PS32).filter(_PS32.resource_key.like("K32%")).delete()
        db.commit()

    # ---------- (1) 空指纹:两条不同资源不许算出同一个指纹 ----------
    _dirs_a32 = _lib32.normalize([{"server_filename": "2025考研英语", "size": 0,
                                   "isdir": "1"}])
    _dirs_b32 = _lib32.normalize([{"file_name": "某游戏合集", "size": 0, "dir": "1"}])
    check("分享顶层只有目录 ⇒ 算不出指纹(返回空串)",
          _lib32.resource_key(_dirs_a32) == "" and _lib32.resource_key(_dirs_b32) == "")
    check("★ 空指纹不再让两条不同资源互判同一份(旧实现两条都是同一个 sha1('[]'))",
          _lib32.resource_key(_dirs_a32) == _lib32.resource_key(_dirs_b32) == "")
    check("有文件时指纹照常非空(修复没把'判不了'扩大化)",
          bool(_lib32.resource_key([{"name": "a.zip", "size": 1, "is_dir": False}])))

    # ---------- (2) 清单里一个文件都没有 ⇒ 判不了重,不许当成"已重复" ----------
    class _OnlyDirsClient32:
        def walk_share(self, url, pwd="", **kw):
            return [{"server_filename": "2025考研英语", "size": 0, "isdir": "1"}]

    _real_client32 = _lib32._client
    _lib32._client = lambda kind, st, db=None: _OnlyDirsClient32()
    try:
        _m_empty32 = _lib32.share_manifest("baidu", "https://pan.baidu.com/s/1XX",
                                           _NS32(pan_baidu_cookie="smoke32"))
        check("取不到文件名 ⇒ 判不了重(**不许**拿空指纹去查/去登记)",
              _m_empty32.get("ok") is False and "判不了" in (_m_empty32.get("reason") or ""),
              (_m_empty32.get("reason") or "")[:60])
    finally:
        _lib32._client = _real_client32

    with get_session_factory()() as _db32a:
        _n_ps32 = _db32a.query(_PS32).count()
        _r_empty32 = _lib32.remember_share(_db32a, "baidu", "",
                                           "https://pan.baidu.com/s/1EMPTY32",
                                           "8888", _dirs_a32)
        check("空指纹不许登记(否则后面任意一条判不了的链都会命中它 ⇒ 发错链)",
              _r_empty32 is None and _db32a.query(_PS32).count() == _n_ps32)

    # ---------- (3) 夸克分享必须递归展开(旧实现只读顶层 ⇒ 对夸克永远判不重) ----------
    class _FakeQuark32:
        def __init__(self) -> None:
            self.calls: list[str] = []
            #: stoken 拿到的 passcode(2026-10-24 夜审第 1 轮加):验
            #   "manifest 的 password 有没有真传到 _get_stoken"
            self.stoken_pwd: str | None = None
            #: 可切成"URL 里嵌了码"的场景(URL 码应优先于传入的 password)
            self.url_pwd = ""

        def _parse_share(self, url):
            return "sid32", self.url_pwd

        def _get_stoken(self, share_id, pwd):
            self.stoken_pwd = pwd
            return "tok32"

        def _list_share_files(self, share_id, stoken, pdir_fid="0"):
            self.calls.append(pdir_fid)
            if pdir_fid == "0":
                return [{"fid": "d1", "file_name": "2025考研英语", "dir": "1",
                         "size": 0}]
            return [{"fid": "f1", "file_name": "01.mp4", "dir": "0", "size": 100},
                    {"fid": "f2", "file_name": "02.mp4", "dir": "0", "size": 200}]

    _fq32 = _FakeQuark32()
    _files32 = _lib32._walk_quark_share(_fq32, "https://pan.quark.cn/s/xxx",
                                        depth=3, max_items=100)
    check("夸克分享递归展开(根目录 + 子目录各打一次)",
          len(_files32) == 2 and _fq32.calls == ["0", "d1"], str(_fq32.calls))
    check("递归只收文件不收目录(指纹只算文件)",
          all(_lib32._truthy(f.get("dir")) is False for f in _files32))
    # ★ 带码分享的码必须送到 stoken(2026-10-24 夜审第 1 轮):
    #   share_manifest 一直收着 pan.src_pwd 却没往下传 ⇒ 带码夸克分享
    #   stoken 401,清单读不到 ⇒ 判重被静默跳过。与 link_audit.probe_share
    #   同口径:URL 里嵌的码优先,其次调用方传进来的。
    _fq32.stoken_pwd = None
    _lib32._walk_quark_share(_fq32, "https://pan.quark.cn/s/xxx",
                             password="wxyz", depth=3, max_items=100)
    check("_walk_quark_share 把 password 送到 stoken(旧构型传不到 ⇒ 401)",
          _fq32.stoken_pwd == "wxyz", f"stoken_pwd={_fq32.stoken_pwd!r}")
    _lib32._client = lambda kind, st, db=None: _fq32
    try:
        _mq32 = _lib32.share_manifest("quark", "https://pan.quark.cn/s/xxx",
                                      _NS32(pan_quark_cookie="smoke32"))
        check("share_manifest 对夸克也走递归(不再只读顶层)",
              _mq32.get("ok") is True and _mq32.get("n_files") == 2,
              str(_mq32.get("reason")))
        _fq32.stoken_pwd = None
        _lib32.share_manifest("quark", "https://pan.quark.cn/s/xxx",
                              _NS32(pan_quark_cookie="smoke32"),
                              password="wxyz")
        check("★ share_manifest 把 src_pwd 传到夸克 stoken(判重不再被静默跳过)",
              _fq32.stoken_pwd == "wxyz", f"stoken_pwd={_fq32.stoken_pwd!r}")
        _fq32.url_pwd = "url1"          # URL 里嵌了码
        _fq32.stoken_pwd = None
        _lib32.share_manifest("quark", "https://pan.quark.cn/s/xxx",
                              _NS32(pan_quark_cookie="smoke32"),
                              password="wxyz")
        check("URL 里嵌的码优先于传入的 src_pwd(与 probe_share 同口径)",
              _fq32.stoken_pwd == "url1", f"stoken_pwd={_fq32.stoken_pwd!r}")
        _fq32.url_pwd = ""
    finally:
        _lib32._client = _real_client32

    # ---------- (4) 空间判定纯逻辑 ----------
    _NEED32 = int(6.88 * 1024 ** 4)
    _FREE32 = int(6.04 * 1024 ** 4)
    check("需要 > 剩余 ⇒ short(单包太大,不是盘满)",
          _ps32.space_verdict(_NEED32, _FREE32) == "short")
    check("任一侧不知道 ⇒ unknown(**不许**据此下结论)",
          _ps32.space_verdict(None, _FREE32) == "unknown"
          and _ps32.space_verdict(_NEED32, None) == "unknown")
    check("装得下 ⇒ ok", _ps32.space_verdict(100, 200) == "ok")
    check("三个数同一个量纲(还差跟着 need 选单位,别让人自己换算)",
          _ps32.describe(_NEED32, _FREE32).endswith("0.84 TiB"),
          _ps32.describe(_NEED32, _FREE32))
    check("体积只数文件不数目录(目录恒报 0,数进去只会把总数往下拉)",
          _ps32.share_required_bytes([{"name": "a", "size": 100, "is_dir": False},
                                      {"name": "d", "size": 0, "is_dir": True}]) == 100)
    check("空间不足措辞认百度 -32 与夸克 capacity limit",
          _ps32.is_space_error("转存失败(errno=-32 剩余空间不足)")
          and _ps32.is_space_error("夸克网盘容量不足 capacity limit"))
    check("'分享已失效'不是空间问题(别把死链当时空问题重试)",
          not _ps32.is_space_error("分享地址已失效"))

    # ---------- (5) 转存前的单包预判(打桩在真实调用点上) ----------
    _st32 = _NS32(pan_baidu_cookie="smoke32", pan_quark_cookie="",
                  pan_dup_ratio=0.8, pan_retry_max=5, pan_space_recheck_h=24)
    _MAN32 = [{"name": "big.zip", "size": _NEED32, "is_dir": False, "md5": "",
               "fs_id": "1", "path": "/x/big.zip"}]
    _calls32 = {"transfer": 0}
    _trmsg32 = {"msg": ""}
    #: 每个场景一把独立 key:否则 (5a) 转存成功登记的 PanShare 会让后面的
    #   场景在判重层就命中 `reused`,根本走不到要验的那一分支
    #   (单包预判拿到 reused 而不是 space_short —— 实测踩过)。
    _key32 = {"k": "K32NOSUCH"}

    def _fake_tr32(url, st, pwd="", cookie=""):
        _calls32["transfer"] += 1
        if _trmsg32["msg"]:
            return {"message": _trmsg32["msg"]}
        return {"share_url": "https://pan.baidu.com/s/1OURS32", "password": "8888"}

    _real_tr32 = _pb32._transfer_baidu
    _real_man32 = _lib32.share_manifest
    _real_qi32 = _bd32.quota_info
    _lib32.share_manifest = lambda *a, **kw: {
        "ok": True, "entries": _MAN32, "key": _key32["k"], "reason": "",
        "n_files": 1, "total_size": _NEED32}
    _pb32._transfer_baidu = _fake_tr32          # type: ignore[assignment]

    def _qi32(ck, timeout=30.0):
        # 第一条放行、之后全挡 —— 让同一次 bridge_pending 里同时出现
        # "真发了请求而死"和"被配额挡住"两种,才能验死链率的分母。
        # ★ 两个坑都是实测踩出来的:
        #   ① 判据不能用"配额接口被调了几次":`bridge_pending` 自己会先
        #      `quota_ready` 预检一次(打的是同一个接口),按次数算会把**第一次
        #      真转存**也挡在配额门 ⇒ quota_hold=2、一次转存都没发出去、
        #      死链率分母为 0。"放过一次"必须锚在**已发出几次转存请求**上。
        #   ② `left` 不能给 0:转存前有单包空间预判,need 6.88TiB > free 0
        #      ⇒ 直接 space_short,根本走不到"死链"那一支去。
        return {"ok": True, "total": 8 * 1024 ** 4, "used": 1024 ** 3,
                "left": 7 * 1024 ** 4, "expire": False,
                "blocked": _calls32["transfer"] > 0, "reason": "smoke 配额被挡"}

    _bd32.quota_info = _qi32
    _pa32._QUOTA_CACHE.clear()
    try:
        # (5a) 装得下 ⇒ 真的转存
        with get_session_factory()() as _db32b:
            _wipe32(_db32b)
            _db32b.add(_PL32(origin_url="https://pan.baidu.com/s/1SMOKE32OK",
                             kind="baidu", status="pending", src_pwd="abcd", tries=0))
            _db32b.commit()
            _calls32["transfer"] = 0
            _pa32._QUOTA_CACHE.clear()
            _row32 = _db32b.query(_PL32).filter_by(
                origin_url="https://pan.baidu.com/s/1SMOKE32OK").first()
            _r32 = _pb32.bridge(_db32b, _row32, _st32)
            check("装得下 ⇒ 照常转存(预判不挡能搬的)",
                  _r32["status"] == "done" and _calls32["transfer"] == 1, str(_r32))

        # (5b) 单包比剩余空间大 ⇒ space_short,且**一个转存请求都不打**
        _pa32._QUOTA_CACHE.clear()
        _calls32["transfer"] = 0
        _key32["k"] = "K32BIG"          # 换一把 key,别命中 (5a) 登记的分享
        _bd32.quota_info = lambda ck, timeout=30.0: {
            "ok": True, "total": 8 * 1024 ** 4, "used": 7 * 1024 ** 4,
            "left": _FREE32, "expire": False, "blocked": False, "reason": ""}
        with get_session_factory()() as _db32c:
            _wipe32(_db32c)
            _db32c.add(_PL32(origin_url="https://pan.baidu.com/s/1SMOKE32BIG",
                             kind="baidu", status="pending", src_pwd="abcd", tries=0))
            _db32c.commit()
            _r32b = _pb32.bridge(_db32c, _db32c.query(_PL32).first(), _st32)
            _row32b = _db32c.query(_PL32).first()
            check("单包比剩余空间大 ⇒ space_short(不是 failed)",
                  _r32b["status"] == "space_short", str(_r32b))
            check("装不下时**根本不打转存请求**(预判在 transfer 之前)",
                  _calls32["transfer"] == 0)
            check("预判不消耗重试次数(它没被试过,是环境装不下它)",
                  int(_row32b.tries or 0) == 0, str(_row32b.tries))
            check("文案带具体数字(同量纲报 需要/还剩/还差)",
                  "TiB" in (_row32b.dead_reason or ""),
                  (_row32b.dead_reason or "")[:70])

        # (5c) 平台回 -32 时的两个分支:need>free ⇒ 单包;否则 ⇒ 账号被锁
        _pa32._QUOTA_CACHE.clear()
        with get_session_factory()() as _db32d:
            _p32d = _PL32(origin_url="https://pan.baidu.com/s/1SMOKE32E1",
                          kind="baidu", status="failed", src_pwd="abcd", tries=2)
            _db32d.add(_p32d)
            _db32d.commit()
            _r32d = _pb32._fail(_p32d,
                                "BaiduPanError: 转存失败(errno=-32 剩余空间不足)",
                                _db32d, need=_NEED32, free=_FREE32)
            check("报 -32 且这一条就是比剩余空间大 ⇒ space_short",
                  _r32d["status"] == "space_short", str(_r32d))
            check("这一支回滚 tries(不计一次尝试)", int(_p32d.tries or 0) == 1)
            check("★ 不把配额缓存置 blocked(单包太大 ≠ 盘满,别的链照转)",
                  not any(v[1].get("blocked") for v in _pa32._QUOTA_CACHE.values()))

        _pa32._QUOTA_CACHE.clear()
        with get_session_factory()() as _db32e:
            _p32e = _PL32(origin_url="https://pan.baidu.com/s/1SMOKE32E2",
                          kind="baidu", status="failed", src_pwd="abcd", tries=2)
            _db32e.add(_p32e)
            _db32e.commit()
            _pb32._fail(_p32e, "BaiduPanError: 转存失败(errno=-32 剩余空间不足)",
                        _db32e, need=1024 ** 3, free=2 * 1024 ** 4)
            check("报 -32 但盘还装得下这一条 ⇒ 按'账号写能力被锁'处理",
                  "配额不足" in (_p32e.dead_reason or ""), (_p32e.dead_reason or "")[:50])
            check("这一支会把配额缓存置 blocked(整轮不再傻打请求)",
                  any(v[1].get("blocked") for v in _pa32._QUOTA_CACHE.values()))

        # (5d) 死链率的分母 = 真发了请求的条数(被挡的不算)
        # ★ 让每条链都真打一次配额桩(否则第二条吃第一条的缓存)
        #   ⚠️ 这个旋钮 2026-10-25 换了模块:配额缓存已经统一到
        #   `pan_accounts`(转存/自检/挑号共用一个),`pan_bridge._QUOTA_TTL`
        #   是个**改不动的死旋钮** —— 设在旧名字上看着像生效,实际第二条链
        #   照样读到"没被挡"的缓存,于是死链率分母变 2、quota_hold 恒 0。
        _pa32._QUOTA_TTL = 0.0
        _calls32["transfer"] = 0      # 桩的"放过一次"判据看这个计数
        _key32["k"] = "K32DEAD"
        _bd32.quota_info = _qi32
        _pa32._QUOTA_CACHE.clear()
        _trmsg32["msg"] = "分享地址已失效"
        with get_session_factory()() as _db32f:
            _wipe32(_db32f)
            _db32f.add(_PL32(origin_url="https://pan.baidu.com/s/1SMOKE32DEAD",
                             kind="baidu", status="pending", src_pwd="abcd", tries=0))
            _db32f.add(_PL32(origin_url="https://pan.baidu.com/s/1SMOKE32HOLD",
                             kind="baidu", status="pending", src_pwd="abcd", tries=0))
            _db32f.commit()
            _stat32 = _pb32.bridge_pending(_db32f, n=5, kind="baidu", st=_st32)
            check("1 死 + 1 被配额挡 ⇒ 死链率 100%(旧口径会显示 50%)",
                  _stat32.get("dead_rate") == "100%"
                  and _stat32.get("attempted") == 1, str(_stat32))
            check("被挡的单独计 quota_hold,不算失败",
                  _stat32.get("quota_hold") == 1 and _stat32.get("failed") == 0,
                  str(_stat32))
        _trmsg32["msg"] = ""
        _pa32._QUOTA_TTL = 600.0

        # (5e) space_short 的重探窗口:刚判过的在窗口内不再选
        _key32["k"] = "K32FRESH"
        _bd32.quota_info = lambda ck, timeout=30.0: {
            "ok": True, "total": 8 * 1024 ** 4, "used": 7 * 1024 ** 4,
            "left": _FREE32, "expire": False, "blocked": False, "reason": ""}
        _pa32._QUOTA_CACHE.clear()
        with get_session_factory()() as _db32g:
            _wipe32(_db32g)
            _now32 = _dt32.now()
            _db32g.add(_PL32(origin_url="https://pan.baidu.com/s/1SMOKE32FRESH",
                             kind="baidu", status="space_short", src_pwd="abcd",
                             tries=0, checked_at=_now32))
            _db32g.commit()
            _s32a = _pb32.bridge_pending(_db32g, n=5, kind="baidu", st=_st32)
            check("刚判过 space_short 的链在重探窗口内不被选中(不白打配额接口)",
                  _s32a["total"] == 0, str(_s32a))
            # ★ 按 url 取行,不许 `.first()`:池里混着别的组留下的行时,
            #   改的是别人的 checked_at,这条链的窗口永远不过期(实测踩过)
            _row32g = _db32g.query(_PL32).filter_by(
                origin_url="https://pan.baidu.com/s/1SMOKE32FRESH").first()
            _row32g.checked_at = _now32 - _td32(days=3)
            _db32g.commit()
            _pa32._QUOTA_CACHE.clear()
            _s32b = _pb32.bridge_pending(_db32g, n=5, kind="baidu", st=_st32)
            check("超过重探窗口会再判一次(清盘/续费后当天内能恢复)",
                  _s32b["total"] == 1 and _s32b.get("space_short") == 1, str(_s32b))
            check("space_short 不进队列选取的'试满判死'那一段(它不增 tries)",
                  _db32g.query(_PL32).filter_by(
                      origin_url="https://pan.baidu.com/s/1SMOKE32FRESH",
                      status="skipped").count() == 0)

        # ---------- (5f) 夸克带码分享全链路(2026-10-24 夜审第 1 轮)----------
        # 一个根因的四个点:① code_for_link 只认百度 /s/1 ⇒ 夸克码恒空
        # (第 30 组锁)② manifest 的 password 没往下传(上面 (3) 锁)
        # ③ _transfer_quark 不收码 ④ 缺码短路只堵百度。这里锁 ③④。
        from vendor import quark_transfer as _qt32q

        _st32q = _NS32(pan_quark_cookie="smoke32q", pan_baidu_cookie="",
                       pan_save_dir="/smoke32", pan_share_pwd="",
                       pan_dup_ratio=0.8, pan_retry_max=5,
                       pan_space_recheck_h=24)
        _qurl_calls: list[str] = []

        class _FakeQT32:
            def __init__(self, ck):
                self.ck = ck

            def transfer_and_share(self, url, save_dir="", **kw):
                _qurl_calls.append(url)
                return {"share_url": "https://pan.quark.cn/s/1OURS32Q",
                        "password": ""}

        _real_qt32q = _qt32q.QuarkTransfer
        _qt32q.QuarkTransfer = _FakeQT32          # type: ignore[assignment]
        try:
            # (5f-1) vendor transfer_and_share 收了 password 却不用它取原
            #   分享的 stoken(码只从 _parse_share 认 URL 串里的标记)⇒ app
            #   侧把码嵌进 URL。打桩打在模块属性上:_transfer_quark 里是
            #   函数内 import,调用时才取 vendor.quark_transfer.QuarkTransfer。
            _pb32._transfer_quark("https://pan.quark.cn/s/abc123", _st32q,
                                  pwd="ab12")
            check("★ _transfer_quark 把提取码嵌进 URL(?pwd=,_parse_share 认)",
                  _qurl_calls == ["https://pan.quark.cn/s/abc123?pwd=ab12"],
                  str(_qurl_calls))
            _pb32._transfer_quark("https://pan.quark.cn/s/abc123", _st32q)
            check("没码时 URL 原样(不嵌空 pwd)",
                  _qurl_calls[-1] == "https://pan.quark.cn/s/abc123",
                  str(_qurl_calls))
            _pb32._transfer_quark("https://pan.quark.cn/s/abc123?x=1", _st32q,
                                  pwd="ab12")
            check("URL 自带查询串时用 & 接(不破坏原参数)",
                  _qurl_calls[-1] == "https://pan.quark.cn/s/abc123?x=1&pwd=ab12",
                  str(_qurl_calls))

            # (5f-2) 桥接层:src_pwd 必须传到 _transfer_quark(百度同款口径)
            _qcalls = {"n": 0, "pwd": None}
            _real_tq32 = _pb32._transfer_quark

            def _fake_tq32(url, st, pwd="", cookie=""):
                _qcalls["n"] += 1
                _qcalls["pwd"] = pwd
                return {"share_url": "https://pan.quark.cn/s/1OURS32Q",
                        "password": ""}

            _pb32._transfer_quark = _fake_tq32   # type: ignore[assignment]
            try:
                _key32["k"] = "K32QPWD"
                with get_session_factory()() as _db32j:
                    _wipe32(_db32j)
                    _db32j.add(_PL32(origin_url="https://pan.quark.cn/s/1SMOKE32P",
                                     kind="quark", status="failed", src_pwd="ab12",
                                     tries=2,
                                     dead_reason="缺提取码(可补码后重试): "
                                                 "夸克分享 token 获取失败"))
                    _db32j.commit()
                    _r32j = _pb32.bridge(_db32j, _db32j.query(_PL32).filter_by(
                        origin_url="https://pan.quark.cn/s/1SMOKE32P").first(),
                        _st32q)
                    check("★ 桥接层把 src_pwd 传给夸克转存(旧构型丢了 ⇒ 401 重试)",
                          _r32j["status"] == "done" and _qcalls["n"] == 1
                          and _qcalls["pwd"] == "ab12",
                          f"{_r32j} pwd={_qcalls['pwd']!r}")

                # (5f-3) 缺码短路对夸克同样生效(只堵百度 ⇒ 夸克缺码链每半
                #   小时锤一次 stoken,结果必然一模一样);补上码就放行
                _key32["k"] = "K32QNOPWD"
                with get_session_factory()() as _db32k:
                    _wipe32(_db32k)
                    _db32k.add(_PL32(origin_url="https://pan.quark.cn/s/1SMOKE32NP",
                                     kind="quark", status="failed", src_pwd="",
                                     tries=2,
                                     dead_reason="缺提取码(可补码后重试): "
                                                 "夸克分享 token 获取失败"))
                    _db32k.commit()
                    _qcalls["n"] = 0
                    _r32k = _pb32.bridge(_db32k, _db32k.query(_PL32).filter_by(
                        origin_url="https://pan.quark.cn/s/1SMOKE32NP").first(),
                        _st32q)
                    _np32 = _db32k.query(_PL32).filter_by(
                        origin_url="https://pan.quark.cn/s/1SMOKE32NP").first()
                    check("缺码夸克链短路:不打转存请求、不增 tries",
                          _r32k["status"] == "failed" and _qcalls["n"] == 0
                          and int(_np32.tries or 0) == 2, str(_r32k))
            finally:
                _pb32._transfer_quark = _real_tq32
        finally:
            _qt32q.QuarkTransfer = _real_qt32q
    finally:
        _bd32.quota_info = _real_qi32
        _lib32.share_manifest = _real_man32
        _pb32._transfer_baidu = _real_tr32
        _pa32._QUOTA_TTL = 600.0
        _pa32._QUOTA_CACHE.clear()
        _pa32._QUOTA_CACHE.clear()

    # ---------- (6) 内容体检:对齐判据(redian 2026-10-16 实测校准的三个样本) ----------
    check("名字被 `丨` 逐字切开仍判对齐(最长公共子串兜底)",
          _la32.aligned("死刑将至", "S_死丨刑丨将丨至丨2026丨率丨FLAC"))
    check("多了年份/简繁差异仍判对齐(字集互包)",
          _la32.aligned("1000套+优质PPT模版（免费下载/可修改）",
                        "2025年1000套优质PPT模板"))
    check("括号里正是资源名本身 ⇒ 保留括号内容那种归一化认得出",
          _la32.aligned("乔迁之喜【邀请函】高清电子版", "乔迁邀请函"))
    check("★ 完全不同的资源判'货不对版'(redian 真事故同款)",
          not _la32.aligned("中医古籍", "三千年等一口将军气（更至77集）"))
    check("裸短词不乱命中(长度下限)", not _la32.aligned("资源", "完全不相干的东西"))

    # ---------- (7) content_verdict 的五种判定 ----------
    _ps_state32 = {"mine_ok": True, "mine": ["中医古籍合集"],
                   "origin_ok": True, "origin": ["三千年等一口将军气"]}
    _real_probe32 = _la32.probe_share

    def _fake_probe32(kind, url, pwd="", st=None):
        if "OURS" in url:
            return {"ok": _ps_state32["mine_ok"], "names": _ps_state32["mine"],
                    "reason": "smoke"}
        return {"ok": _ps_state32["origin_ok"], "names": _ps_state32["origin"],
                "reason": "smoke"}

    _la32.probe_share = _fake_probe32          # type: ignore[assignment]
    _pan32 = _PL32(origin_url="https://pan.baidu.com/s/1ORIGIN32",
                   our_url="https://pan.baidu.com/s/1OURS32",
                   kind="baidu", status="done", pwd="8888", src_pwd="abcd")
    try:
        _v32, _d32 = _la32.content_verdict(_pan32, _st32)
        check("我方链里装的是另一个资源 ⇒ 货不对版", _v32 == "货不对版", f"{_v32} {_d32}")
        # ★ "对齐"要**两边都换成同一条资源**:只改 mine 不改 origin,
        #   拿"死刑将至"去配"将军气"还是货不对版(实测第一版就这么红的)
        _ps_state32["mine"] = ["死刑将至"]
        _ps_state32["origin"] = ["S_死丨刑丨将丨至丨2026丨率丨FLAC"]
        _v32b, _ = _la32.content_verdict(_pan32, _st32)
        check("与原分享对得上 ⇒ 对齐", _v32b == "对齐", _v32b)
        _ps_state32["mine_ok"] = False
        _v32c, _ = _la32.content_verdict(_pan32, _st32)
        check("我方链读不到 ⇒ 判不了(**放行**,不许拿'不知道'拦人)",
              _v32c == "判不了", _v32c)
        _ps_state32["mine_ok"] = True
        _ps_state32["mine"] = []
        _v32d, _ = _la32.content_verdict(_pan32, _st32)
        check("链打得开但里面空的 ⇒ 空分享(点开也是空的,要拦)", _v32d == "空分享", _v32d)
        # ★ 测"原分享失效"前必须把 mine 恢复非空:空分享的判据排在原分享
        #   前面,带着空 mine 去测只会又拿到"空分享"(实测踩过)
        _ps_state32["mine"] = ["中医古籍合集"]
        _ps_state32["origin_ok"] = False
        _v32e, _ = _la32.content_verdict(_pan32, _st32)
        check("原分享已失效 ⇒ 判不了并放行(没有锚点就不猜)",
              _v32e == "判不了", _v32e)
    finally:
        _la32.probe_share = _real_probe32

    # ---------- (8) verify() 的内容体检分支(打桩打在真实调用点上) ----------
    from vendor import quark_transfer as _qt32

    _real_st32 = _qt32.QuarkTransfer._get_stoken
    _real_cv32 = _la32.content_verdict
    _cv32 = {"v": "货不对版"}
    _qt32.QuarkTransfer._get_stoken = lambda self, *a, **kw: "tok32"
    _la32.content_verdict = lambda pan, st=None: (_cv32["v"], "smoke detail")
    _st_q32 = _NS32(pan_quark_cookie="smoke32", pan_verify_enabled=True,
                    pan_verify_content=True, pan_verify_ttl_h=6,
                    pan_space_recheck_h=24)
    _panq32 = _PL32(origin_url="https://pan.quark.cn/s/1ORIG",
                    our_url="https://pan.quark.cn/s/1OURS",
                    kind="quark", status="done", pwd="ab12", src_pwd="",
                    checked_at=None)
    try:
        with get_session_factory()() as _db32h:
            _cv32["v"] = "货不对版"
            _panq32.checked_at = None      # ★ 每次显式清 TTL,否则第二次会被
            _ok32, _why32 = _pb32.verify(_db32h, _panq32, _st_q32)   # "已验过"短路(假绿)
            check("活体通过但内容货不对版 ⇒ 拦住(别把装错的链发出去)",
                  _ok32 is False and "货不对版" in _why32, _why32)
            _cv32["v"] = "判不了"
            _panq32.checked_at = None
            _ok32b, _ = _pb32.verify(_db32h, _panq32, _st_q32)
            check("内容判不了 ⇒ 放行(活体已过,不许拿'不知道'拦人)", _ok32b is True)
            _cv32["v"] = "对齐"
            _panq32.checked_at = None
            _ok32c, _ = _pb32.verify(_db32h, _panq32, _st_q32)
            check("内容对齐 ⇒ 放行", _ok32c is True)
    finally:
        _qt32.QuarkTransfer._get_stoken = _real_st32
        _la32.content_verdict = _real_cv32

    # ---------- (9) 转存链自检(判据 + 告警闭环) ----------
    _st_h32 = _NS32(pan_baidu_cookie="", pan_quark_cookie="",
                    pan_verify_enabled=True, pan_verify_content=True,
                    pan_retry_max=5, pan_quota_warn_ratio=0.9,
                    alert_webhook_url="")
    with get_session_factory()() as _db32i:
        _wipe32(_db32i)
        for _i32 in range(5):
            _db32i.add(_PL32(origin_url=f"https://pan.baidu.com/s/1H32D{_i32}",
                             kind="baidu", status="done",
                             our_url=f"https://pan.baidu.com/s/1H32O{_i32}"))
        # job_id 上有唯一索引:万一前面哪组留下过 bridge 心跳,先删再插
        _db32i.query(_JH32).filter_by(job_id="bridge").delete()
        _db32i.add(_JH32(job_id="bridge",
                         last_run_at=_dt32.now() - _td32(days=3)))
        # ★ 2026-10-24 夜审第 4 轮:bridge_job 的时效判据改成**委托
        #   `scheduler.stalled_jobs`**(看板/巡检/自检三处单一来源),冷启动
        #   宽限随之而来。这一节要测"真停滞 ⇒ 报 critical",所以先把 _boot
        #   推到 6 小时前(bridge 判据 30×2.5+5=80 分钟,6 小时早出宽限了)。
        _db32i.query(_JH32).filter_by(job_id="_boot").delete()
        _db32i.add(_JH32(job_id="_boot",
                         last_run_at=_dt32.now() - _td32(hours=6)))
        _db32i.commit()
        _h32 = _ph32.run_checks(_db32i, _st_h32)
        _byk32 = {c["key"]: c for c in _h32["checks"]}
        check("转存成功过却一次复用都没有 ⇒ 自检报出来(判重可能没接上)",
              _byk32["reuse"]["ok"] is False, _byk32["reuse"]["message"][:60])
        check("有盘链但 bridge 作业 3 天没心跳 ⇒ 报'该来没来'",
              _byk32["bridge_job"]["ok"] is False, _byk32["bridge_job"]["message"][:60])
        check("没配百度 cookie 时不猜容量(不假红)",
              _byk32["capacity"]["ok"] is True, _byk32["capacity"]["message"][:40])
        check("每项检查都带结论一致的文案(OK 时不说'偏小')",
              "偏小" not in _byk32["retry_max"]["message"],
              _byk32["retry_max"]["message"])
        _ph32.tick(_db32i, _st_h32)
        _live32 = _db32i.scalars(_sel32(_AL32).where(
            _AL32.kind == "pan_health", _AL32.resolved_at.is_(None))).all()
        check("自检异常会落告警(每项一个 key,不合并)",
              len(_live32) >= 2 and {a.key for a in _live32} >= {"reuse", "bridge_job"},
              str([a.key for a in _live32]))

        # 场景修好 ⇒ 再跑一遍,告警必须恢复(只报坏不报好 = 运营学会无视告警)
        _db32i.add(_PL32(origin_url="https://pan.baidu.com/s/1H32REUSE",
                         kind="baidu", status="reused",
                         our_url="https://pan.baidu.com/s/1H32REUSEO"))
        _db32i.query(_JH32).filter_by(job_id="bridge").update(
            {"last_run_at": _dt32.now()})
        _db32i.commit()
        _ph32.tick(_db32i, _st_h32)
        _left32 = _db32i.scalars(_sel32(_AL32).where(
            _AL32.kind == "pan_health", _AL32.resolved_at.is_(None))).all()
        check("场景修好后告警恢复(不能只报坏不报好)", len(_left32) == 0,
              str([a.key for a in _left32]))

        # (9a) ★ 冷启动宽限要**透到自检**(2026-10-24 夜审第 4 轮):
        #   调度器刚起(哪怕 bridge 心跳是 3 天前的)也不算"该来没来" ——
        #   桌面端每次开会话都这个形状,报严重就是假红(第 ㉘ 条)。这条
        #   断言钉的是"委托 stalled_jobs 后宽限没有在 pan_health 这层丢掉"。
        _db32i.query(_JH32).filter_by(job_id="bridge").update(
            {"last_run_at": _dt32.now() - _td32(days=3)})
        _db32i.query(_JH32).filter_by(job_id="_boot").update(
            {"last_run_at": _dt32.now()})
        _db32i.commit()
        _byk32g = {c["key"]: c
                   for c in _ph32.run_checks(_db32i, _st_h32)["checks"]}
        check("★ 冷启动宽限透到自检:刚启动 + bridge 3 天没心跳也不算严重"
              "(作业只是还没轮到第一班)",
              _byk32g["bridge_job"]["ok"] is True,
              _byk32g["bridge_job"]["message"][:60])

        # (9b) ★ 按**盘型**报 cookie(2026-10-22 实测才看见的盲区):
        #   以前只看"百度有没有 cookie",于是"339 条夸克链一条都动不了"
        #   (转存作业每轮整轮跳过)这件事自检**一条都不提** —— 人根本不知道
        #   只差一个夸克 cookie。判据也要带"该盘型有没有待办链":
        #   没有待办就不报,免得没事也挂一条红(第 ㉘ 条)。
        _qk_url32 = "https://pan.quark.cn/s/1H32QKCOOKIE"
        _db32i.add(_PL32(origin_url=_qk_url32, kind="quark",
                         status="pending"))
        _db32i.commit()
        _byk32b = {c["key"]: c
                   for c in _ph32.run_checks(_db32i, _st_h32)["checks"]}
        check("★ 有该盘型待办链却没配 cookie ⇒ 自检报出来"
              "(别再被'百度有 cookie'一句盖住)",
              _byk32b.get("cookie_quark", {}).get("ok") is False,
              str(_byk32b.get("cookie_quark"))[:110])
        _st_q32 = _NS32(pan_baidu_cookie="", pan_quark_cookie="smoke-qk32",
                        pan_verify_enabled=True, pan_verify_content=True,
                        pan_retry_max=5, pan_quota_warn_ratio=0.9,
                        alert_webhook_url="")
        _byk32c = {c["key"]: c
                   for c in _ph32.run_checks(_db32i, _st_q32)["checks"]}
        check("★ 配上 cookie 后这一项转绿(只报坏不报好 = 运营学会无视告警)",
              _byk32c.get("cookie_quark", {}).get("ok") is True,
              str(_byk32c.get("cookie_quark"))[:110])
        # 用完即清:这条 pending 会进"待转存"分母,污染后面的组
        _db32i.query(_PL32).filter(
            _PL32.origin_url == _qk_url32).delete(synchronize_session=False)
        _db32i.commit()

        # (9c) ★ 超长 reason 必须被截断(2026-10-22 夜审第 3 轮):
        #   `q.get('reason') or ''[:60]` 里 `or` 比切片松 —— reason 非空时
        #   切片作用在**空串常量**上,永不生效 ⇒ 500 字 reason 原样进
        #   message,把看板和告警撑爆。正确形式 `(q.get('reason') or '')[:60]`。
        #   打桩打在真实调用点上(run_checks 函数内 `from vendor...import`,
        #   调用时才取模块属性,改 `_bd32.quota_info` 钉得到)。
        _st_cap32 = _NS32(pan_baidu_cookie="smoke32",
                          pan_verify_enabled=True, pan_verify_content=True,
                          pan_retry_max=5, pan_quota_warn_ratio=0.9,
                          alert_webhook_url="")
        _qi_cap32_state = {"q": None}
        _real_qi_h32 = _bd32.quota_info

        def _qi_cap32(ck, timeout=10.0):
            return dict(_qi_cap32_state["q"])

        _bd32.quota_info = _qi_cap32          # type: ignore[assignment]
        try:
            # ★ 每次改桩都必须清配额缓存(2026-10-25):`quota_for` 有 10 分钟
            #   缓存,key 是 cookie 指纹 —— 同一个号连查三次只有第一次打到桩上,
            #   后两次读的是第一份缓存。不清的话三条断言其实在测同一个返回值,
            #   "被锁 ⇒ critical" 与 "短 reason 保留" 永远看到第一次的 E×500。
            _pa32._QUOTA_CACHE.clear()
            _qi_cap32_state["q"] = {"ok": False, "reason": "E" * 500}
            _byk32d = {c["key"]: c
                       for c in _ph32.run_checks(_db32i, _st_cap32)["checks"]}
            check("★ 配额查询失败的超长 reason 被截断"
                  "(`or ''[:60]` 那种写法切片永不生效)",
                  _byk32d["capacity"]["message"].count("E") <= 60,
                  len(_byk32d["capacity"]["message"]))
            check("截断后仍保留 reason 开头(看得清是什么错)",
                  "E" * 20 in _byk32d["capacity"]["message"],
                  _byk32d["capacity"]["message"][:80])
            check("探针失败仍然放行(闸门自己抖不许把整条链带崩)",
                  _byk32d["capacity"]["ok"] is True)
            _pa32._QUOTA_CACHE.clear()
            _qi_cap32_state["q"] = {"ok": True, "blocked": True,
                                    "reason": "B" * 500}
            _byk32e = {c["key"]: c
                       for c in _ph32.run_checks(_db32i, _st_cap32)["checks"]}
            check("★ 写能力被锁的超长 reason 也被截断(同款笔误第二处)",
                  _byk32e["capacity"]["message"].count("B") <= 80,
                  len(_byk32e["capacity"]["message"]))
            check("被锁 ⇒ 判坏且级别 critical",
                  _byk32e["capacity"]["ok"] is False
                  and _byk32e["capacity"]["level"] == "critical")
            # 对照:短 reason 原样保留(修复没把"截断"扩大成"丢弃"）
            _pa32._QUOTA_CACHE.clear()
            _qi_cap32_state["q"] = {"ok": False, "reason": "超时"}
            _byk32f = {c["key"]: c
                       for c in _ph32.run_checks(_db32i, _st_cap32)["checks"]}
            check("短 reason 完整保留(截断上限不是'只看前几个字')",
                  "配额查询失败(超时)" in _byk32f["capacity"]["message"],
                  _byk32f["capacity"]["message"][:80])
        finally:
            _bd32.quota_info = _real_qi_h32

    # ---------- (10) 心跳修复:db.get 用错键 ⇒ last_run_at 冻结 ----------
    with get_session_factory()() as _db32j:
        _db32j.query(_JH32).filter_by(job_id="smoke32beat").delete()
        _db32j.commit()
    try:
        _sch32._beat("smoke32beat")
        _sch32._beat("smoke32beat")      # 旧实现第二次必撞 UNIQUE
        with get_session_factory()() as _db32k:
            _rows32 = _db32k.scalars(_sel32(_JH32).where(
                _JH32.job_id == "smoke32beat")).all()
            check("★ 心跳连打两次只有一行(旧实现第二次撞 UNIQUE 被吞)",
                  len(_rows32) == 1, f"{len(_rows32)} 行")
            _t_before32 = _rows32[0].last_run_at
        import time as _time32
        _time32.sleep(1.1)
        _sch32._beat("smoke32beat")
        with get_session_factory()() as _db32l:
            _t_after32 = _db32l.scalars(_sel32(_JH32).where(
                _JH32.job_id == "smoke32beat")).first().last_run_at
            check("心跳时间被刷新(冻结的 last_run_at 会让所有作业被误判停滞)",
                  _t_after32 > _t_before32, f"{_t_before32} → {_t_after32}")
            # 按 job_id 查得到(新加的自检项依赖它)
            _found32 = _db32l.scalars(_sel32(_JH32).where(
                _JH32.job_id == "smoke32beat")).first()
            check("按 job_id 能查到心跳行(db.get 传字符串永远查不到)",
                  _found32 is not None)
    finally:
        with get_session_factory()() as _db32m:
            _db32m.query(_JH32).filter_by(job_id="smoke32beat").delete()
            _db32m.commit()

    # ---------- (11) 自检作业必须接进调度(假接线自查:三方都在) ----------
    # ★ JOBS 是 tuple of tuple,`"panhealth" in JOBS` 恒为 False ——
    #   成员是作业元组不是字符串(实测第一版就这么写的,永远绿不了)
    check("panhealth 作业已注册(JOBS/间隔/handler 三方缺一不可)",
          any(j[0] == "panhealth" for j in _sch32.JOBS)
          and "panhealth" in _sch32._JOB_INTERVALS
          and "panhealth" in _sch32._HANDLERS)
    check("新配置项都有读取点(扫零引用是假配置的自查手段)",
          _pb32.quota_state.__doc__ is not None
          and "pan_space_recheck_h" in open("config/settings.py", encoding="utf-8").read())

    print("\n=== 33. 高延迟线路的三层改造(2026-10-20:形状闸/App 路线/预拨隧道)===")
    # ★ 由来:#1 号走的代理 **TCP 连得上(0.1s)、CONNECT 拨号要 6~14s**,
    #   成功率约 40%,6 次采样里 3 次是"回了 200 但隧道死的"(客户端发
    #   ClientHello 后 45s 一个字节不回)。养号实测 zh1 七次 browse 只成一次。
    #   用户明确:没有低延迟线路可用,**要代码克服**。
    #   三层改造各锁一段:①素材形状闸(别拿坏地址白烧账号额度)
    #   ②App 路线分流(慢线路上少开几十条连接)③隧道池+首字节看门狗
    import socket as _sk33
    import threading as _th33
    import time as _t33

    import app.infra.http as _http33
    import app.infra.proxy_bridge as _pb33
    from app.adapters.base import WarmAction as _WA33
    from app.adapters.zhihu import ZhihuAdapter as _ZA33
    from app.services.warmer import url_shape_ok as _shape33

    # ---------------- ① 形状闸:只卡"路径认不出来",**不卡 id 长度** ----------------
    #   ⚠️ 2026-10-21 实测推翻了我 10-20 的规格:知乎回答 id 有 10 位老号和
    #   19 位新版雪花 id 两种(`/answer/2086212542125314845` 实测 200+正文),
    #   专栏 `/p/` 也有 8/9/11/19 位。**拿长度当判据 = 拿猜的规格当门**,
    #   上一版把 32 条合法回答毙了,可用素材从 91 砍到 31。
    for _u33, _pf33, _want33, _why33 in (
            ("https://www.zhihu.com/answer/192629400", "zhihu", True,
             "9 位回答 id 合法"),
            ("https://www.zhihu.com/question/1/answer/123456", "zhihu", True,
             "6 位短 id 也合法(老回答)"),
            ("https://www.zhihu.com/answer/2086212542125314845", "zhihu", True,
             "19 位雪花 id 也是**合法回答**(实测 200+正文,别拿长度毙它)"),
            ("https://www.zhihu.com/answer/3143518138", "zhihu", True,
             "10 位老回答 id 合法"),
            ("https://zhuanlan.zhihu.com/p/1915367856540980466", "zhihu", True,
             "专栏 19 位合法"),
            ("https://zhuanlan.zhihu.com/p/667504569", "zhihu", True,
             "专栏 9 位也合法(长度同样不卡)"),
            ("https://tieba.baidu.com/p/123456789", "tieba", True,
             "没量过形状的平台恒放行(不猜)")):
        check(f"形状闸:{_why33}", _shape33(_pf33, _u33) is _want33, _u33[-28:])
    check("形状闸:认不出路径的 URL 不放行(people 主页/pin 动态没有内容本体)",
          _shape33("zhihu", "https://www.zhihu.com/people/somebody") is False
          and _shape33("zhihu", "https://www.zhihu.com/pin/2091524344233059542") is False)

    # ---------------- ② App 路线分流:何时先打 API、何时只走浏览器 ----------------
    _zh33 = _ZA33()

    class _Acc33:
        platform = "zhihu"
        id = 0

    class _Ctx33:
        def __init__(self, proxy_url=""):
            self.proxy_url = proxy_url

    class _Resp33:
        def __init__(self, code, data, boom):
            self.status_code = code
            self._data = data
            self._boom = boom

        def json(self):
            if self._boom:
                raise ValueError("not json")
            return self._data

    _c33 = {"api": 0, "web": 0, "web_ok": True, "spec": (200, {}, False),
            "proxy": "", "urls": []}

    def _via33(ctx, method, url, **kw):
        _c33["api"] += 1
        _c33["urls"].append(url)
        code, data, boom = _c33["spec"]
        return _Resp33(code, data, boom)

    class _Sess33:
        def read_page(self, url, scrolls=2, **kw):
            _c33["web"] += 1
            return _c33["web_ok"]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    _orig_via33 = _http33.request_via
    _orig_open33 = _browser_mod.open_session
    _orig_cred33 = _cred_mod.credential_of
    _http33.request_via = _via33
    _browser_mod.open_session = lambda *a, **k: _Sess33()
    _cred_mod.credential_of = lambda a, k: "z_c0=fake"
    _zh33._try_ctx = lambda a: _Ctx33(_c33["proxy"])

    def _run33(proxy, url, api=None, web_ok=True):
        _c33.update({"api": 0, "web": 0, "web_ok": web_ok,
                     "spec": api or (200, {}, False), "proxy": proxy, "urls": []})
        return _zh33.warm(_Acc33(), _WA33(kind="browse", url=url))

    try:
        _ans33 = "https://www.zhihu.com/answer/192629400"
        # 挂代理 + 回答 → 一条 api 就读完,**不开浏览器**(慢线路上这是最大省)
        _ok = _run33("http://u:p@1.2.3.4:8080", _ans33,
                     api=(200, {"content": "正文"}, False), web_ok=False)
        check("代理号先走 App 路线:一条 api/v4/answers 就够,不开浏览器",
              _ok is True and _c33["api"] == 1 and _c33["web"] == 0
              and _c33["urls"][0].endswith("/api/v4/answers/192629400"),
              f"ok={_ok} api={_c33['api']} web={_c33['web']}")
        # 本机出口的号**仍先走浏览器**(页面 PV 比 API 读取更真)
        _ok = _run33("", _ans33, web_ok=True)
        check("本机出口仍先走浏览器(App 路线只是给慢线路的补丁,不是替代)",
              _ok is True and _c33["api"] == 0 and _c33["web"] == 1,
              f"ok={_ok} api={_c33['api']} web={_c33['web']}")
        # 专栏即使在代理上也不试 API(x-zse 签名,打必 403 = 白烧一次拨号)
        _ok = _run33("http://u:p@1.2.3.4:8080",
                     "https://zhuanlan.zhihu.com/p/1915367856540980466",
                     web_ok=True)
        check("专栏不试 App 路线(要 x-zse 签名,打了也是 403 = 白烧拨号)",
              _ok is True and _c33["api"] == 0 and _c33["web"] == 1,
              f"ok={_ok} api={_c33['api']} web={_c33['web']}")
        # 403/404 是确定性拒绝 → **不重试**(重试只是把 25s 预算烧光)
        _ok = _run33("http://u:p@1.2.3.4:8080", _ans33,
                     api=(403, {}, False), web_ok=True)
        check("App 路线 403 不重试(确定性拒绝,换几次都一样)",
              _ok is True and _c33["api"] == 1 and _c33["web"] == 1,
              f"ok={_ok} api={_c33['api']} web={_c33['web']}")
        # 200 但是空壳 ⇒ 不算读到(那就是空转),重试两次后回落浏览器
        _ok = _run33("http://u:p@1.2.3.4:8080", _ans33,
                     api=(200, {"code": 0}, False), web_ok=False)
        check("App 路线空壳 200 不算成功(重试 2 次后回落浏览器,仍失败就如实 False)",
              _ok is False and _c33["api"] == 2 and _c33["web"] == 1,
              f"ok={_ok} api={_c33['api']} web={_c33['web']}")
        # ★ 2026-10-20 实测知乎的两种 200,判据必须分开:
        #   ①「只给元数据不给正文」= 平台授权策略,请求**确实打到了**,算读到;
        #   ②「{"error": …}」= 平台明说不给(need_login / 风控),不算。
        #   拿 content 当唯一判据会把 ① 误杀成失败,再白烧 25~50s 赌浏览器。
        _ok = _run33("http://u:p@1.2.3.4:8080", _ans33,
                     api=(200, {"author": {"name": "x"},
                                "answer_type": "normal", "id": 1}, False),
                     web_ok=False)
        check("App 路线 200 只给元数据(无正文)也算读到 —— 那是平台授权,不是没读到",
              _ok is True and _c33["api"] == 1 and _c33["web"] == 0,
              f"ok={_ok} api={_c33['api']} web={_c33['web']}")
        _ok = _run33("http://u:p@1.2.3.4:8080", _ans33,
                     api=(200, {"error": {"need_login": True, "code": 40353}}, False),
                     web_ok=True)
        check("App 路线 200 带 error(need_login)不算读到 —— 平台明说不给,不能算绿",
              _ok is True and _c33["api"] == 2 and _c33["web"] == 1,
              f"ok={_ok} api={_c33['api']} web={_c33['web']}")
    finally:
        _http33.request_via = _orig_via33
        _browser_mod.open_session = _orig_open33
        _cred_mod.credential_of = _orig_cred33

    # ---------------- ③ 预拨隧道池:过期/已死的连接绝不能发给浏览器 ----------------
    # ★ 桩打在**最底层**(create_connection + 读响应头),不去替换 `_dial`:
    #   把 `_dial` 整个换掉的话,"关池后不再拨号"这类**早退逻辑就变成了
    #   测试自己写的一段代码**,怎么改都绿(第 ⑬ 条:假接线的一种)。
    _orig_conn33 = _pb33.socket.create_connection
    _orig_head33 = _pb33._read_head
    _made33: list[tuple] = []

    def _fake_conn33(addr, timeout=None):
        a, b = _sk33.socketpair()
        _made33.append((a, b))
        return a

    _pb33.socket.create_connection = _fake_conn33
    _pb33._read_head = lambda sock, limit=0: (
        b"HTTP/1.1 200 Connection Established\r\n\r\n")
    _pool33 = _pb33._TunnelPool(("127.0.0.1", 1), "Basic x")
    _junk33 = []          # 造完的场景连接,统一在 finally 里关
    try:
        _pool33.prewarm(["a:443"], n=2)
        for _ in range(200):
            if _pool33.stats()["pooled"].get("a:443", 0) >= 2:
                break
            _t33.sleep(0.01)
        check("预拨:后台先把隧道握好(等页面要连时池里已经有了)",
              _pool33.stats()["pooled"].get("a:443", 0) == 2
              and len(_made33) == 2, str(_pool33.stats()))
        # 同一 target 重复 prewarm 不超额(池有上限,不会攒一堆闲置连接)
        _pool33.prewarm(["a:443"], n=2)
        _t33.sleep(0.1)
        check("预拨不重复攒(已有 2 条就不再拨)",
              _pool33.stats()["pooled"].get("a:443", 0) == 2
              and len(_made33) == 2, str(_pool33.stats()))

        # 取用的那条必须真的出池(不是无限复用同一条)
        _got33 = _pool33.get("a:443")
        if _got33 is not None:
            _junk33.append(_got33)
        check("取用会真的出池(同一条隧道不会被发给两个连接)",
              _got33 is not None and _pool33.stats()["pooled"].get("a:443", 0) == 1,
              str(_pool33.stats()))

        # 过期隧道:躺太久的连接上游可能已掐掉,发出去就是一条必死的连接
        _stale33 = _sk33.socketpair()
        _junk33.extend(_stale33[1:])
        _pool33._pool.setdefault("b:443", []).append(
            (_stale33[0], _t33.time() - _pb33._TUNNEL_TTL - 1))
        _n33 = len(_made33)
        _pool33.get("b:443")
        check("过期隧道不发给浏览器(躺太久的上游可能已经掐了)",
              _stale33[0].fileno() == -1 and len(_made33) == _n33 + 1,
              f"stale_closed={_stale33[0].fileno() == -1}")

        # 池里的尸体:已关闭的 socket 发给浏览器 = 它直接报错,不是"重拨"
        #   ★ `_take` 是后进先出,所以要**先放活的、后放死的** —— 这样
        #     第一次 pop 拿到死的那条,才真的走到"丢弃尸体再往下取"。
        _live33 = _sk33.socketpair()
        _dead33 = _sk33.socketpair()
        _junk33.extend([_live33[1], _dead33[1]])
        _dead33[0].close()
        _pool33._pool["c:443"] = [(_live33[0], _t33.time()),
                                  (_dead33[0], _t33.time())]
        _picked33 = _pool33.get("c:443")
        check("池里的尸体连接被丢弃(不发一条已关闭的 socket 给浏览器)",
              _picked33 is _live33[0] and not _pool33.stats()["pooled"].get("c:443"),
              f"picked_live={_picked33 is _live33[0]} left={_pool33.stats()['pooled']}")

        _pool33.close()
        _n34 = len(_made33)
        check("关池后不再拨号(get 直接返回 None,不给关停中的桥添新连接)",
              _pool33.get("d:443") is None and len(_made33) == _n34,
              f"pooled={_pool33.stats()['pooled']} dial={len(_made33) - _n34}")
    finally:
        _pb33.socket.create_connection = _orig_conn33
        _pb33._read_head = _orig_head33
        for _pair33 in _made33:
            for _x33 in _pair33:
                try:
                    _x33.close()
                except OSError:
                    pass
        for _x33 in _junk33:
            try:
                _x33.close()
            except OSError:
                pass

    # ---------------- ④ 首字节看门狗:假隧道要立刻踹掉,不能挂到 goto 超时 -------
    #   ⚠️ `_pipe` 的等待是 `max(1.0, 预算 - 已用)`,所以最小值是 1s ——
    #      这里给 1.5s,断言"在预算附近就收摊",不是 4.5s 那种干等。
    _wa33, _wb33 = _sk33.socketpair()
    _t0_33 = _t33.time()
    _pb33._pipe(_wa33, _wb33, first_byte_timeout=1.5)
    _el33 = _t33.time() - _t0_33
    check("假隧道(握手后两边都不说话)被看门狗踹掉,不拖到浏览器超时",
          1.4 <= _el33 < 3.0, f"{_el33:.2f}s")

    # 真隧道:有数据流过就不该被踹(看门狗只看**首字节**,不看总时长)
    #   ⚠️ `_pipe` 收摊时会把两端都 close,所以它必须跑在后台线程里,
    #      主线程才能先把数据读出来。
    _wa34, _wb34 = _sk33.socketpair()

    def _echo34():
        _t33.sleep(0.05)
        try:
            _wb34.sendall(b"tls-hello")
        except OSError:
            pass

    _th33.Thread(target=_echo34, daemon=True).start()
    _th33.Thread(target=lambda: _pb33._pipe(_wa34, _wb34,
                                            first_byte_timeout=0.25),
                 daemon=True).start()
    _got34 = b""
    try:
        _wa34.settimeout(2.0)
        _got34 = _wa34.recv(64)
    except OSError:
        pass
    check("真隧道有数据流过就不受看门狗影响(只看首字节,不看总时长)",
          _got34 == b"tls-hello", repr(_got34))

    # ============ 第 34 组:控制台三平台总览(2026-10-21 用户工单)============
    #   用户原话:"但是没有显示别的平台啊,我们不是知乎微博贴吧三个平台自动发吗"
    #   —— 根因是**库里只有知乎账号档案**,贴吧/微博各 0 个号,而前端只渲染
    #   有号的平台,于是另两个平台"看起来像没做"。这一组盯三件事:
    #   ① 接口把三个平台**都**返回(0 号也要返回,那才是要显示的信息);
    #   ② PLATFORM_CAPS 不许说谎 —— 声称已接的,适配器里必须真有实现;
    #   ③ 页面真的在调这个接口并渲染全部平台(不是源码里躺着一行)。
    print("\n=== 34. 控制台三平台总览(0 号平台也要显示出来)===")
    import inspect as _insp34

    from app.adapters.tieba import TiebaAdapter as _TBA34
    from app.adapters.weibo import WeiboAdapter as _WBA34
    from app.adapters.zhihu import ZhihuAdapter as _ZHA34
    # ★ 2026-10-22 M3:能力表已从 api/system.py 下沉到 services/overview.py
    #   (doctor 体检要复用同一份判断)。这里跟着改,别再从 API 层取。
    from app.services.overview import PLATFORM_CAPS as _CAPS34

    _ADAPTERS34 = {"tieba": _TBA34, "zhihu": _ZHA34, "weibo": _WBA34}
    check("能力表覆盖三个平台(少一个 = 那个平台在控制台上不存在)",
          set(_CAPS34) == {"tieba", "zhihu", "weibo"}, str(sorted(_CAPS34)))

    # ② ★ 防漂移:表里说"已接"的,适配器**自己的类**里必须真定义了方法。
    #    基类有占位实现,光看 `hasattr` 永远为真 —— 必须查 `__dict__`
    #    (第 ⑬ 条:文档/表格声称的能力要和代码对一遍)。
    for _plat34, _cls34 in _ADAPTERS34.items():
        _c34 = _CAPS34[_plat34]
        for _m34 in ("publish", "comment"):
            check(f"{_plat34}.{_m34}:能力表标已接,适配器类里真有实现"
                  f"(不是基类占位)", _m34 in _cls34.__dict__,
                  f"table={_c34[_m34]}")
        check(f"{_plat34}:指标回流能力与 probe 实现一致"
              f"(表说已接 ⇔ 适配器类里真覆写了 probe)",
              _c34["metrics"] == ("probe" in _cls34.__dict__),
              f"table={_c34['metrics']} own_probe={'probe' in _cls34.__dict__}")
        _src34 = _insp34.getsource(_insp34.getmodule(_cls34))
        check(f"{_plat34}:浏览器通道标注与代码一致"
              f"(走浏览器 ⇔ import app.infra.browser)",
              _c34["browser"] == ("app.infra.browser" in _src34),
              f"table={_c34['browser']} imports_browser="
              f"{'app.infra.browser' in _src34}")

    # ① ③ 真发一次请求 + 查页面:路由挂没挂、页面引没引,一次验完
    _client34 = TestClient(_pf.create_app())
    try:
        _r34 = _client34.get("/api/platforms")
        check("/api/platforms 返回 200", _r34.status_code == 200,
              f"HTTP {_r34.status_code}")
        _items34 = {i["platform"]: i for i in _r34.json().get("items", [])}
        check("三个平台都返回(★ 账号为 0 也不许缺 —— 那才是要显示的信息)",
              set(_items34) == {"tieba", "zhihu", "weibo"},
              str({k: v["accounts"] for k, v in _items34.items()}))
        # 前端逐个字段渲染,缺一个键页面上就是 "undefined"
        _need34 = {"platform", "name", "caps", "accounts", "accounts_usable",
                   "states", "source_posts", "targets", "warm_actions_24h",
                   "best_warm_level", "gaps", "capture_cmd"}
        for _p34, _it34 in _items34.items():
            check(f"{_p34}:渲染要用的键一个不缺(缺了页面上就是 undefined)",
                  _need34 <= set(_it34), str(sorted(_need34 - set(_it34))))
        # 0 号平台必须自带缺口说明 + 登记命令(否则人卡在"怎么补号")
        for _p34, _it34 in _items34.items():
            if _it34["accounts"] == 0:
                check(f"{_p34}:0 号时给出缺口说明和登记命令"
                      f"(不让人对着一张空卡片发呆)",
                      "缺账号" in _it34["gaps"]
                      and "login_capture.py" in _it34["capture_cmd"],
                      str(_it34["gaps"]))
        _pg34 = _client34.get("/")
        _html34 = _pg34.text
        check("控制台页面真的调 /api/platforms(不是源码里躺着没人用)",
              "/api/platforms" in _html34)
        check("页面有平台总览容器(#plats)", 'id="plats"' in _html34)
        _srcjs34 = _html34
        check("renderPlatforms 不过滤账号数为 0 的平台"
              "(再按 accounts 过滤 = 这次工单白做)",
              "renderPlatforms" in _srcjs34
              and ".map(p =>" in _srcjs34.split("function renderPlatforms")[-1]
              and ".filter(" not in _srcjs34.split(
                  "function renderPlatforms")[-1].split("function renderAccounts")[0],
              "")

        # ⑩ ★ 快捷操作的结果区(2026-10-22 用户工单:"点击一些功能全是显示的
        #   代码并没有显示应该显示的东西")。根因是处理器把接口 JSON 原样倒进
        #   `<pre id="out">`。这里钉三件事,防止哪天又回到"满屏花括号":
        check("结果区是卡片容器(<div id=out>),不是用来倒原始文本的 <pre>",
              'id="out"' in _html34
              and '<div id="out"' in _html34
              and '<pre id="out"' not in _html34,
              "")
        # ★ 判据要在**去掉注释**的源码上做:这一页的注释里写着"这里以前是
        #   `$("#out").textContent = JSON.stringify(r, ...)`",直接在原文上
        #   匹配 = 注释自己把断言判红(同一晚第 3 次踩这个坑)。
        import re as _re34

        _code34 = _re34.sub(r"(?m)^\s*//.*$", "", _html34)      # 整行注释
        _code34 = _re34.sub(r"/\*.*?\*/", "", _code34, flags=_re34.S)  # 块注释
        check("动作处理器不再把整个 JSON 原样贴到页面上",
              "textContent = JSON.stringify(r" not in _code34
              and "innerHTML = JSON.stringify" not in _code34
              and "textContent = JSON.stringify(" not in _code34,
              "代码里(不含注释)没有 JSON dump")
        _need_render34 = ["resHarvest", "resBridge", "resRewrite", "resWarm",
                          "resPlan", "resSurvival", "resPanHealth", "resGeneric"]
        _missing_render34 = [f for f in _need_render34
                             if f"function {f}(" not in _html34]
        check("每个操作都有专门的人话渲染函数(缺一个就退回 JSON dump)",
              not _missing_render34, str(_missing_render34))
        # ★ 自检脚本按**函数名**驱动:页面里改了名而自检没跟上 ⇒ 自检等于
        #   在测空气(这是"假绿"经典构型,所以两边名字必须对得上)。
        _chk34 = ROOT / "tools" / "check_console.py"
        _chk_src34 = (_chk34.read_text(encoding="utf-8", errors="replace")
                      if _chk34.exists() else "")
        _chk_missing34 = [f for f in _need_render34
                          if f not in _chk_src34]
        check("tools/check_console.py 覆盖了页面里全部渲染函数"
              "(自检脚本与页面名字不许脱钩)",
              _chk34.exists() and not _chk_missing34,
              f"文件在={_chk34.exists()} 缺={_chk_missing34}")
    finally:
        _client34.close()

    # ============ 第 35 组:桌面启动器(2026-10-21 原生窗口版)============
    #   用户工单:"不要在网页端打开,做成桌面的 exe"。
    #   启动器从"webbrowser.open 开浏览器 tab"改成 pywebview + WebView2
    #   原生窗口。这里盯五件容易回归的事:
    #   ① 错误页把原因当**纯文本**转义(异常文本能注入 script 就麻烦了);
    #   ② 错误页带「重试」「打开日志」—— 失败时给的是出路,不是死页;
    #   ③ _Service 只停**自己起的**服务(复用场景杀别人的服务 = 闯祸);
    #   ④ _port_busy 认得被占用的端口("不重起第二个服务"的地基);
    #   ⑤ ★ load_url 不抛异常 ≠ 加载成功:WebView2 浏览器进程死掉时它是
    #      **静默失败**(2026-10-21 实测两次:窗口永远停在"正在启动服务…",
    #      History 库空、matrix.log 零请求)。show_console/show_error 必须
    #      等 events.loaded(NavigationCompleted 才亮),等不到就走错误页 /
    #      记崩溃 —— 不许"返回 True 但什么都没做"。
    print("\n=== 35. 桌面启动器(pywebview 原生窗口,不开浏览器)===")
    import socket as _sk35
    import subprocess as _sp35

    import tools.desktop_launcher as _dl35

    check("启动器指向本机项目目录(写死的路径没漂移)",
          str(_dl35.PROJECT_DIR) == str(ROOT) and _dl35.PORT == 9006,
          f"{_dl35.PROJECT_DIR}:{_dl35.PORT}")

    _err35 = _dl35._error_page("<script>alert(1)</script>&\"'")
    check("错误页把原因当纯文本转义(异常/路径里的 < > & 不能变成标签)",
          "<script>alert" not in _err35 and "&lt;script&gt;" in _err35,
          "")
    check("错误页带「重试」和「打开日志」两个真能用的按钮"
          "(失败时给的是出路,不是死页)",
          "btn-retry" in _err35 and "btn-log" in _err35
          and "pywebview.api" in _err35)
    check("加载页明说「关闭窗口会同时停止服务」"
          "(别让人以为是最小化)",
          "关闭本窗口会同时停止服务" in _dl35._loading_page())

    # ③ 停服务前先看是不是自己起的 —— 用真子进程验,不是看代码长得像
    _sleep35 = None
    try:
        _sleep35 = _sp35.Popen(
            [str(_dl35.PYTHON_EXE), "-c", "import time; time.sleep(120)"])
        _svc35 = _dl35._Service()
        _svc35.proc = _sleep35
        _svc35.owns = False          # 复用别人的服务
        _svc35.stop()
        check("复用别人的服务时 stop() 不杀(owns=False)",
              _sleep35.poll() is None, f"poll={_sleep35.poll()}")
        _svc35.owns = True           # 自己起的
        _svc35.stop()
        _sleep35.wait(timeout=10)
        check("自己起的服务 stop() 真停(owns=True,窗口关闭=服务停止)",
              _sleep35.poll() is not None, f"rc={_sleep35.returncode}")
    finally:
        if _sleep35 is not None and _sleep35.poll() is None:
            _sleep35.kill()

    # ④ 9006 此刻可能被真服务占着,也可能空着 —— 两种情况都该认出"占用"
    _s35 = _sk35.socket()
    _s35.setsockopt(_sk35.SOL_SOCKET, _sk35.SO_REUSEADDR, 1)
    try:
        try:
            _s35.bind(("127.0.0.1", _dl35.PORT))
            _s35.listen(1)
        except OSError:
            pass                     # 被真服务占着,正好也是"占用"态
        check("_port_busy 认得出被占用的端口(不重起第二个服务的地基)",
              _dl35._port_busy())
    finally:
        _s35.close()

    # ⑤ ★ 静默失败探针:桩的形状照 pywebview 6.2.1 的真实 Window 打 ——
    #   load_url/load_html 都不抛(浏览器进程死时的表现),loaded 亮不亮
    #   由测试控制;wait(timeout)->bool 是 Event 的真实签名。
    class _FakeWin35:
        """假窗口:记录调用;loaded.wait 返回测试给的答案。"""

        def __init__(self, lights: bool) -> None:
            self.calls: list[tuple] = []
            self.destroyed = False
            _lights = lights

            class _Loaded:
                def __init__(self) -> None:
                    self.timeouts: list[float | None] = []

                def wait(self, timeout: float | None = None) -> bool:
                    self.timeouts.append(timeout)
                    return _lights

            self.events = type("_Events", (), {"loaded": _Loaded()})()

        def load_url(self, url: str) -> None:
            self.calls.append(("load_url", url))

        def load_html(self, html: str) -> None:
            self.calls.append(("load_html", html))

        def destroy(self) -> None:
            self.destroyed = True

    check("导航超时常量合理(控制台余量够本机,错误页更快收摊)",
          0 < _dl35.ERR_NAV_TIMEOUT < _dl35.NAV_TIMEOUT <= 60,
          f"nav={_dl35.NAV_TIMEOUT} err={_dl35.ERR_NAV_TIMEOUT}")

    # ⑧ 最后手段:Edge 应用窗口(WebView2 反复崩时还能有个能用的窗口)
    _edge35 = _dl35._find_edge()
    check("_find_edge 能找到 Edge(Windows 自带;找不到就是 None,不抛异常)",
          _edge35 is None or _edge35.exists(), str(_edge35))
    check("Edge 兜底用的是独立配置目录(不碰你日常浏览器的 cookie)",
          _dl35.EDGE_PROFILE.parent == ROOT / "data"
          and _dl35.EDGE_PROFILE.name == ".edge_app",
          str(_dl35.EDGE_PROFILE))
    # 换进程重启那条路 2026-10-22 已整体删除(打包版里新进程会静默死在
    # import webview),所以这里改成钉住"崩溃后同进程直接走 Edge"。
    check("不再有换进程重启的残留接线(_spawn_self/RELAUNCH_* 已删干净,"
          "半删会留下没人调的假分支)",
          not hasattr(_dl35, "_spawn_self")
          and not hasattr(_dl35, "RELAUNCH_MAX")
          and not hasattr(_dl35, "_relaunch_budget"), "已删除")

    # ⑨ 窗口壳的粘性记忆:本机 WebView2 反复崩,试出结果要记住 ——
    #   否则每次启动都要先白等十几秒 ×3 次才降级
    _sh35 = _dl35.SHELL_PREF_FILE
    _had_sh35 = _sh35.exists()
    _sh_text35 = _sh35.read_text(encoding="utf-8") if _had_sh35 else ""
    try:
        try:
            _sh35.unlink()
        except OSError:
            pass
        check("没记录过窗口壳时 _shell_pref 返回空串(不抛异常、不假装有结论)",
              _dl35._shell_pref() == "")
        _dl35._set_shell_pref("edge")
        check("窗口壳能记住(下次直接走能用的那个,不再白等 30 秒)",
              _dl35._shell_pref() == "edge")
    finally:
        if _had_sh35:
            _sh35.write_text(_sh_text35, encoding="utf-8")
        else:
            try:
                _sh35.unlink()
            except OSError:
                pass

    # ★ show_console 成功会把 "webview" 写进 data/.shell_pref ——
    #   2026-10-22 就是这条**测试污染**把生产结论从 edge 翻成了 webview,
    #   于是下一次真启动又去试原生窗口、又崩 12 秒。用完必须还原。
    _sh35b = _dl35.SHELL_PREF_FILE
    _had_sh35b = _sh35b.exists()
    _sh_text35b = _sh35b.read_text(encoding="utf-8") if _had_sh35b else ""
    try:
        # ★ 自己造场景:先清掉结论,否则"成功就记 webview"这条会随
        #   机器上已存的 edge 结论而红/绿不定(依赖前序状态 = flaky)
        try:
            _sh35b.unlink()
        except OSError:
            pass
        _app35 = _dl35._App()
        _win35 = _FakeWin35(lights=True)
        _app35.win = _win35
        _app35.show_console()
        check("show_console:loaded 亮 ⇒ 真的导航了,不弹错误页(正常路不受影响)",
              _win35.calls == [("load_url", _dl35.URL)]
              and not _app35._crashed,
              f"calls={_win35.calls}")
        check("show_console 成功 ⇒ 记下 webview 能用(下次直接用原生窗口)",
              _dl35._shell_pref() == "webview", _dl35._shell_pref())

        # ★ 但**不许**把已经记下的 edge 翻回 webview:原生窗口在本机是"偶发"
        #   崩,一次侥幸成功就翻回去 ⇒ 下次再崩 12 秒,来回横跳。
        _sh35b.write_text("edge", encoding="utf-8")
        _app35d = _dl35._App()
        _win35d = _FakeWin35(lights=True)
        _app35d.win = _win35d
        _app35d.show_console()
        check("已记成 edge 时,一次成功**不许**把结论翻回 webview"
              "(否则每次偶发成功都要再赌一次 12 秒崩溃)",
              _dl35._shell_pref() == "edge", _dl35._shell_pref())
    finally:
        if _had_sh35b:
            _sh35b.write_text(_sh_text35b, encoding="utf-8")
        else:
            try:
                _sh35b.unlink()
            except OSError:
                pass

    # B/C 会写 data/.webview_state(自愈标记)并点 5s 强制退出保险丝 ——
    # 用完必须还原、拆雷(测试不许给生产留痕迹)
    _spath35 = _dl35.STATE_FILE
    _had_state35 = _spath35.exists()
    _state_text35 = (_spath35.read_text(encoding="utf-8")
                     if _had_state35 else "")
    try:
        _app35b = _dl35._App()
        _app35b._start_returned = True     # 拆雷:否则 5s 后 os._exit(1)
        _win35b = _FakeWin35(lights=False)
        _app35b.win = _win35b
        _app35b.show_console()
        check("show_console:loaded 等不到亮(浏览器进程静默死亡)"
              "⇒ 走错误页,不许窗口永远停在「正在启动服务…」",
              [c[0] for c in _win35b.calls] == ["load_url", "load_html"]
              and "没加载出来" in _win35b.calls[1][1]
              and "重试" in _win35b.calls[1][1],
              f"calls={[c[0] for c in _win35b.calls]}")
        check("等 loaded 用的是带超时的 wait(不是一次性 is_set,"
              "也不是无限等 —— 会挂死启动线程)",
              _win35b.events.loaded.timeouts
              and _win35b.events.loaded.timeouts[0] == _dl35.NAV_TIMEOUT
              and _dl35.ERR_NAV_TIMEOUT in _win35b.events.loaded.timeouts,
              f"timeouts={_win35b.events.loaded.timeouts}")

        _app35c = _dl35._App()
        _app35c._start_returned = True     # 拆雷
        _win35c = _FakeWin35(lights=False)
        _app35c.win = _win35c
        _app35c.show_error("测试原因")
        check("show_error:错误页也静默失败 ⇒ 记 crashed + 关窗"
              "(这是自愈链的第一环,main 见到 crashed 就去开 Edge)",
              _app35c._crashed and _win35c.destroyed
              and _dl35._read_state().startswith("crashed"),
              f"crashed={_app35c._crashed} "
              f"destroyed={_win35c.destroyed} state={_dl35._read_state()!r}")

        # ⑥ ★ 配置目录"只换不删":五次崩溃全发生在"刚删过配置"的那次启动上,
        #   所以崩过之后必须换一个**没用过**的名字,而不是删掉重建。
        _probe35 = _dl35.STORAGE_BASE
        _spath35.write_text(f"ok:{_probe35}", encoding="utf-8")
        _pick_ok35 = _dl35._pick_storage()
        check("_pick_storage:上次干净退出 ⇒ 沿用同一份配置"
              "(localStorage 里的口令不丢)",
              _pick_ok35.name == _probe35 and _pick_ok35.is_dir(),
              f"state=ok:{_probe35} pick={_pick_ok35.name}")
        _spath35.write_text(f"crashed:{_probe35}", encoding="utf-8")
        _pick_new35 = _dl35._pick_storage()
        check("_pick_storage:上次崩着退 ⇒ 换一个没用过的目录,"
              "且**不删**旧目录(删一半的配置才是崩溃诱因)",
              _pick_new35.name != _probe35
              and not _pick_new35.exists()
              and (ROOT / "data" / _probe35).is_dir(),
              f"new={_pick_new35.name} old={_probe35} "
              f"旧目录还在={(ROOT / 'data' / _probe35).is_dir()}")

        # ⑦ WebView2 的 GPU 参数(本机三块显示适配器,不关 GPU 必崩)
        check("WebView2 参数里有 --disable-gpu,且**没有** "
              "--disable-software-rasterizer(后者会把渲染路径整个关死)",
              "--disable-gpu" in _dl35.WEBVIEW2_ARGS
              and "software-rasterizer" not in _dl35.WEBVIEW2_ARGS,
              _dl35.WEBVIEW2_ARGS)
        try:
            _dl35._tune_webview2()      # venv 里没 pywebview → 必须优雅跳过
            _tuned_ok35 = True
        except Exception:               # noqa: BLE001
            _tuned_ok35 = False
        check("_tune_webview2 在后端不可用时优雅跳过(不抛异常、不让启动失败)",
              _tuned_ok35)

        # ★ 漂移哨兵:pywebview 升级后源码里的替换点可能没了 —— 那时调参会
        #   静默跳过,GPU 崩溃又会回来。这里提前把"源码里还有没有锚点"钉住。
        _ec35 = next(iter(Path(os.environ.get("APPDATA", ".")).glob(
            "Python/Python3*/site-packages/webview/platforms/edgechromium.py")), None)
        if _ec35 is not None:
            _src35 = _ec35.read_text(encoding="utf-8", errors="replace")
            _anchor35 = ("props.AdditionalBrowserArguments = "
                         "'--disable-features=ElasticOverscroll'")
            check("pywebview 源码里仍能找到 WebView2 调参的替换点"
                  "(找不到 = 升级后 GPU 修复会静默失效)",
                  _anchor35 in _src35, str(_ec35))

        # ⑧ ★ 单实例(2026-10-22 用户反馈"一直错误"的根因链):
        #   程序在跑时再双击 → 第二个实例用同一份 Edge 配置开 --app= → Edge 把
        #   请求交接给已有浏览器进程后自己立刻退出 → proc.wait() 立刻返回 →
        #   启动器以为窗口关了 → **把服务停了**。所以必须只允许一个实例。
        import inspect as _inspect35

        _r1_35 = _dl35._acquire_single_instance()
        _r2_35 = _dl35._acquire_single_instance()     # 同名再要一次 → 必被判定"已存在"
        check("_acquire_single_instance:第二次必定拿不到(进程内同名互斥体"
              "也会置 ERROR_ALREADY_EXISTS),且失败不抛异常",
              isinstance(_r1_35, bool) and isinstance(_r2_35, bool)
              and not (_r1_35 and _r2_35),
              f"first={_r1_35} second={_r2_35}"
              f"(first=False 说明真有实例在跑,也算对)")

        check("互斥体名带 Local\\ 前缀(只在本登录会话唯一,不污染全局命名空间)",
              _dl35.MUTEX_NAME.startswith("Local\\"), _dl35.MUTEX_NAME)

        _hits35 = _dl35._find_app_windows()
        check("_find_app_windows:返回 list 且不抛异常(枚举窗口失败只能降级成"
              "「找不到窗口」,不许把启动搞死)",
              isinstance(_hits35, list)
              and all(isinstance(h, int) for h in _hits35), f"hits={_hits35}")

        _focus35 = _dl35._focus_existing()
        check("_focus_existing:没有窗口时返回 False(不许假装唤起成功)",
              isinstance(_focus35, bool) and (_focus35 == bool(_hits35)),
              f"focus={_focus35} hits={len(_hits35)}")

        # ⑨ 守卫顺序哨兵:靠"读源码位置"钉住,避免以后误挪位置让修复失效
        _main_src35 = _inspect35.getsource(_dl35.main)
        check("main():单实例判定必须发生在选配置目录/开窗口**之前**"
              "(晚了就已经开了第二个)",
              _main_src35.index("_acquire_single_instance()")
              < _main_src35.index("_pick_storage()")
              and _main_src35.index("_acquire_single_instance()")
              < _main_src35.index("webview.start"),
              "顺序 OK")

        # ★ 同上:只看**真的调用**,不看注释里提到的函数名(注释里写
        #   "不再 _spawn_self()" 会让字符串判据判红)。用 AST 取所有被调用的名字。
        import ast as _ast35b

        _calls35 = {n.func.id for n in _ast35b.walk(_ast35b.parse(_main_src35))
                    if isinstance(n, _ast35b.Call)
                    and isinstance(n.func, _ast35b.Name)}
        check("main():崩了之后走的是**同进程 Edge 兜底**,不是换进程重来"
              "(打包版里新进程会静默死在 import webview,用户只看到闪一下)",
              "_fallback_edge" in _calls35 and "_spawn_self" not in _calls35,
              f"main 里调用了={sorted(_calls35)}")

        _edge_src35 = _inspect35.getsource(_dl35._fallback_edge)
        # ★ 只看**代码**不看注释:上一次这里把注释里的 "proc.wait()" 也算成
        #   "还在用 proc.wait()" ⇒ 断言自己把自己判红(断言自身写错也是缺陷)。
        #   所以用 AST 只取 while 循环里真实出现的名字。
        import ast as _ast35

        _loops35 = [n for n in _ast35.walk(_ast35.parse(_edge_src35))
                    if isinstance(n, _ast35.While)]
        _names35: set[str] = set()
        for _w35 in _loops35:
            for _n35 in _ast35.walk(_w35):
                if isinstance(_n35, _ast35.Attribute):
                    _names35.add(_n35.attr)
                elif isinstance(_n35, _ast35.Name):
                    _names35.add(_n35.id)
        check("Edge 兜底守窗口不能只看 proc.wait():Edge 会把 --app= 交接给"
              "已有浏览器进程后自己立刻退出,只有 poll() 的话会在窗口还开着时"
              "把服务停掉(页面变「连不上服务」)",
              bool(_loops35)
              and "poll" in _names35
              and "_find_app_windows" in _names35
              and "wait" not in _names35,
              f"while 循环里用到的名字挑出相关项="
              f"{sorted(n for n in _names35 if n in ('poll', 'wait', '_find_app_windows'))}")
    finally:
        if _had_state35:
            _spath35.write_text(_state_text35, encoding="utf-8")
        else:
            try:
                _spath35.unlink()
            except OSError:
                pass

    # ============ 第 36 组:架构护栏(2026-10-22 审查后加的回归闸门)======
    #   审查发现的根因都是"同一个判据写好几份 / 层与层互相伸手"。这类缺陷
    #   改完很容易长回去,所以把"不许再出现"钉成断言:新增第二份判据即判红。
    print("\n=== 36. 架构护栏(判据单一来源 + 依赖方向 + import 卫生)===")

    def _py(rel: str) -> str:
        return (ROOT / rel).read_text(encoding="utf-8", errors="replace")

    # ① 盘链状态口径:字面量只允许出现在 pan_status.py 一处
    _status_src36 = _py("app/services/pan_status.py")
    _dup36: list[str] = []
    for _p36 in (ROOT / "app").rglob("*.py"):
        if _p36.name == "pan_status.py" or "__pycache__" in _p36.parts:
            continue
        _t36 = _p36.read_text(encoding="utf-8", errors="replace")
        if '("done", "reused")' in _t36 or "('done', 'reused')" in _t36:
            _dup36.append(str(_p36.relative_to(ROOT)))
        if '("pending", "failed", "space_short")' in _t36:
            _dup36.append(str(_p36.relative_to(ROOT)))
    check("「可用/待转存盘链」的状态字面量只在 pan_status.py 出现"
          "(别处再写一份 = 加新状态时必然漂移,页面与自检会互相打脸)",
          not _dup36 and 'USABLE_STATUSES = ("done", "reused")' in _status_src36,
          f"重复出现在={_dup36}")

    # ② 三个消费方必须真用同一份口径(不是"写着好看")
    _bridge_src36 = _py("app/services/pan_bridge.py")
    _health_src36 = _py("app/services/pan_health.py")
    _sys_src36 = _py("app/api/system.py")
    check("pan_bridge / pan_health / 控制台三处都走 pan_status 的口径",
          "from app.services.pan_status import" in _bridge_src36
          and "app.services.pan_status import" in _health_src36
          and "from app.services.overview import counts" in _sys_src36,
          "接线 OK")

    # ③ db 层不许再反向够 adapters(以前为绕循环在函数内 import 过)
    _db_src36 = _py("app/db/database.py")
    check("app/db 不再 import app.adapters(URL 规则已下沉到 app/urls.py)",
          "app.adapters" not in _db_src36 and "app.urls import" in _db_src36,
          "依赖方向 OK")

    # ④ 采集侧与迁移侧共用同一个 URL 归一函数(不是各写一份)
    _zhihu_src36 = _py("app/adapters/zhihu.py")
    check("知乎 URL 归一:采集侧与 db 迁移用的是 app/urls.py 里同一个函数",
          "from app.urls import zhihu_web_url" in _zhihu_src36
          and "zhihu_web_url(" in _db_src36
          and "def zhihu_web_url" in _py("app/urls.py"),
          "同源 OK")

    # ⑤ 存活聚合只有一份实现(以前 strategist 与 survival 各抄一遍)
    _stra36 = _py("app/services/strategist.py")
    _surv36 = _py("app/services/survival.py")
    check("存活数聚合只走 services/overview.alive_pair(不许再手写 case 表达式)",
          "alive_pair" in _stra36 and "alive_pair" in _surv36
          and "func.sum(case(" not in _surv36,
          "同源 OK")

    # ⑥ API 层不许再写**聚合/判断口径**(M3)。
    #    注意判据:列表接口(select(Model) + limit)留在 API 层是**刻意的** ——
    #    它做的是"读一页 + 序列化",没人要复用;真正会漂移的是 count/状态判断,
    #    所以这里只禁 `func.count(` / `.count()`,不禁列表读。
    #    (不许为了把"20 处 → 0"这个数字做下去而乱搬代码 —— 那是另一种假绿。)
    import re as _re36

    _api_dir36 = ROOT / "app" / "api"
    _agg36: list[str] = []
    for _p36 in _api_dir36.glob("*.py"):
        _s36 = _p36.read_text(encoding="utf-8", errors="replace")
        _s36 = _re36.sub(r"^\s*#.*$", "", _s36, flags=_re36.M)   # 先剥注释(第 ㊾ 条)
        if "func.count(" in _s36 or ".count()" in _s36:
            _agg36.append(_p36.name)
    check("API 层不再自己写聚合口径(count/状态判断已下移到 services/overview)",
          not _agg36, f"仍有聚合的文件={_agg36}")
    check("逐平台总览走 services/overview.platform_rows(API 只做序列化)",
          "def platform_rows" in _py("app/services/overview.py")
          and "platform_rows(db)" in _sys_src36,
          "接线 OK")

    # ⑦ 架构护栏:体检不是"报告",是要拦人的 —— 直接调用 arch_audit 的分析函数。
    #    不接进冒烟的话,这次理清了分层,下次谁 import 一下又长回去(纪律写文档=没落地)。
    import tools.arch_audit as _aa37

    _files37, _ = _aa37.load()
    _edges37 = _aa37.internal_edges(_files37)
    _cyc37 = _aa37.find_cycles(_edges37)
    _bad37 = _aa37.crossings(_files37)
    check("架构护栏:没有模块级循环依赖(arch_audit 真跑一遍,不是读报告)",
          not _cyc37, f"环={_cyc37[:3]}")
    check("架构护栏:没有越层 import(api→services→adapters→infra→db 单向)",
          not _bad37, f"越层={_bad37[:5]}")
    # 护栏自己不能是空的:拿一条已知非法边反验,否则哪天 ALLOWED_EDGES 被改成
    # 全放行,上面两条会永远绿 —— 那是假绿。
    _probe37 = {"app.infra.fake": type(
        "_F", (), {"imports": {"app.services.harvester"}, "module": "app.infra.fake"})()}
    check("架构护栏自检:infra→services 这种反向边必须被判为越层",
          len(_aa37.crossings(_probe37)) == 1,
          f"检出={_aa37.crossings(_probe37)}")
    check("架构护栏自检:允许的边(adapters→infra)不许误判",
          not _aa37.crossings({"app.adapters.zhihu": type(
              "_F", (), {"imports": {"app.infra.http"},
                         "module": "app.adapters.zhihu"})()}),
          "未误判")

    # ⑧ 函数内 import 卫生(2026-10-24 夜审第 2 轮):smoke main() 为此炸过
    #    两次 —— `from datetime import datetime` 写在 main() 靠后的组里,而
    #    前面几个组裸用 datetime ⇒ UnboundLocalError(Python 规则:名字一旦
    #    在函数里被绑定,整个函数都用局部那份,不管绑定语句在执行流的后面)。
    #    两类都钉死:① 先用后绑(真会炸)② 函数内 import 与顶层重名(冗余副本,
    #    给 ① 留温床)。判据全走 AST —— 注释里写什么都不算(第 ㊾ 条)。
    import ast as _ast38

    _SKIP38 = (_ast38.FunctionDef, _ast38.AsyncFunctionDef, _ast38.ClassDef,
               _ast38.Lambda, _ast38.ListComp, _ast38.SetComp,
               _ast38.DictComp, _ast38.GeneratorExp)

    def _own38(fn):
        """fn 自己的作用域节点(不进嵌套函数/类/lambda/推导式)。"""
        out = []

        def _visit(node):
            for ch in _ast38.iter_child_nodes(node):
                if isinstance(ch, _SKIP38):
                    continue
                out.append(ch)
                _visit(ch)

        for st in fn.body:
            if not isinstance(st, _SKIP38[:3]):
                out.append(st)
                _visit(st)
        return out

    def _targets38(t):
        """赋值目标里真正绑定的名字(Attribute/Subscript 的基名**不算**)。
        `random.random = lambda` 不绑定 `random` —— 第一版扫描器就在这误报。"""
        if isinstance(t, _ast38.Name):
            return {t.id}
        if isinstance(t, (_ast38.Tuple, _ast38.List)):
            s = set()
            for e in t.elts:
                s |= _targets38(e)
            return s
        if isinstance(t, _ast38.Starred):
            return _targets38(t.value)
        return set()

    def _binds38(node):
        names = set()
        if isinstance(node, _ast38.Import):
            names |= {a.asname or a.name.split(".")[0] for a in node.names}
        elif isinstance(node, _ast38.ImportFrom):
            names |= {a.asname or a.name.split(".")[0] for a in node.names}
        elif isinstance(node, _ast38.Assign):
            for t in node.targets:
                names |= _targets38(t)
        elif isinstance(node, _ast38.AugAssign):
            names |= _targets38(node.target)
        elif isinstance(node, _ast38.AnnAssign):
            if node.value is not None:
                names |= _targets38(node.target)
        elif isinstance(node, (_ast38.For, _ast38.AsyncFor)):
            names |= _targets38(node.target)
        elif isinstance(node, _ast38.With):
            for it in node.items:
                if it.optional_vars:
                    names |= _targets38(it.optional_vars)
        elif isinstance(node, _ast38.ExceptHandler):
            if node.name:
                names.add(node.name)
        elif isinstance(node, _ast38.NamedExpr):
            names |= _targets38(node.target)
        return names

    def _params38(fn):
        a = fn.args
        out = set()
        for g in (a.posonlyargs, a.args, a.kwonlyargs):
            out |= {arg.arg for arg in g}
        if a.vararg:
            out.add(a.vararg.arg)
        if a.kwarg:
            out.add(a.kwarg.arg)
        return out

    def _ub38(tree):
        """先用后绑的命中(真会炸 UnboundLocalError)。"""
        hits = []
        for fn in _ast38.walk(tree):
            if not isinstance(fn, (_ast38.FunctionDef, _ast38.AsyncFunctionDef)):
                continue
            own = _own38(fn)
            declared = set()
            for node in own:
                if isinstance(node, (_ast38.Global, _ast38.Nonlocal)):
                    declared |= set(node.names)
            first = {nm: fn.lineno for nm in _params38(fn)}   # 参数:调用即绑
            for node in own:
                for nm in _binds38(node):
                    first.setdefault(nm, node.lineno)
            for node in own:
                if (isinstance(node, _ast38.Name)
                        and isinstance(node.ctx, _ast38.Load)
                        and node.id in first and node.id not in declared
                        and node.lineno < first[node.id]):
                    hits.append(f"{fn.name}:{node.lineno}<{first[node.id]}")
        return hits

    def _dupe38(tree):
        """函数内 import 与模块顶层重名(冗余副本)。"""
        top = set()
        for node in tree.body:
            if isinstance(node, _ast38.Import):
                top |= {a.asname or a.name.split(".")[0] for a in node.names}
            elif isinstance(node, _ast38.ImportFrom):
                top |= {a.asname or a.name.split(".")[0] for a in node.names}
        out = []
        for fn in _ast38.walk(tree):
            if not isinstance(fn, (_ast38.FunctionDef, _ast38.AsyncFunctionDef)):
                continue
            for node in _own38(fn):
                if isinstance(node, (_ast38.Import, _ast38.ImportFrom)):
                    for a in node.names:
                        if (a.asname or a.name.split(".")[0]) in top:
                            out.append(f"{fn.name}:{node.lineno}")
        return out

    _ub_hits38: list[str] = []
    _dupe_hits38: list[str] = []
    for _d38 in ("app", "tools", "config", "tests"):
        for _f38 in (ROOT / _d38).rglob("*.py"):
            if "__pycache__" in _f38.parts:
                continue
            _tree38 = _ast38.parse(_f38.read_text(encoding="utf-8"))
            _ub_hits38 += [f"{_f38.name} {h}" for h in _ub38(_tree38)]
            _dupe_hits38 += [f"{_f38.name} {h}" for h in _dupe38(_tree38)]
    check("函数内 import 卫生:没有『先用后绑』(smoke main() 炸过两次的"
          " UnboundLocalError 构型 —— 函数里 import 过的名字,前面裸用就炸)",
          not _ub_hits38, f"命中={_ub_hits38[:5]}")
    check("函数内 import 不与模块顶层重名(冗余副本即温床,发现就删)",
          not _dupe_hits38, f"重复={_dupe_hits38[:5]}")
    # 护栏自己不能是空的:合成样例必须被抓到、安全样例不许误报 —— 否则哪天
    # 逻辑写错(遍历顺序/没算参数/把 Attribute 赋值当绑定)它就永远绿。
    check("import 护栏自检:缺陷样例判红 + 安全样例不误报(护栏不是假绿)",
          len(_ub38(_ast38.parse("def f():\n    print(x)\n    from a import x\n"))) == 1
          and len(_ub38(_ast38.parse("def f():\n    if c:\n"
                                     "        print(y)\n    y = 1\n"))) == 1
          and len(_dupe38(_ast38.parse(
              "from datetime import datetime\n"
              "def g():\n    from datetime import datetime\n"))) == 1
          and not _ub38(_ast38.parse(
              "import random\ndef f():\n"
              "    random.random = lambda: 0.99\n    random.seed(1)\n"))
          and not _dupe38(_ast38.parse(
              "import random\ndef f():\n"
              "    random.random = lambda: 0.99\n    random.seed(1)\n"))
          and not _ub38(_ast38.parse(
              "def f():\n    for _p in ('a', 'b'):\n"
              "        print(_p)\n    import app.platform as _p\n")),
          "自检 OK")

    # ============ 第 37 组: 控制台渲染键 ↔ 服务端返回键锚定(2026-10-24 夜审第 3 轮)============
    #   工具自己也会骗人。tools/check_console.py 的 SAMPLES 自称"照服务端
    #   return 抄的真实形状",本轮实测两处漂移 + 一个覆盖缺口:
    #     ① resPanHealth 样本的 summary 是编的格式(真实是
    #        "网盘自检:X/Y 项正常(盘链 N 条:…)"),还缺 n_bad/by_status;
    #     ② resBridge 样本缺真实条件键 quota_blocked;
    #     ③ resBridge 的 skipped 早退分支从未被喂过 —— 控制台上"配置缺失
    #        不是业务失败"那句人话,自检从来没跑到。
    #   第 34 组管"自检脚本与页面函数名不许脱钩";这一组补**键级**锚定,
    #   四个方向夹住:
    #     a 生产方向:页面读的键,服务端必须真返回(读了个不存在的键 =
    #        那个格子永远显示「—」,而且不报错 —— 最安静的假接线);
    #     b 保真方向:SAMPLES 的键必须真实存在(样本发明键 = 自检锚在虚构上);
    #     c 覆盖方向:页面读的每个键,SAMPLES 都必须有场景喂到;
    #     d 双向相等:样本键并集 == 真实键并集(防"样本少抄键"这个反方向)。
    #   真实键集来源:harvest/bridge(两条路径)/warm/sweep/panhealth 走
    #   **运行时真实调用**(离线桩);plan/rewrite 的 return 是 pipeline.py
    #   里的纯字面量,走 AST 静态提取(静态即真实,不需要跑 DB)。
    print("\n=== 37. 控制台渲染键 ↔ 服务端返回键锚定(自检样本不许漂移)===")
    import re as _re37

    _html37 = (ROOT / "web" / "console.html").read_text(encoding="utf-8",
                                                       errors="replace")

    # ---- 页面侧:ACT_RENDER 映射 + 每个渲染函数读了哪些 r.* 键 ----
    def _fn_src37(src: str, name: str) -> str:
        # 顶层函数以行首 "function " 分隔;取到下一个 function / const ACTS 为止
        # (最后一个 res* 函数后面紧跟 ACTS,不截断会把点击处理器的代码带进来)
        i = src.find(f"\nfunction {name}(")
        if i < 0:
            return ""
        j = src.find("\nfunction ", i + 1)
        k = src.find("\nconst ACTS", i + 1)
        end = len(src)
        for x in (j, k):
            if x > 0:
                end = min(end, x)
        return src[i:end]

    _ar_block37 = _html37.split("const ACT_RENDER")[1].split("};")[0]
    _render_map37 = dict(_re37.findall(r"(\w+)\s*:\s*(res\w+)\s*,", _ar_block37))
    check("ACT_RENDER 里 7 个操作都挂了人话渲染(没有静默退回 resGeneric)",
          len(_render_map37) == 7
          and "resGeneric" not in _render_map37.values()
          and len(set(_render_map37.values())) == 7, str(_render_map37))

    def _reads37(fn: str) -> set[str]:
        body = _fn_src37(_html37, fn)
        keys = set(_re37.findall(r"\br\.([A-Za-z_][A-Za-z0-9_]*)", body))
        keys |= set(_re37.findall(r'\br\["([^"]+)"\]', body))
        # resBridge 用 `const g = (k) => Number(r[k] || 0)` 间接读,动态
        # 下标要从 g("...") 调用点上取(只认字面量键,和代码里一致)
        keys |= set(_re37.findall(r'\bg\("([a-z_]+)"\)', body))
        return keys

    _reads_all37 = {fn: _reads37(fn) for fn in sorted(set(_render_map37.values()))}
    check("每个渲染函数都读得到键(提取器没落空 —— 空了说明页面改名了)",
          all(_reads_all37.values()) and len(_reads_all37) == 7,
          str({f: len(k) for f, k in _reads_all37.items()}))

    # ---- 真实键集:运行时(离线桩) ----
    _real37: dict[str, set[str]] = {}

    # harvest:适配器打桩打在真实调用点(harvester 模块级 get_adapter)。
    # 空结果也走完整 return(hit_rate 有 rows 兜底 "n/a"),且不写任何行。
    import app.services.harvester as _hv37

    class _EmptyAd37:
        def search(self, keywords, cookie="", limit=20, account=None,
                   pages=1, rn=20):
            return []

    _orig_ga37 = _hv37.get_adapter
    _hv37.get_adapter = lambda plat: _EmptyAd37()
    try:
        with get_session_factory()() as _db37h:
            from app.services.harvester import harvest as _harvest37

            _real37["resHarvest"] = set(_harvest37(
                _db37h, "tieba", ["smoke 网盘"], "", limit=3))
    finally:
        _hv37.get_adapter = _orig_ga37

    # bridge:**两条真实路径**都要采到键:早退形状 + 统计形状(含 quota_blocked)
    from app.db.models import PanLink as _PL37
    from app.services import pan_accounts as _pa37
    from app.services import pan_bridge as _pb37
    from config.settings import Settings as _S37

    with get_session_factory()() as _db37b:
        for _i in range(2):
            _db37b.add(_PL37(origin_url=f"https://pan.baidu.com/s/1smoke37{_i}",
                             kind="baidu", status="pending", src_pwd="abcd"))
        _db37b.commit()
        # 路径①:cookie 没配 → 整轮跳过的早退形状(pan_bridge.py 的另一个 return)
        _r37skip = _pb37.bridge_pending(
            _db37b, n=5, st=_S37(pan_baidu_cookie="", pan_quark_cookie=""))
        # 路径②:配额被挡 → 统计形状。判重层与配额查询都打桩(照第 31 组),
        # 每条链撞配额门返回 quota_hold,blocked 非空 ⇒ quota_blocked 落键
        from app.services import pan_library as _pl37
        from vendor import baidupan_transfer as _bd37

        _real_qi37 = _bd37.quota_info
        _real_sm37 = _pl37.share_manifest
        _bd37.quota_info = lambda ck, timeout=30.0: {
            "ok": True, "blocked": True, "reason": "空间不足(smoke37)"}
        _pl37.share_manifest = lambda *a, **kw: {
            "ok": False, "entries": [], "key": "", "reason": "smoke37 不打网络"}
        _pa37._QUOTA_CACHE.clear()
        try:
            _r37full = _pb37.bridge_pending(
                _db37b, n=5, kind="baidu",
                st=_S37(pan_baidu_cookie="smoke", pan_quark_cookie="",
                        pan_retry_max=5))
        finally:
            _bd37.quota_info = _real_qi37
            _pl37.share_manifest = _real_sm37
            _pa37._QUOTA_CACHE.clear()
        _db37b.query(_PL37).filter(
            _PL37.origin_url.like("%1smoke37%")).delete(synchronize_session=False)
        _db37b.commit()
    _real37["resBridge"] = set(_r37skip) | set(_r37full)
    check("bridge 两条路径采到的键不一样(早退形状 ≠ 统计形状,少采一条"
          " 就有一个分支的键锚不住)",
          set(_r37skip) != set(_r37full)
          and {"pending_left", "skipped"} <= set(_r37skip)
          and {"quota_blocked", "dead_rate", "saved_by_dedup"} <= set(_r37full),
          f"skip={sorted(_r37skip)} full={sorted(_r37full)}")

    # warm:warm_account 打桩(真养号会打网络),轮转/统计逻辑照旧真跑
    import app.services.warmer as _wm37

    _orig_wa37 = _wm37.warm_account
    _wm37.warm_account = lambda d, a, s=None: {"ok": True, "skipped": False}
    try:
        with get_session_factory()() as _db37w:
            _real37["resWarm"] = set(_wm37.warm_round(
                _db37w, _S37(warm_global_concurrent=1)))
    finally:
        _wm37.warm_account = _orig_wa37

    # sweep:三个协作者打桩成**真实形状**(check_post 活、maybe_feedback
    # 不回流、cluster_alert 空),组内对别人的帖零副作用;_refresh_target_stats
    # 真跑(只读重算)。cluster_alert 的 return 键另用 AST 钉死(见下)——
    # 桩的形状和真实形状不许一起漂(第 ⑰ 条)。
    import app.services.survival as _sv37

    _orig_cp37 = _sv37.check_post
    _orig_mf37 = _sv37.maybe_feedback
    _orig_ca37 = _sv37.cluster_alert
    _sv37.check_post = lambda db, post: (True, "")
    _sv37.maybe_feedback = lambda db, post: False
    _sv37.cluster_alert = lambda db: {"clusters": {}, "alert": False}
    try:
        with get_session_factory()() as _db37s:
            _real37["resSurvival"] = set(_sv37.sweep(_db37s, limit=5))
    finally:
        _sv37.check_post = _orig_cp37
        _sv37.maybe_feedback = _orig_mf37
        _sv37.cluster_alert = _orig_ca37

    # pan-health:API 走 tick,tick 原样返回 run_checks 的字典(只加告警
    # 记账),所以采 run_checks 的键即真实。空 cookie 时全离线(容量那条
    # 短路、其余只读库/配置)。
    from app.services.pan_health import run_checks as _rc37

    with get_session_factory()() as _db37p:
        _real37["resPanHealth"] = set(_rc37(
            _db37p, _S37(pan_baidu_cookie="", pan_quark_cookie="")))

    # ---- 真实键集:AST 静态(pipeline.py 的 return 是纯字面量)----
    import ast as _ast37

    _pipe37 = _ast37.parse(
        (ROOT / "app" / "api" / "pipeline.py").read_text(encoding="utf-8"))

    def _ret_keys37(fname: str) -> tuple[set[str], set[str]]:
        for _n in _ast37.walk(_pipe37):
            if isinstance(_n, _ast37.FunctionDef) and _n.name == fname:
                for _r in _ast37.walk(_n):
                    if isinstance(_r, _ast37.Return) and isinstance(
                            _r.value, _ast37.Dict):
                        top = {k.value for k in _r.value.keys
                               if isinstance(k, _ast37.Constant)}
                        items: set[str] = set()
                        for _v in _r.value.values:
                            for _sub in _ast37.walk(_v):
                                if isinstance(_sub, _ast37.Dict):
                                    items |= {k.value for k in _sub.keys
                                              if isinstance(k, _ast37.Constant)}
                        return top, items
        raise AssertionError(f"pipeline.py 里找不到 {fname} 的字面量 return")

    _pk37, _pi37 = _ret_keys37("plan")
    _rk37, _ri37 = _ret_keys37("rewrite")
    _real37["resPlan"] = _pk37
    _real37["resRewrite"] = _rk37
    check("plan/rewrite 的 return 字面量提得到键(AST 提取器没落空)",
          bool(_pk37) and bool(_rk37) and _pi37 == {
              "material_id", "account_id", "target_id", "slot", "score",
              "theta", "heuristic", "needs_confirm"} and not _ri37,
          f"plan={sorted(_pk37)} items={sorted(_pi37)} rewrite={sorted(_rk37)}")

    # cluster_alert 被桩成了 {"clusters", "alert"} —— 真实 return 的键必须
    # 就是这个集合,否则桩的形状会跟真实形状一起漂
    _sv_src37 = _ast37.parse(
        (ROOT / "app" / "services" / "survival.py").read_text(encoding="utf-8"))
    _ca_keys37: set[str] = set()
    for _n in _ast37.walk(_sv_src37):
        if isinstance(_n, _ast37.FunctionDef) and _n.name == "cluster_alert":
            for _r in _ast37.walk(_n):
                if isinstance(_r, _ast37.Return) and isinstance(
                        _r.value, _ast37.Dict):
                    _ca_keys37 |= {k.value for k in _r.value.keys
                                   if isinstance(k, _ast37.Constant)}
    check("cluster_alert 的 return 键就是 {clusters, alert}(桩按真实形状返)",
          _ca_keys37 == {"clusters", "alert"}, str(sorted(_ca_keys37)))

    # ---- SAMPLES 侧:结构 + 四个方向的锚定 ----
    import tools.check_console as _cc37

    _samples37 = _cc37.SAMPLES
    _bad_struct37 = [fn for fn, v in _samples37.items()
                     if not (isinstance(v, list) and v
                             and all(isinstance(c, tuple) and len(c) == 2
                                     and isinstance(c[0], dict) and c[1]
                                     for c in v))]
    check("SAMPLES 结构是 fn -> [(payload, words), ...](支持多场景)",
          not _bad_struct37, str(_bad_struct37))

    def _fed_keys37(fn: str) -> set[str]:
        return set().union(*[set(p) for p, _w in _samples37[fn]]) \
            if _samples37.get(fn) else set()

    # a 一一对应:页面 7 个渲染函数都有样本,且没有多余条目
    #   (多个 fn = 自检在测空气;少个 fn = 那个渲染函数从没被喂过)
    check("SAMPLES 条目与页面 ACT_RENDER 一一对应",
          set(_samples37) == set(_render_map37.values()),
          f"页面有、样本缺={set(_render_map37.values()) - set(_samples37)};"
          f"样本有、页面无={set(_samples37) - set(_render_map37.values())}")

    # b 生产方向:页面读的键,服务端必须真返回
    def _viol_ghost37(reads: set[str], real: set[str]) -> set[str]:
        return {k for k in reads if k not in real}

    _ghost37 = {fn: sorted(_viol_ghost37(ks, _real37.get(fn, set())))
                for fn, ks in _reads_all37.items()}
    _ghost37 = {fn: ks for fn, ks in _ghost37.items() if ks}
    check("★ 页面读的每个键,服务端都真的返回(读了个不存在的键 = 那个格子"
          "永远显示「—」,而且不报错 —— 最安静的假接线)",
          not _ghost37, str(_ghost37))

    # c 保真方向:SAMPLES 不许发明键
    def _viol_invent37(payload: set[str], real: set[str]) -> set[str]:
        return payload - real

    _invented37: dict[str, list[str]] = {}
    for fn, cases in _samples37.items():
        for ci, (payload, _w) in enumerate(cases):
            extra = _viol_invent37(set(payload), _real37.get(fn, set()))
            if extra:
                _invented37[f"{fn}#{ci + 1}"] = sorted(extra)
    check("SAMPLES 的键都真实存在(样本发明键 = 自检锚在虚构形状上)",
          not _invented37, str(_invented37))

    # d 覆盖方向:页面读的每个键,都有场景喂到
    _unfed37 = {fn: sorted(ks - _fed_keys37(fn))
                for fn, ks in _reads_all37.items()}
    _unfed37 = {fn: ks for fn, ks in _unfed37.items() if ks}
    check("页面读的每个键都有 SAMPLES 场景喂到(读了的键没喂过 = 那个分支的"
          "自检从来没跑过 —— 本轮 resBridge 的 skipped 早退与 quota_blocked"
          "就是这样漏掉的)", not _unfed37, str(_unfed37))

    # e 双向相等:样本键并集 == 真实键并集(防"样本少抄键"的反方向漂移)
    _drift37 = {fn: sorted(_fed_keys37(fn) ^ _real37.get(fn, set()))
                for fn in _samples37}
    _drift37 = {fn: ks for fn, ks in _drift37.items() if ks}
    check("SAMPLES 键并集与真实返回键并集**相等**(少抄/多抄都算漂移)",
          not _drift37, str(_drift37))
    # plan 的计划项键也要相等(AST items vs 样本 plans[0])
    _pi_sample37 = set()
    for _p, _w in _samples37.get("resPlan", []):
        for _it in (_p.get("plans") or []):
            _pi_sample37 |= set(_it)
    check("resPlan 样本的计划项键与 pipeline.plan 字面量一致",
          _pi_sample37 == _pi37, f"样本={sorted(_pi_sample37)} 真实={sorted(_pi37)}")

    # ---- 护栏自带反验:判据自己写错就等于没有(第 ⑯ 条)----
    check("锚定护栏自检:发明键/幽灵键判据抓得到合成缺陷,安全输入不误报",
          _viol_invent37({"no_such_key", "total"}, {"total", "done"})
          == {"no_such_key"}
          and _viol_ghost37({"total", "ghost_key"}, {"total", "done"})
          == {"ghost_key"}
          and _viol_invent37({"total"}, {"total", "done"}) == set()
          and _viol_ghost37({"total"}, {"total", "done"}) == set(),
          "自检 OK")

    # ---- 页面**加载面板**锚定(2026-10-24 夜审第 5 轮)----
    # 上面 7 个 res* 是**动作结果**(读 r.*,提取器全自动);页面加载时还有
    # 6 个渲染函数(renderCards/Accounts/Jobs/Alerts/Tasks/Posts)读的是
    # d./a./j./t./p. —— 第 3 轮的 r.* 提取器覆盖不到,一直没锚过。
    # 本轮逐个核对(键清单从 console.html 人工抄),方向锁**服务器侧**:
    # 服务器改键名/删键 ⇒ 断言红;页面新增读取不在清单内 = 已知局限
    # (与 res* 的全自动提取互补,写进日志不假装完美)。
    # tasks/posts 先播最小行:items 为空时 item 键验不到 —— "读了没喂过"
    # 和第 3 轮 resBridge 漏掉 skipped 分支是同一种盲区。
    from fastapi.testclient import TestClient as _TC37

    _PANELS37 = [
        ("renderCards", "/api/dashboard",
         {"counts", "accounts", "matrix", "isolation_problems", "bandit"},
         None,
         {"counts": {"source_posts", "pan_links", "pan_done",
                     "materials_pending", "tasks_pending",
                     "published", "alive"},
          "accounts": {"usable", "wait", "human", "shadowed"},
          "matrix": {"accounts", "proxies_ready", "proxies"}}),
        # ★ 2026-10-25:账号表格加了「出口 IP / 分层 / 启停」三列(多号管理),
        #   新读的键必须一起锚住 —— 否则服务器哪天把 proxy_url 改名,
        #   那一列会永远显示"本机出口"(把人吓去看风控,其实是接口改键了)
        ("renderAccounts", "/api/accounts", set(),
         {"id", "platform", "label", "domain", "state", "warm_level",
          "can_post", "in_cooldown", "consistency",
          "proxy_url", "proxy_warmed_up", "enabled", "tier", "daily_cap",
          "proxy_healthy",
          # ★ 2026-10-31 账号卡片改版:卡片要显示人格/UID/上次养号/上次发帖/
          #   冷却截止/预热截止 —— 这些键页面真在读,必须一起锚住
          "personas", "platform_uid", "last_warm_at", "last_post_at",
          "cooldown_until", "warmup_until"}, None),
        # ★ 2026-10-25:出口池面板(renderProxies)也纳入锚定。干净运行里可能
        #   一条出口都没有(第 38 组才建),所以 item 键这轮验不到 —— 但顶层键
        #   缺了正是"整块面板空白还不报错"那种坏法。
        ("renderProxies", "/api/proxies", {"items", "bound", "free", "ready"},
         {"id", "url", "kind", "healthy", "fail_count", "bound_accounts",
          "bound_platforms", "bound_count", "bound_account_id", "bound_label",
          "warmed_up", "warmup_left_h"}, None),
        # ★ 2026-10-25:网盘账号池面板。干净运行里池子是空的(第 39 组才建),
        #   item 键这一轮验不到 —— 但 title/note 用的 summary/pending 是
        #   **每个盘型一个子字典**,键名改了页面会显示 0 个号还不报错。
        ("renderPanAccounts", "/api/pan/accounts", {"total", "items", "note"},
         {"id", "kind", "label", "masked", "n_keys", "enabled", "blocked",
          "blocked_reason", "quota_left_h", "quota_total_h", "used_pct",
          "done_count", "fail_count"},
         {"summary": {"baidu", "quark", "xunlei"},
          "pending": {"baidu", "quark", "xunlei"}}),
        ("renderJobs", "/api/jobs", {"items", "stalled_count"},
         {"job", "expect_min", "last_run_at", "stalled", "gap_min"}, None),
        ("renderAlerts", "/api/alerts?active_only=true", {"items"},
         {"level", "kind", "key", "message", "count", "last_at"}, None),
        ("renderTasks", "/api/tasks?limit=20", {"items"},
         {"id", "account_id", "material_id", "status", "scheduled_at",
          "fail_reason"}, None),
        ("renderPosts", "/api/posts?limit=20", {"items"},
         {"id", "platform", "url", "alive", "death_reason", "feedback_at",
          "published_at"}, None),
    ]

    import app.platform as _pf37

    _client37b = _TC37(_pf37.create_app())
    try:
        with get_session_factory()() as _db37p:
            from app.db.models import Account as _AC37p
            from app.db.models import Alert as _AL37p
            from app.db.models import Material as _M37p
            from app.db.models import PublishTask as _PT37p
            from app.db.models import PublishedPost as _PP37p

            _acc37p = _db37p.query(_AC37p).first()
            _mat37p = _db37p.query(_M37p).first()
            _seed37: list[int] = []
            if _acc37p is not None and _mat37p is not None:
                _t37 = _PT37p(material_id=_mat37p.id,
                              account_id=_acc37p.id, status="pending")
                _db37p.add(_t37)
                _db37p.flush()
                _p37 = _PP37p(account_id=_acc37p.id, platform="tieba",
                              url="https://tieba.baidu.com/p/3700000001",
                              tid="3700000001", alive=True)
                _db37p.add(_p37)
                _db37p.commit()
                _seed37 = [_p37.id, _t37.id]
            # 告警也播一条(干净运行里可能一条都没有,item 键就验不到)
            if not _db37p.query(_AL37p).count():
                _db37p.add(_AL37p(kind="smoke_panel", key="panel37",
                                  message="冒烟面板锚定播种", level="warning"))
                _db37p.commit()
                _seed37.append(-1)
            for _fn37, _path37, _top37, _item37, _nest37 in _PANELS37:
                _r37 = _client37b.get(_path37)
                check(f"面板 {_fn37}:{_path37} 返回 200",
                      _r37.status_code == 200, f"HTTP {_r37.status_code}")
                if _r37.status_code != 200:
                    continue
                _j37 = _r37.json()
                _items37 = (_j37 if isinstance(_j37, list)
                            else (_j37.get("items") or []))
                _miss37 = sorted(_top37 - (set(_j37) if isinstance(_j37, dict)
                                           else set()))
                for _nk37, _sub37 in (_nest37 or {}).items():
                    _nv37 = ((_j37.get(_nk37) if isinstance(_j37, dict) else None)
                             or {})
                    _miss37 += sorted(_sub37 - set(_nv37))
                if _items37 and _item37:
                    _miss37 += sorted(_item37 - set(_items37[0]))
                check(f"面板 {_fn37}:页面读的键服务端都返回"
                      f"(缺了那个格子就永远显示 —,还不报错)",
                      not _miss37, str(_miss37))
            if _seed37:
                _db37p.query(_PP37p).filter(
                    _PP37p.id == _seed37[0]).delete(synchronize_session=False)
                _db37p.query(_PT37p).filter(
                    _PT37p.id == _seed37[1]).delete(synchronize_session=False)
                if -1 in _seed37:
                    _db37p.query(_AL37p).filter(
                        _AL37p.kind == "smoke_panel").delete(
                            synchronize_session=False)
                _db37p.commit()
    finally:
        _client37b.close()

    # ============ 38. 出口池 + 账号管理(2026-10-25 补 IP/多号功能)============
    # 锁的是控制台那两个新面板背后的**契约**(不是"页面能点"):
    # ① 代理口令是凭据 → 任何响应/列表都不许出现
    # ② 一 IP 每平台一号:同平台第二个号绑同一条出口 → 409;
    #    跨平台共用**放行**(2026-10-25 定准,绑定在号侧 Account.proxy_id)
    # ③ 换绑 = 改号侧一个字段,旧绑定结构性不可能残留
    # ④ 重复绑同一条不重置 48h 预热(点错一次白等两天是隐性副作用)
    # ⑤ 批量登记必须逐行报因,不许"整批 400"或静默丢行
    # 全是实跑时确认过的行为,不是"看起来对"。
    print("\n=== 38. 出口池/账号管理:添加 IP、一 IP 每平台一号、跨平台共用、换绑、测通、批量 ===")
    import app.infra.egress as _eg38

    _orig_ip38 = _eg38.egress_ip
    _client38 = _TC37(_pf37.create_app())
    try:
        _r38 = _client38.post("/api/proxies", json={
            "url": "http://smoke:smokepw@10.9.0.1:8080"})
        check("出口池:添加 IP 成功", _r38.status_code == 200
              and isinstance(_r38.json().get("id"), int), _r38.text[:90])
        _pid38 = _r38.json()["id"]
        check("★ 出口池:响应与列表里都不出现代理口令(与 cookie 同级的凭据)",
              "smokepw" not in _r38.text
              and "smokepw" not in _client38.get("/api/proxies").text,
              _r38.text[:90])
        check("出口池:列表真的带上了主机与端口(脱敏不是删掉)",
              "10.9.0.1:8080" in _r38.json().get("url", ""), _r38.text[:90])

        _r38 = _client38.post("/api/proxies", json={"url": "socks5://10.9.0.2:1080"})
        check("出口池:socks5 被拒且说得出原因(没装 pysocks,收下也连不通)",
              _r38.status_code == 400 and "socks" in _r38.text.lower(),
              _r38.text[:90])
        check("出口池:缺协议头被拒",
              _client38.post("/api/proxies",
                             json={"url": "10.9.0.2:8080"}).status_code == 400, "")

        _a38 = _client38.post("/api/accounts", json={
            "platform": "tieba", "label": "smoke_ip38a"}).json()
        _b38 = _client38.post("/api/accounts", json={
            "platform": "tieba", "label": "smoke_ip38b"}).json()
        check("账号管理:登记 2 个号", isinstance(_a38.get("id"), int)
              and isinstance(_b38.get("id"), int), f"{_a38} {_b38}")
        check("账号管理:平台写错被拒(不许静默登记一个养号/发帖都找不到的号)",
              _client38.post("/api/accounts",
                             json={"platform": "douyin",
                                   "label": "x"}).status_code == 400, "")

        _r38 = _client38.post(f"/api/proxies/{_pid38}/bind",
                              json={"account_id": _a38["id"]})
        check("出口池:绑定成功并进入预热期(预热在号侧,响应里是这个号的截止)",
              _r38.status_code == 200 and _r38.json().get("warmup_until"),
              _r38.text[:100])
        _r38 = _client38.post(f"/api/proxies/{_pid38}/bind",
                              json={"account_id": _b38["id"]})
        check("★ 一 IP 每平台一号:同平台绑第二个号 → 409(共用会连坐,不许静默改绑)",
              _r38.status_code == 409 and f"#{_a38['id']}" in _r38.text,
              f"HTTP {_r38.status_code} {_r38.text[:80]}")

        # ★ 跨平台共用放行(2026-10-25 定准):贴吧风控看不到知乎在干什么,
        #   全局一号一 IP 会把 IP 需求白白翻倍
        _z38 = _client38.post("/api/accounts", json={
            "platform": "zhihu", "label": "smoke_ip38z"}).json()
        _r38 = _client38.post(f"/api/proxies/{_pid38}/bind",
                              json={"account_id": _z38["id"]})
        check("★ 跨平台共用同一条出口放行(冲突判据=同平台)",
              _r38.status_code == 200, f"HTTP {_r38.status_code} {_r38.text[:80]}")
        _it38 = next((x for x in _client38.get("/api/proxies").json()["items"]
                      if x["id"] == _pid38), None)
        check("列表如实展示一条出口上的多个绑定(逐号带平台与预热)",
              _it38 is not None and _it38.get("bound_count") == 2
              and sorted(_it38.get("bound_platforms") or []) == ["tieba", "zhihu"],
              str(_it38)[:140])

        _pid38b = _client38.post("/api/proxies", json={
            "url": "http://smoke:smokepw@10.9.0.3:8080"}).json()["id"]
        _client38.post(f"/api/accounts/{_a38['id']}/proxy",
                       json={"url": "http://smoke:smokepw@10.9.0.3:8080"})
        from app.db.models import Account as _AC38
        from app.db.models import Proxy as _PX38

        with get_session_factory()() as _db38:
            # ★ 绑定在号侧:换绑 = 改 Account.proxy_id 一个字段,
            #   旧记录结构性不可能残留(不再有 .first() 猜哪条的问题)
            _a38_row = _db38.get(_AC38, _a38["id"])
            check("★ 换绑后该号只绑新出口(Account.proxy_id 单一字段,不会两条)",
                  _a38_row.proxy_id == _pid38b,
                  f"proxy_id={_a38_row.proxy_id} 期望 {_pid38b}")

            # ④ 重复绑不重置:先手工把预热改成 1 小时后,再重复绑一次
            _target38 = datetime.now() + timedelta(hours=1)
            _a38_row.warmup_until = _target38
            _db38.commit()
        _client38.post(f"/api/proxies/{_pid38b}/bind",
                       json={"account_id": _a38["id"]})
        with get_session_factory()() as _db38:
            _w38 = _db38.get(_AC38, _a38["id"]).warmup_until
            check("★ 重复绑同一条不重置 48h 预热(点错一次白等两天是隐性副作用)",
                  abs((_w38 - _target38).total_seconds()) < 2,
                  f"{_target38} → {_w38}")

        # ③' 解绑不许残留预热期(留着"剩 48 小时"= 假状态)
        _client38.post(f"/api/accounts/{_a38['id']}/proxy", json={"url": ""})
        with get_session_factory()() as _db38:
            _acc38 = _db38.get(_AC38, _a38["id"])
            check("解绑后号侧不残留预热期(没绑 IP 的号没有预热可言)",
                  _acc38.proxy_id is None and _acc38.warmup_until is None,
                  f"proxy_id={_acc38.proxy_id} warm={_acc38.warmup_until}")

        _client38.post(f"/api/proxies/{_pid38}/bind",
                       json={"account_id": _b38["id"]})
        check("绑着号的出口不许删(直接删会让那个号静默变裸号)",
              _client38.delete(f"/api/proxies/{_pid38}").status_code == 409, "")

        # 测通:桩打在真实调用点上(probe_proxy → 模块级 egress_ip)
        # 先把它绑回 _a38:要验的是"账号列表能看见**绑着的这条 IP** 不通"
        _client38.post(f"/api/proxies/{_pid38b}/bind",
                       json={"account_id": _a38["id"]})
        _eg38.egress_ip = lambda timeout=10, proxies=None: "198.51.100.7"
        _j38 = _client38.post(f"/api/proxies/{_pid38b}/check").json()
        check("测通:通了报出口 IP(判据是'经这条代理拿到自己的 IP')",
              _j38.get("ok") is True and _j38.get("ip") == "198.51.100.7",
              str(_j38)[:100])
        _eg38.egress_ip = lambda timeout=10, proxies=None: ""
        _j38 = _client38.post(f"/api/proxies/{_pid38b}/check").json()
        check("测通:不通必须给人话原因(空串等于没说)+ 累计失败次数",
              _j38.get("ok") is False and bool(_j38.get("reason"))
              and _j38.get("fail_count") == 1, str(_j38)[:120])
        _j38q = [x for x in _client38.get("/api/accounts").json()
                 if x["id"] == _a38["id"]][0]
        check("★ 账号列表带出「绑的 IP 不通」(出口看着有、其实每次都在超时 ——"
              " 这比裸奔更难发现)",
              _j38q.get("proxy_healthy") is False, str(_j38q.get("proxy_healthy")))

        _j38 = _client38.patch(f"/api/accounts/{_a38['id']}",
                               json={"enabled": False, "domain": "影视资源"}).json()
        check("账号管理:停用 + 改领域生效",
              _j38.get("enabled") is False and _j38.get("domain") == "影视资源",
              str(_j38)[:100])

        _j38 = _client38.post("/api/accounts/batch", json={"text": (
            "tieba,smoke_ip38c\n"
            "zhihu，smoke_ip38d\n"      # 中文逗号:从 Excel/微信粘过来常见
            "douyin,smoke_ip38bad\n"
            "tieba\n")}).json()
        check("批量账号:好行进(含中文逗号)、坏行逐条报因(不许整批 400)",
              _j38.get("n_created") == 2 and _j38.get("n_bad") == 2
              and all(b.get("why") for b in _j38.get("bad", [])), str(_j38)[:180])

        _j38 = _client38.post("/api/proxies/batch", json={"text": (
            "# 这是注释行\n"
            "http://smoke:smokepw@10.9.0.4:8080\n"
            "socks5://10.9.0.5:1080\n")}).json()
        check("批量 IP:注释/空行不算数,坏行带原因",
              _j38.get("total") == 2 and _j38.get("n_added") == 1
              and _j38.get("n_bad") == 1 and _j38["bad"][0].get("why"),
              str(_j38)[:160])
        check("批量 IP:结果里也不出现口令",
              "smokepw" not in str(_j38.get("added")), str(_j38.get("added")))

        # ⑤ 自动给裸号配 IP(2026-10-25 补):批量路径必须**复用 bind_proxy**
        #    的铁律 —— 反面教材就是 harvester.hit_rate 那种"统计另写一套"。
        #    ★ 空闲按平台算:0.1/0.3 被贴吧/知乎占着,不妨碍微博用;
        #      4 个微博裸号对 3 条好出口 ⇒ 配 3 条、剩 1 个点名报出。
        _e38 = _client38.post("/api/accounts", json={
            "platform": "weibo", "label": "smoke_ip38e"}).json()
        _f38 = _client38.post("/api/accounts", json={
            "platform": "weibo", "label": "smoke_ip38f"}).json()
        _g38 = _client38.post("/api/accounts", json={
            "platform": "weibo", "label": "smoke_ip38g"}).json()
        _h38 = _client38.post("/api/accounts", json={
            "platform": "weibo", "label": "smoke_ip38h"}).json()
        _wb38 = [_e38["id"], _f38["id"], _g38["id"], _h38["id"]]
        _client38.post("/api/proxies/batch", json={"text": (
            "http://smoke:smokepw@10.9.0.8:8080\n")})
        with get_session_factory()() as _db38:
            # 把 10.9.0.8 标成"测过且不通" ⇒ 自动分配不许把它派给号
            _bad38 = _db38.query(_PX38).filter(
                _PX38.url.like("%10.9.0.8%")).first()
            _bad38.healthy = False
            _bad38.fail_count = 1
            _db38.commit()
            _bad_id38 = _bad38.id
            # ★ 场景卫生:0.3 在上面"测通失败"检查里被桩标成了不通 ——
            #   那是桩的痕迹不是场景输入(旧口径下它被贴吧绑着不进池,
            #   新口径下对微博空闲),恢复健康,别混进"废 IP"计数
            _stub38 = _db38.get(_PX38, _pid38b)
            _stub38.healthy = True
            _stub38.fail_count = 0
            _db38.commit()

        _j38 = _client38.post("/api/proxies/auto-assign",
                              json={"platform": "weibo",
                                    "dry_run": True}).json()
        with get_session_factory()() as _db38:
            _n_dry38 = _db38.query(_AC38).filter(
                _AC38.id.in_(_wb38),
                _AC38.proxy_id.is_not(None)).count()
        check("★ 自动配 IP:预览只算不写(48h 预热开始就收不回,先给人看一眼)",
              _j38.get("n_assigned") == 3 and _j38.get("dry_run") is True
              and _n_dry38 == 0,
              f"{str(_j38)[:110]} 预览后实际绑定 {_n_dry38} 条")

        _j38 = _client38.post("/api/proxies/auto-assign",
                              json={"platform": "weibo"}).json()
        with get_session_factory()() as _db38:
            _abinds38 = _db38.query(_AC38).filter(
                _AC38.id.in_(_wb38),
                _AC38.proxy_id.is_not(None)).all()
            _w38b = next((a.warmup_until for a in _abinds38
                          if a.id == _e38["id"]), None)
            _pids38 = {a.proxy_id for a in _abinds38}
        check("★ 自动配 IP:只派「同平台空闲且测通」的出口,废 IP 留下并向人报明"
              "(派废 IP = 让号白等 48h 预热后还是发不出帖)",
              _j38.get("n_assigned") == 3 and _j38.get("skipped_broken") == 1
              and len(_j38.get("left_accounts") or []) == 1
              and len(_abinds38) == 3
              and _bad_id38 not in _pids38
              and _w38b is not None,
              f"{str(_j38)[:130]} 绑定={sorted(_pids38)}")
        check("自动配 IP:剩下的裸号必须点名(还差几条好出口要说清,不许只报成功数)",
              [x.get("account_id") for x in (_j38.get("left_accounts") or [])]
              == [_h38["id"]],
              str(_j38.get("left_accounts"))[:120])
        check("自动配 IP:结果里也不出现代理口令",
              "smokepw" not in str(_j38), str(_j38)[:100])

        # 补一条好 IP 再点一次:已配好的号不许动(重复绑会重置 48h 预热)
        _client38.post("/api/proxies/batch", json={"text": (
            "http://smoke:smokepw@10.9.0.9:8080\n")})
        _j38 = _client38.post("/api/proxies/auto-assign",
                              json={"platform": "weibo"}).json()
        with get_session_factory()() as _db38:
            _e38_row = _db38.get(_AC38, _e38["id"])
            _n38 = _db38.query(_AC38).filter(
                _AC38.id.in_(_wb38),
                _AC38.proxy_id.is_not(None)).count()
            _w38c = _e38_row.warmup_until
        check("★ 自动配 IP 再点一次:只补裸号,已配好的号不重绑、不重置预热"
              "(点错一次的隐性代价是白等两天)",
              _j38.get("n_assigned") == 1 and _n38 == 4
              and _w38b is not None and _w38c is not None
              and abs((_w38c - _w38b).total_seconds()) < 2,
              f"{str(_j38)[:120]} 绑定数={_n38} 预热 {_w38b} → {_w38c}")
        _j38 = _client38.post("/api/proxies/auto-assign",
                              json={"platform": "weibo"}).json()
        check("自动配 IP:全配完之后再点,如实说「没有裸号」(不许静默返回成功)",
              _j38.get("n_assigned") == 0 and _j38.get("bare") == 0,
              str(_j38)[:110])
    finally:
        _eg38.egress_ip = _orig_ip38
        _client38.close()
        # 夹具清零:本组建的号 + 10.9.x 的假出口一条不留(账号卫生总闸就在下面)
        with get_session_factory()() as _db38c:
            from app.db.models import Account as _AC38c
            from app.db.models import Proxy as _PX38c

            _drop_account(_db38c, *_db38c.query(_AC38c).filter(
                _AC38c.label.like("smoke_ip38%")).all())
            _db38c.query(_PX38c).filter(
                _PX38c.url.like("%10.9.%")).delete(synchronize_session=False)
            _db38c.commit()

    # ============ 39. 网盘账号池(2026-10-25:盘满了换下一个)============
    # 为什么加这一组:百度 SVIP 过期后整账号写能力被锁(拒绝一切转存),
    # 旧实现只有 .env 里一份 cookie ⇒ **整条转存链停摆**(750 条盘链全
    # quota_hold、可用 0)。多号池就是"再挂一个号接着搬"这件事的落地。
    # 锁的是它的**契约**(不是"页面能点"):
    # ① cookie 是凭据 ⇒ 任何响应/列表都不许出现明文(与账号 cookie 同级)
    # ② 同一个号换个键顺序/换行重新粘 ⇒ 不许变成两行(配额查两遍、像两个号)
    # ③ 挑号必须按**剩余空间**:列表第一个装不下时要选后面那个装得下的
    # ④ 首选号被平台回"空间不足" ⇒ 换下一个号再试**一次**,且只算一次尝试
    # ⑤ 所有号都被锁 ⇒ quota_hold(不写盘、不动队列),不是 failed
    # ⑥ 所有号都装不下 ⇒ space_short(不是失败,清盘/换号后能搬)
    # ⑦ 池里有号就等于"cookie 已配"(自检不许再说"没配,整轮跳过" = 假红)
    print("\n=== 39. 网盘账号池:多号挑号、指纹去重、换号重试 ===")
    import app.api.pan as _pan39
    import app.services.pan_accounts as _pacc39
    import app.services.pan_bridge as _pb39
    import app.services.pan_health as _ph39
    import app.services.pan_library as _pl39
    from app.db.models import PanAccount as _PA39
    from app.db.models import PanLink as _PL39
    from app.db.models import PanShare as _PS39
    from vendor import baidupan_transfer as _bd39

    _st39 = _S37(pan_baidu_cookie="", pan_quark_cookie="")
    _orig_gs39 = _pan39.get_settings
    _pan39.get_settings = lambda: _st39      # 面板统计不许读真实 .env(第 ㉕ 条)
    _orig_q39 = _bd39.quota_info
    _orig_man39 = _pl39.share_manifest
    _orig_tr39 = _pb39._transfer_baidu
    _c39 = _TC37(_pf37.create_app())
    _ids39: list[int] = []

    def _clean39() -> None:
        with get_session_factory()() as _d:
            # ★ 按**本组登记的 id**删,不只按备注名 —— 自动识别盘型的那条
            #   (`BDUSS=s39a`)根本没备注,只按 like 删会漏它,
            #   下一轮它就占着池子(第 ㉛ 条:受控池要清到被测查询的完整范围)
            if _ids39:
                _d.query(_PA39).filter(_PA39.id.in_(_ids39)).delete(
                    synchronize_session=False)
            _d.query(_PA39).filter(_PA39.label.like("smoke39%")).delete(
                synchronize_session=False)
            _d.query(_PL39).filter(_PL39.origin_url.like("%smoke39%")).delete(
                synchronize_session=False)
            _d.query(_PS39).filter(_PS39.sample.like("smoke39%")).delete(
                synchronize_session=False)
            _d.commit()

    try:
        # ---- 1 加号:校验、脱敏、指纹去重 ----
        _r39 = _c39.post("/api/pan/accounts", json={"cookie": "STOKEN=only"})
        check("账号池:没有 BDUSS 的 cookie 被拒,并说清缺什么",
              _r39.status_code == 400 and "BDUSS" in _r39.text, _r39.text[:110])
        _r39 = _c39.post("/api/pan/accounts", json={"cookie": "BDUSS=s39a; STOKEN=x1"})
        _A39 = _r39.json().get("id")
        _ids39.append(_A39)
        check("账号池:盘型留空时按 cookie 内容自动识别(BDUSS→百度)",
              _r39.status_code == 200 and _r39.json().get("kind") == "baidu",
              _r39.text[:110])
        check("★ 账号池:响应里没有 cookie 明文(与账号 cookie 同级凭据)",
              "s39a" not in _r39.text and "BDUSS=***" in _r39.text,
              _r39.text[:130])
        # ★ 换键顺序 + 多空格 + 换行:指纹必须与顺序无关
        _r39 = _c39.post("/api/pan/accounts", json={
            "kind": "baidu",
            "cookie": "Cookie: STOKEN=x1;\n   BDUSS=s39a ;\n"})
        check("★ 账号池:同一份 cookie 换个顺序/换行再粘 ⇒ 不重复建行",
              _r39.json().get("existed") is True
              and _r39.json().get("id") == _A39, _r39.text[:130])
        _r39 = _c39.post("/api/pan/accounts", json={
            "kind": "baidu", "label": "smoke39b", "cookie": "BDUSS=s39b; STOKEN=x2"})
        _B39 = _r39.json().get("id")
        _ids39.append(_B39)
        _r39 = _c39.post("/api/pan/accounts", json={
            "kind": "quark", "label": "smoke39q", "cookie": "__puus=q1; __pus=q2"})
        _Q39 = _r39.json().get("id")
        _ids39.append(_Q39)
        check("账号池:夸克号也能进池(它没有配额接口,但能验登录态)",
              _r39.status_code == 200 and _r39.json().get("kind") == "quark",
              _r39.text[:110])
        _r39 = _c39.post("/api/pan/accounts",
                         json={"kind": "xunlei", "cookie": "BDUSS=x"})
        check("账号池:迅雷拒收 **cookie 串**(它吃的是扫码 JSON,收下 cookie 也用不了)",
              _r39.status_code == 400 and "JSON" in _r39.text, _r39.text[:130])
        _r39 = _c39.post("/api/pan/accounts", json={
            "kind": "xunlei", "label": "smoke39xl",
            "cookie": '{"access_token":"a.b.c","refresh_token":"xl-rt-39",'
                      '"device_id":"xl-dev-39","captcha_token":"ck39",'
                      '"client_id":"Xqp0kJBXWhwaTpB6","sub":"1050028885"}'})
        _xl39 = _r39.json()
        check("★ 账号池:迅雷凭据(JSON)能进池,响应里只出键名",
              _r39.status_code == 200 and _xl39.get("kind") == "xunlei"
              and "xl-rt-39" not in _r39.text
              and "refresh_token=***" in (_xl39.get("masked") or ""),
              _r39.text[:130])
        _ids39.append(_xl39.get("id"))
        _r39 = _c39.post("/api/pan/accounts",
                         json={"kind": "xunlei", "cookie": '{"refresh_token":"x"}'})
        check("账号池:迅雷凭据缺 device_id 被拒(签名要它,缺了整条链动不了)",
              _r39.status_code == 400 and "device_id" in _r39.text, _r39.text[:130])

        # ---- 2 批量:逐行报因 + 自动识别 ----
        _r39 = _c39.post("/api/pan/accounts/batch", json={"text": (
            "quark,smoke39q2,__puus=q3; __pus=q4\n"
            "BDUSS=s39c; STOKEN=x3\n"
            "baidu,smoke39bad,STOKEN=nobduss\n")})
        _j39 = _r39.json()
        _ids39 += [x["id"] for x in _j39.get("added") or []]
        check("账号池批量:两条进池(其中一条靠自动识别),坏行逐条报因",
              _j39.get("n_added") == 2 and _j39.get("n_bad") == 1
              and "BDUSS" in (_j39["bad"][0]["why"] if _j39.get("bad") else ""),
              str(_j39)[:150])

        # ---- 3 列表/总览:脱敏 + 键齐 ----
        _j39 = _c39.get("/api/pan/accounts").json()
        check("★ 账号池列表整体不含任何 cookie 值",
              "s39a" not in str(_j39) and "s39b" not in str(_j39),
              str(_j39)[:120])
        check("账号池总览按盘型给数字,且池里号与 .env 兜底分开算",
              _j39["summary"]["baidu"]["inline_pool"] >= 2
              and _j39["summary"]["quark"]["inline_pool"] >= 1
              and "env_fallback" in _j39["summary"]["baidu"],
              str(_j39["summary"])[:150])
        _miss39 = sorted({"id", "kind", "label", "masked", "n_keys", "enabled",
                          "blocked", "blocked_reason", "quota_left_h",
                          "quota_total_h", "used_pct", "done_count",
                          "fail_count"} - set(_j39["items"][0]))
        check("账号池 item 键齐全(缺了那一格会永远显示「—」还不报错)",
              not _miss39, str(_miss39))

        # ---- 4 停用的号不参与挑号 ----
        _c39.patch(f"/api/pan/accounts/{_Q39}", json={"enabled": False})
        with get_session_factory()() as _d39:
            _live = _pacc39.pool(_d39, "quark", _st39)
            check("账号池:停用的号不进可用池(历史与快照保留,不硬删)",
                  all(c.account_id != _Q39 for c in _live), str(len(_live)))
        _c39.patch(f"/api/pan/accounts/{_Q39}", json={"enabled": True})

        # ---- 5 按剩余空间挑号(打桩打在真实调用点 vendor.quota_info) ----
        def _q39(ck, timeout=30.0):
            _pacc39._QUOTA_CACHE.clear()
            if "s39a" in ck:          # 池里第一个号:只剩 500 字节
                return {"ok": True, "total": 2 * 1024 ** 4,
                        "used": 2 * 1024 ** 4 - 500, "left": 500,
                        "expire": False, "blocked": False, "reason": ""}
            if "s39b" in ck:          # 第二个号:还有 4TB
                return {"ok": True, "total": 5 * 1024 ** 4,
                        "used": 1024 ** 4, "left": 4 * 1024 ** 4,
                        "expire": False, "blocked": False, "reason": ""}
            if "s39c" in ck:          # 第三个号:SVIP 过期超额,被锁
                return {"ok": True, "total": 2 * 1024 ** 4,
                        "used": 2 * 1024 ** 4, "left": 0, "expire": True,
                        "blocked": True, "reason": "SVIP 已过期且超额"}
            return {"ok": False, "blocked": False, "reason": "查配额失败(smoke39)"}

        _bd39.quota_info = _q39
        with get_session_factory()() as _d39:
            _ok39, _why39, _info39 = _pb39.quota_state("baidu", _st39, _d39,
                                                       need=1024 ** 3)
            check("★ 挑号按剩余空间:第一个号只剩 500 字节时,选后面装得下的那个"
                  "(不是无脑用列表第一个)",
                  _ok39 and "s39b" in (_info39.get("cookie") or ""),
                  f"{_ok39} {str(_info39)[:110]}")
            _pacc39._QUOTA_CACHE.clear()
            _ok39b, _why39b, _i39b = _pb39.quota_state("baidu", _st39, _d39,
                                                       need=9 * 1024 ** 4)
            check("★ 所有号都装不下时仍给候选(交给 space_short 判,"
                  "不能报'没有可用账号'让人去查不存在的问题)",
                  _ok39b and _i39b.get("cookie"), f"{_ok39b} {str(_i39b)[:90]}")

        # ---- 6 换号重试:首选号平台回"空间不足"⇒ 换下一个,只算一次尝试 ----
        # ★ 这个场景里两个号**配额探针都说有空间**(盘是刚被搬满的)——
        #   只有真打转存才暴露。所以 quota 桩要换一份,不能沿用上面的。
        _calls39: list[str] = []

        def _q39_ok(ck, timeout=30.0):
            _pacc39._QUOTA_CACHE.clear()
            if "s39c" in ck:
                return {"ok": True, "total": 2 * 1024 ** 4, "used": 2 * 1024 ** 4,
                        "left": 0, "expire": True, "blocked": True,
                        "reason": "SVIP 已过期且超额"}
            return {"ok": True, "total": 5 * 1024 ** 4, "used": 1024 ** 4,
                    "left": 4 * 1024 ** 4, "expire": False, "blocked": False,
                    "reason": ""}

        _bd39.quota_info = _q39_ok
        _pacc39._QUOTA_CACHE.clear()
        _pl39.share_manifest = lambda k, u, s=None, **kw: {
            "ok": True, "key": "smoke39key", "entries": [
                {"name": "smoke39_res", "size": 1024, "is_dir": False}],
            "total_size": 1024, "n_files": 1}

        def _tr39(url, st, pwd="", cookie=""):
            _calls39.append(cookie)
            if "s39a" in cookie:
                return {"message": "errno=-32 剩余空间不足(smoke39 造)"}
            return {"share_url": "https://pan.baidu.com/s/1smoke39ok",
                    "password": "8888"}

        _pb39._transfer_baidu = _tr39
        with get_session_factory()() as _d39:
            _pan39b = _PL39(origin_url="https://pan.baidu.com/s/1smoke39retry",
                            kind="baidu", status="pending", src_pwd="")
            _d39.add(_pan39b)
            _d39.commit()
            _r39b = _pb39.bridge(_d39, _pan39b, _st39)
            _d39.refresh(_pan39b)
            _rowA = _d39.get(_PA39, _A39)
            _rowB = _d39.get(_PA39, _B39)
            check("★ 首选号回「空间不足」⇒ 自动换下一个号重试,这条链做成了",
                  _r39b.get("status") == "done" and len(_calls39) == 2
                  and "s39a" in _calls39[0] and "s39b" in _calls39[1],
                  f"{_r39b.get('status')} 调用={[c[:12] for c in _calls39]}")
            check("★ 换号重试只算**一次**尝试(否则链会被自己试满判死)",
                  int(_pan39b.tries or 0) == 1, f"tries={_pan39b.tries}")
            check("★ 失败的号被单独记成「被锁」,不是把整家盘记成满了",
                  bool(_rowA.blocked) and "s39a" not in (_rowB.blocked_reason or ""),
                  f"A.blocked={_rowA.blocked} B={_rowB.blocked}/{_rowB.done_count}")
            check("成功的那个号记了一次「搬成」(面板上「哪个号在干活」)",
                  int(_rowB.done_count or 0) == 1, str(_rowB.done_count))

        # ---- 7 所有号被锁 ⇒ quota_hold(不写盘、不动队列) ----
        # ⚠️ 清单的 key 必须换一个:第 6 步已经把 "smoke39key" 登记进资源库了,
        #    再走同一个 key 会命中 `reused`(复用已有链),那根本不进配额门 ——
        #    这条断言就变成在测别的东西(第 ⑯ 条:桩的形状要对)。
        _pl39.share_manifest = lambda k, u, s=None, **kw: {
            "ok": True, "key": "smoke39hold", "entries": [
                {"name": "smoke39_hold", "size": 1024, "is_dir": False}],
            "total_size": 1024, "n_files": 1}
        _bd39.quota_info = lambda ck, timeout=30.0: {
            "ok": True, "total": 1, "used": 1, "left": 0, "expire": True,
            "blocked": True, "reason": "SVIP 已过期且超额(smoke39)"}
        _pacc39._QUOTA_CACHE.clear()
        with get_session_factory()() as _d39:
            _pan39c = _PL39(origin_url="https://pan.baidu.com/s/1smoke39hold",
                            kind="baidu", status="pending", src_pwd="")
            _d39.add(_pan39c)
            _d39.commit()
            _r39c = _pb39.bridge(_d39, _pan39c, _st39)
            _d39.refresh(_pan39c)
            check("★ 所有号都被锁 ⇒ quota_hold:状态一个字不改、不计尝试、不写盘",
                  _r39c.get("status") == "quota_hold"
                  and _pan39c.status == "pending"
                  and int(_pan39c.tries or 0) == 0,
                  f"{_r39c.get('status')} {_pan39c.status} tries={_pan39c.tries}")
            check("★ quota_hold 的原因要点名是哪个号被锁(不是一句「空间不足」)",
                  "被锁" in (_r39c.get("message") or ""),
                  (_r39c.get("message") or "")[:120])

        # ---- 8 所有号都装不下 ⇒ space_short ----
        _bd39.quota_info = _q39
        _pacc39._QUOTA_CACHE.clear()
        _pl39.share_manifest = lambda k, u, s=None, **kw: {
            "ok": True, "key": "smoke39big", "entries": [
                {"name": "smoke39_big", "size": 9 * 1024 ** 4, "is_dir": False}],
            "total_size": 9 * 1024 ** 4, "n_files": 1}
        with get_session_factory()() as _d39:
            _pan39d = _PL39(origin_url="https://pan.baidu.com/s/1smoke39big",
                            kind="baidu", status="pending", src_pwd="")
            _d39.add(_pan39d)
            _d39.commit()
            _r39d = _pb39.bridge(_d39, _pan39d, _st39)
            _d39.refresh(_pan39d)
            check("★ 这个包比所有号的剩余空间都大 ⇒ space_short(不是 failed、"
                  "不计尝试:清盘/换号后它还搬得动)",
                  _r39d.get("status") == "space_short"
                  and int(_pan39d.tries or 0) == 0
                  and "还差" in (_r39d.get("message") or ""),
                  f"{_r39d.get('status')} tries={_pan39d.tries} "
                  f"{(_r39d.get('message') or '')[:80]}")

        # ---- 9 自检口径:池里有号就等于「cookie 已配」 ----
        with get_session_factory()() as _d39:
            _chk39 = {c["key"]: c for c in _ph39.run_checks(_d39, _st39)["checks"]}
            _ck39 = _chk39.get("cookie_baidu") or {}
            check("★ 自检:池里有百度号 ⇒ 「cookie 已配」(不许报'未配,整轮跳过'的假红)",
                  _ck39.get("ok") is True and "池里" in (_ck39.get("message") or ""),
                  str(_ck39)[:130])

        # ---- 10 删最后一个号要说清后果 ----
        with get_session_factory()() as _d39:
            # 先把本组造的号全清掉,只留一个**刚加的**最后号 —— 否则
            # "删最后一个号"这条断言测的是"还有别的号"那条分支(等于没测)
            _d39.query(_PA39).filter(_PA39.id.in_(_ids39)).delete(
                synchronize_session=False)
            _d39.query(_PA39).filter(_PA39.label.like("smoke39%")).delete(
                synchronize_session=False)
            _last39 = _PA39(kind="baidu", label="smoke39last",
                            cookie_fp="smoke39lastfp",
                            cookie_blob=_pacc39.encrypt("BDUSS=s39last"))
            _d39.add(_last39)
            _d39.add(_PL39(origin_url="https://pan.baidu.com/s/1smoke39last",
                           kind="baidu", status="pending", src_pwd=""))
            _d39.commit()
            # ★ 删号要连配额缓存一起清(`forget` 的唯一接线点)。不清的话:同一份
            #   cookie 重新加回来时读到旧快照 —— 用户续了费、加了号,面板还显示
            #   "被锁/剩 0",而 TTL 是 10 分钟,人会以为"加了也没用"。
            _pacc39.forget("BDUSS=s39last")          # 先清一次,保证下面是干净的起点
            _pacc39.mark_blocked("BDUSS=s39last", "smoke39 造:删号前先塞一条缓存")
            _cache_before39 = len(_pacc39._QUOTA_CACHE)
            _r39e = _c39.delete(f"/api/pan/accounts/{_last39.id}")
            check("★ 删掉某盘最后一个号时,如实说清「待转存的链会整轮跳过」"
                  "(静默删掉 = 最难查的「转存不动了」)",
                  _r39e.status_code == 200
                  and "整轮跳过" in (_r39e.json().get("warning") or ""),
                  _r39e.text[:150])
            check("★ 删号连它的配额缓存一起清(不清 ⇒ 重新加回来时读到旧的「被锁」)",
                  _cache_before39 >= 1
                  and _pacc39.fingerprint("BDUSS=s39last")
                  not in _pacc39._QUOTA_CACHE,
                  f"before={_cache_before39} "
                  f"after={len(_pacc39._QUOTA_CACHE)}")
            _d39.query(_PL39).filter(
                _PL39.origin_url == "https://pan.baidu.com/s/1smoke39last").delete(
                    synchronize_session=False)
            _d39.commit()
    finally:
        _pan39.get_settings = _orig_gs39
        _bd39.quota_info = _orig_q39
        _pl39.share_manifest = _orig_man39
        _pb39._transfer_baidu = _orig_tr39
        _pacc39._QUOTA_CACHE.clear()
        _c39.close()
        _clean39()          # 池子与盘链一条不留(第 ㉛ 条:受控池要清干净)
        with get_session_factory()() as _d39f:
            _n39 = _d39f.query(_PA39).filter(_PA39.label.like("smoke39%")).count()
        check("账号池夹具用完即清(不留占位的号骗后面的判据)", _n39 == 0,
              f"{_n39} 条残留")

    # ============ 40. 迅雷转存接入(2026-10-25,vendor/xunlei_transfer)============
    # 锁的是接线契约(全桩,不打真网络 —— 真凭据的验活在 pan_check/扫码脚本里):
    # ① vendor 挂钩:`_credentials` 按行 id 读到池行,`_save_credentials` 写回
    #   (refresh_token 会轮换,写不回 = 12h 后整条链突然全挂)
    # ② quota_for 按 kind 分派:迅雷 usage/limit 归一成 baidu 形状,挑号复用三轮
    # ③ 转存全链:kind=xunlei 的 PanLink → bridge → done,提取码落到 pwd
    # ④ 没凭据 ⇒ no_cookie(配置缺失不算业务失败,第 ㉗ 条)
    # ⑤ 平台回"空间不足" ⇒ 按号记被锁(account_id 寻址,轮换后指纹会变)
    print("\n=== 40. 迅雷转存:凭据挂钩、配额归一、转存链路、无凭据门 ===")
    import app.services.pan_accounts as _pacc40
    import app.services.pan_bridge as _pb40
    from app.db.models import PanAccount as _PA40
    from app.db.models import PanLink as _PL40
    from vendor import xunlei_transfer as _xt40

    _st40 = _S37(pan_baidu_cookie="", pan_quark_cookie="", pan_xunlei_cred="")
    _orig_xl_qi40 = _xt40.quota_info
    _orig_xl_tas40 = _xt40.transfer_and_share
    _orig_tr40 = _pb40._transfer_xunlei
    _pacc40._QUOTA_CACHE.clear()

    _CRED40 = ('{"access_token":"a40.b40.c40","refresh_token":"xl-rt-40",'
               '"device_id":"xl-dev-40","captcha_token":"ck40",'
               '"client_id":"Xqp0kJBXWhwaTpB6","sub":"40"}')
    _ids40: list[int] = []

    def _clean40() -> None:
        with get_session_factory()() as _d:
            if _ids40:
                _d.query(_PA40).filter(_PA40.id.in_(_ids40)).delete(
                    synchronize_session=False)
            _d.query(_PA40).filter(_PA40.label.like("smoke40%")).delete(
                synchronize_session=False)
            _d.query(_PL40).filter(_PL40.origin_url.like("%smoke40%")).delete(
                synchronize_session=False)
            _d.commit()

    try:
        # ---- 1 vendor 挂钩:凭据读写都落在池行上 ----
        with get_session_factory()() as _d40:
            _row40 = _PA40(kind="xunlei", label="smoke40a",
                           cookie_blob=_pacc40.encrypt(_CRED40))
            _d40.add(_row40)
            _d40.commit()
            _ids40.append(_row40.id)
            _key40 = f"xunlei#{_row40.id}"
        _cred40 = _xt40._credentials(None, cookie_key=_key40)
        check("★ vendor 挂钩 load:按 xunlei#<row_id> 从池行读到凭据"
              "(不带 _cookie_key 就找不到人)",
              bool(_cred40.get("refresh_token"))
              and _cred40.get("_cookie_key") == _key40,
              str(sorted(_cred40))[:110])
        _xt40._save_credentials({"refresh_token": "xl-rt-40-ROTATED",
                                 "access_token": "new40.t"}, _key40)
        with get_session_factory()() as _d40b:
            _row40b = _d40b.get(_PA40, _ids40[0])
            _blob40 = _pacc40.read_cookie(_row40b)
            check("★ vendor 挂钩 save:轮换的 refresh_token **落回同一行**"
                  "(不落库 ⇒ 12h 后 invalid_grant,这是上游实测最贵的一课)",
                  "xl-rt-40-ROTATED" in _blob40
                  and "xl-rt-40" not in _blob40.replace("xl-rt-40-ROTATED", "")
                  and _row40b.cookie_fp == _pacc40.fingerprint(_blob40),
                  _blob40[:80])
        _pacc40._QUOTA_CACHE.clear()

        # ---- 2 配额归一 + 挑号 ----
        _xt40.quota_info = lambda cred, fresh=False: {
            "usage": 1024 ** 4, "limit": 6 * 1024 ** 4}
        _info40 = _pacc40.quota_for(_blob40, _st40, kind="xunlei", force=True)
        check("★ 配额按 kind 分派:迅雷 usage/limit 归一成统一形状"
              "(挑号/容量/自检共用一套判据,不各写一份换算)",
              _info40.get("ok") and _info40.get("total") == 6 * 1024 ** 4
              and _info40.get("left") == 5 * 1024 ** 4
              and "blocked" in _info40, str(_info40)[:110])
        _xt40.quota_info = lambda cred, fresh=False: {}
        _info40b = _pacc40.quota_for(_blob40, _st40, kind="xunlei", force=True)
        check("迅雷配额探针失败 ⇒ ok=False(**不知道 ≠ 满**,不许停链)",
              _info40b.get("ok") is False and not _info40b.get("blocked"),
              str(_info40b)[:90])
        _pacc40._QUOTA_CACHE.clear()
        _xt40.quota_info = _orig_xl_qi40

        # ---- 3 转存全链(桩打在 pan_bridge._transfer_xunlei 上) ----
        _xt40.quota_info = lambda cred, fresh=False: {
            "usage": 1024 ** 3, "limit": 6 * 1024 ** 4}
        _calls40: list[str] = []

        def _tr40(url, st, cookie="", account_id=None):
            _calls40.append(f"{cookie[:14]}#{account_id}")
            return {"share_url": "https://pan.xunlei.com/s/1XL40?pwd=ab12",
                    "password": "ab12"}

        _pb40._transfer_xunlei = _tr40
        try:
            with get_session_factory()() as _d40c:
                _pan40 = _PL40(origin_url="https://pan.xunlei.com/s/1smoke40a",
                               kind="xunlei", status="pending", src_pwd="")
                _d40c.add(_pan40)
                _d40c.commit()
                _r40 = _pb40.bridge(_d40c, _pan40, _st40)
                _d40c.refresh(_pan40)
                check("★ 迅雷链全链路:bridge → done,提取码落到 pwd"
                      "(分享链自带 ?pwd=,发帖端要用)",
                      _r40.get("status") == "done"
                      and (_pan40.our_url or "").endswith("?pwd=ab12")
                      and _pan40.pwd == "ab12", str(_r40)[:130])
                check("★ 转存用的是**行 id 寻址**的凭据(轮换安全,记账也按它)",
                      bool(_calls40) and _calls40[0].endswith(f"#{_ids40[0]}"),
                      str(_calls40)[:90])
                _row40c = _d40c.get(_PA40, _ids40[0])
                check("搬成的号记一次「搬成」(按 account_id 记,不靠轮换前的指纹)",
                      int(_row40c.done_count or 0) == 1,
                      str(_row40c.done_count))
        finally:
            _pb40._transfer_xunlei = _orig_tr40

        # ---- 4 没凭据 ⇒ no_cookie(配置缺失不是业务失败) ----
        # 先把池里的迅雷行删干净(场景 1/3 播的还在),.env 也没配 ⇒ 才是真"没凭据"
        with get_session_factory()() as _d40d:
            _d40d.query(_PA40).filter(_PA40.id.in_(_ids40)).delete(
                synchronize_session=False)
            _d40d.commit()
        _ids40.clear()
        with get_session_factory()() as _d40d:
            _pan40b = _PL40(origin_url="https://pan.xunlei.com/s/1smoke40b",
                            kind="xunlei", status="pending", src_pwd="")
            _d40d.add(_pan40b)
            _d40d.commit()
            _r40b = _pb40.bridge(_d40d, _pan40b, _st40)
            _d40d.refresh(_pan40b)
            check("★ 没有迅雷凭据 ⇒ no_cookie,状态不动、不耗重试"
                  "(收成 failed 的话,配好凭据那天链已经试满判死了)",
                  _r40b.get("status") == "no_cookie"
                  and _pan40b.status == "pending"
                  and int(_pan40b.tries or 0) == 0, str(_r40b)[:110])

        # ---- 5 平台回空间不足 ⇒ 按号记被锁(tries 回滚) ----
        _pacc40._QUOTA_CACHE.clear()

        def _tr40full(url, st, cookie="", account_id=None):
            return {"message": "空间不足:file_space_not_enough(smoke40 造)"}

        _pb40._transfer_xunlei = _tr40full
        try:
            with get_session_factory()() as _d40e:
                # 重新播一行(场景 4 清掉了):blob 用**原始**凭据 ⇒ 指纹对得上,
                # 这正是"没轮换时按指纹也能找到行"的那条兜底路径
                # (★ cookie_fp 必须手填:绕过 add() 直接 ORM 插行不会自动算指纹)
                _row40d = _PA40(kind="xunlei", label="smoke40b",
                                cookie_blob=_pacc40.encrypt(_CRED40),
                                cookie_fp=_pacc40.fingerprint(_CRED40))
                _d40e.add(_row40d)
                _d40e.commit()
                _ids40.append(_row40d.id)
                _pan40c = _PL40(origin_url="https://pan.xunlei.com/s/1smoke40c",
                                kind="xunlei", status="pending", src_pwd="",
                                tries=1)
                _d40e.add(_pan40c)
                _d40e.commit()
                _r40c = _pb40.bridge(_d40e, _pan40c, _st40)
                _d40e.refresh(_pan40c)
                _d40e.refresh(_row40d)
                check("★ 迅雷回空间不足 ⇒ 记 failed 但 tries 回滚(不算一次尝试),"
                      "号被单独置锁(不是把整家盘记成满)",
                      _r40c.get("status") == "failed"
                      and int(_pan40c.tries or 0) == 1
                      and bool(_row40d.blocked)
                      and "file_space" in (_row40d.blocked_reason or ""),
                      f"tries={_pan40c.tries} blocked={_row40d.blocked} "
                      f"{(_r40c.get('message') or '')[:60]}")
        finally:
            _pb40._transfer_xunlei = _orig_tr40
    finally:
        _xt40.quota_info = _orig_xl_qi40
        _xt40.transfer_and_share = _orig_xl_tas40
        _pb40._transfer_xunlei = _orig_tr40
        _pacc40._QUOTA_CACHE.clear()
        _clean40()
        with get_session_factory()() as _d40f:
            _n40 = _d40f.query(_PA40).filter(_PA40.label.like("smoke40%")).count()
        check("迅雷夹具用完即清(受控池不留占位号)", _n40 == 0, f"{_n40} 条残留")

    print("\n=== 41. vendor 抽取守门:重抽洗掉本地新增必须当场报红 ===")
    import shutil as _sh41
    import tempfile as _tf41

    from tools import _extract_vendor as _xv41

    # ① 静态:每个抽取目标都登记了哨兵。新加一条 JOBS 却忘了登记 =
    #    那份文件重抽时**无人看守**(10-25 事故的同款构型,只是换了个文件名)。
    _jobs41 = {job[1] for job in _xv41.JOBS}
    _unreg41 = sorted(_jobs41 - set(_xv41.SENTINELS))
    check("★ 每个抽取目标都登记了哨兵(漏登记 = 这份文件重抽时无人看守)",
          not _unreg41, f"未登记={_unreg41}")

    # ② 真 vendor 的正面锚定:本地新增现在全在(等于把 CLI --verify 的口径固化)
    _miss41 = _xv41.verify()
    check("★ 当前 vendor 的本地新增全在(配额门/目录重建/代理透传/宿主挂钩)",
          _miss41 == [], str(_miss41[:3]))

    _tmp41 = Path(_tf41.mkdtemp(prefix="xv41_"))
    try:
        for _n41 in _xv41.SENTINELS:
            _sh41.copyfile(_xv41.DST / _n41, _tmp41 / _n41)
        # ③ 先证明"干净副本判全在" —— 否则后面两条红可能只是自检自己写错
        check("哨兵自检:干净副本应先判全在(证明后面那两条红不是自检写错)",
              _xv41.verify(_tmp41) == [], str(_xv41.verify(_tmp41)[:2]))

        # ④ 模拟"重抽把 APPENDS 那段洗掉":替换规则改结构、补丁没跟上
        _f41 = _tmp41 / "baidupan_transfer.py"
        _f41.write_text(_f41.read_text(encoding="utf-8").replace(
            "def quota_info(", "def _quota_info_should_never_rename("), encoding="utf-8")
        _hit41 = _xv41.verify(_tmp41)
        check("★ 补丁被洗掉(配额门消失)⇒ verify 必须报出来,不许静默通过",
              any("quota_info" in _m for _m in _hit41), str(_hit41[:3]))

        # ⑤ 整份文件不在(上游改名 ⇒ JOBS 走 skip)也要报,不能算"全在"
        (_tmp41 / "tieba_search.py").unlink()
        _hit41 = _xv41.verify(_tmp41)
        check("★ 整份 vendor 文件不在也要报(上游改名后 skip 不能当成功)",
              any("tieba_search.py" in _m for _m in _hit41), str(_hit41[:3]))
    finally:
        _sh41.rmtree(_tmp41, ignore_errors=True)

    # ⑥ 命令层:CLI 的 --verify 真的接上了(函数对而命令没接 = 第 ① 条假绿)。
    #    它不读 SRC,所以在没有 D:\code\redian 的机器上也能跑。
    check("★ CLI `--verify` 在真 vendor 上返回 0(命令真的接线了,不是只有函数对)",
          _xv41.main(["--verify"]) == 0)

    # ⑦ 事故本源那一支:补丁文件不在时**必须报错**,不许原样放行。
    #    这条单独测 `_append_patch`(而不是跑 main):跑 main 时未命中规则、
    #    哨兵缺失都会让结果变成非零,红不出"是不是补丁这一支"—— 那是第 ⑦ 条
    #    "断言检查的是别的分支"。
    _t41b, _e41b = _xv41._append_patch("BODY\n", Path("no_such_patch_41.py"),
                                       "baidupan_transfer.py")
    check("★ 补丁文件缺失 ⇒ _append_patch 返回错误且正文不动(旧代码在这里静默放行)",
          _e41b is not None and _t41b == "BODY\n", f"err={_e41b}")

    # ⑧ 反向:真补丁能追加进去,且自引用被剥掉(否则 vendor 里 pyflakes 报
    #    redefinition —— 补丁"追加成功"其实等于没追加对)
    _t41c, _e41c = _xv41._append_patch("BODY\n",
                                       _xv41.APPENDS["baidupan_transfer.py"],
                                       "baidupan_transfer.py")
    check("★ 真补丁能追加:配额门在里面、顶层自引用被剥掉",
          _e41c is None and "def quota_info(" in _t41c
          and "\nfrom ." not in _t41c, f"err={_e41c} len={len(_t41c)}")

    print("\n=== 42. 微博存活探测带效果快照(M7 PostMetric)===")
    import app.infra.http as _http42

    class _Resp42:
        """最小响应桩(只要 status_code + json(),够 check_alive/probe 用)。"""

        def __init__(self, code: int, payload=None):
            self.status_code = code
            self._p = payload

        def json(self):
            if self._p is None:
                raise ValueError("不是 JSON")
            return self._p

    _mode42 = ["ok"]
    _calls42: list[str] = []

    def _fake42(ctx, method, url, cookie="", headers=None, timeout=15, **kw):
        _calls42.append(url)
        if "container/getIndex" in url:
            if _mode42[0] == "boom":
                raise RuntimeError("getIndex 挂了(smoke42 造)")
            if _mode42[0] == "ok":
                return _Resp42(200, {"ok": 1, "data": {"cards": [
                    {"card_type": 9, "mblog": {"id": "5001", "comments_count": 7,
                                               "attitudes_count": 13,
                                               "reposts_count": 3}}]}})
            # ok:0 —— 删帖/风控/无内容,本项目**没有真号实证**是哪一种
            return _Resp42(200, {"ok": 0, "msg": "这里好像没有内容"})
        return _Resp42(200, "")          # check_alive 那条页面 GET

    _orig42 = _http42.request_via
    _http42.request_via = _fake42
    try:
        from app.adapters.weibo import WeiboAdapter as _WB42

        _wb42 = _WB42()
        _u42 = "https://m.weibo.cn/detail/5001"

        _mode42[0] = "ok"
        _calls42.clear()
        _al42, _rs42, _m42 = _wb42.probe(_u42, cookie="SUB=x")
        check("★ 微博探活带回 replies/likes(以前恒 None:本类没覆写 probe,"
              "M7 卡在这而不是数据回流层)",
              _al42 is True and _rs42 == "" and _m42 == {"replies": 7, "likes": 13},
              f"{_al42},{_rs42},{_m42}")
        check("微博不公开浏览量 ⇒ metrics 不放 views 键(平台不给 ≠ 没人看)",
              _m42 is not None and "views" not in _m42, str(_m42))
        check("指标拿得到时只发 1 个请求(探测那一次就带回来了,不为指标加请求)",
              len(_calls42) == 1, f"{len(_calls42)} 次 {_calls42}")

        _mode42[0] = "none"
        _calls42.clear()
        _al42, _rs42, _m42 = _wb42.probe(_u42, cookie="SUB=x")
        check("★ ok:0 认不出是删帖还是风控 ⇒ 退回 check_alive 判据,"
              "metrics=None(认不出形态不许判死)",
              _al42 is True and _rs42 == "" and _m42 is None and len(_calls42) == 2,
              f"{_al42},{_rs42},{_m42},{len(_calls42)} 次")

        _mode42[0] = "boom"
        _calls42.clear()
        _al42, _rs42, _m42 = _wb42.probe(_u42, cookie="SUB=x")
        check("★ 取指标抛异常不许把帖子判死(存活判定不带崩)",
              _al42 is True and _rs42 == "" and _m42 is None, f"{_al42},{_rs42},{_m42}")

        _mode42[0] = "ok"
        _calls42.clear()
        _al42, _rs42, _m42 = _wb42.probe("https://weibo.com/nosuchuser", cookie="SUB=x")
        check("非 mid 形态的 URL ⇒ 不发指标请求(1 次就是 check_alive 那次)",
              _m42 is None and len(_calls42) == 1, f"{len(_calls42)} 次 {_calls42}")

        # ★ 数据真的落到 PostMetric 表(用户能看见的那一层):不经 survival 直接验
        #   会把"适配器返回 dict"当成"回流接通了"—— 第 ② 条假绿。
        _mode42[0] = "ok"
        _calls42.clear()
        _al42, _rs42, _m42 = _wb42.probe(_u42, cookie="SUB=x")
        with get_session_factory()() as _db42:
            from app.db.models import PostMetric as _PM42
            from app.db.models import PublishedPost as _PP42
            from app.services import survival as _sv42

            _post42 = _PP42(account_id=1, platform="weibo", url=_u42,
                            tid="5001", alive=True)
            _db42.add(_post42)
            _db42.commit()
            _sv42._save_metric(_db42, _post42, _m42)
            _row42 = (_db42.query(_PM42)
                      .filter(_PM42.post_id == _post42.id)
                      .order_by(_PM42.id.desc()).first())
            check("★ 微博快照真的落进 PostMetric(replies/likes 有值,views 是平台不给的 0)",
                  _row42 is not None and _row42.replies == 7 and _row42.likes == 13
                  and _row42.views == 0,
                  f"replies={getattr(_row42, 'replies', None)} "
                  f"likes={getattr(_row42, 'likes', None)} "
                  f"views={getattr(_row42, 'views', None)}")
            if _row42 is not None:
                _db42.delete(_row42)
            _db42.delete(_post42)
            _db42.commit()
    finally:
        _http42.request_via = _orig42
        # 桩撤了必须清会话缓存(第 ⑫ 条:否则复用旧对象 = 假绿)
        _http42.reset_sessions()

    print("\n=== 43. 架构体检的「重复实现」不许报同源假红 ===")
    import io as _io43
    from contextlib import redirect_stdout as _rs43

    import tools.arch_audit as _aa43

    # ① vendor 目标 ↔ 生成它的补丁:逐字同构是设计如此,报出来就是假红
    check("★ 同源判定:vendor 文件 ↔ 它的 vendor_patches 补丁 = 同源(不是重复实现)",
          _aa43.same_source_dup([
              "vendor.baidupan_transfer:quota_info",
              "tools.vendor_patches.baidupan_local:quota_info"]) is True)
    # ② ★ 反向:同一个模块里两个同构函数 = **真重复**(最该报的那种),
    #    早一版的"按来源去重"把这种也吞了 —— 判据必须恰好那一对
    check("★ 同一模块内两个同构函数仍算真重复(上一版判据把它们一起吞了)",
          _aa43.same_source_dup(["tests.smoke:Session.post",
                                 "tests.smoke:_fake_post_rl"]) is False)
    # ③ 跨源(两个不同 vendor 文件)也算真重复
    check("跨源同构(vendor A ↔ vendor B)仍要报",
          _aa43.same_source_dup(["vendor.weibo_search:WeiboSearchError.__init__",
                                 "vendor.zhihu_search:ZhihuSearchError.__init__"]
                                ) is False)
    # ④ 端到端:体检真跑一遍,输出里不该再出现 vendor_patches 那一类同源假红,
    #    同时**仍然**要看得到真重复(否则就是"把整节静音"式假绿)
    _buf43 = _io43.StringIO()
    with _rs43(_buf43):
        _rc43 = _aa43.main()
    _out43 = _buf43.getvalue()
    check("★ 体检输出不含 vendor↔补丁 的同源假红,但真重复还在(不是把整节静音)",
          "tools.vendor_patches" not in _out43
          and "tests.smoke:Session.post" in _out43 and _rc43 == 0,
          f"rc={_rc43} 同源残留={'tools.vendor_patches' in _out43}")

    print("\n=== 44. 体检里能看见 vendor 本地新增有没有被洗掉 ===")
    import tools.doctor as _doc44

    from tools import _extract_vendor as _xv44

    _ok44, _txt44, _note44 = _doc44.vendor_patch_status()
    check("★ 体检项:vendor 本地新增全在 ⇒ 判绿",
          _ok44 is True and _note44 == "", f"{_ok44}/{_txt44}/{_note44}")

    _orig44 = _xv44.verify
    _xv44.verify = lambda root=None: ["baidupan_transfer.py: 丢了 def quota_info("]
    try:
        _ok44, _txt44, _note44 = _doc44.vendor_patch_status()
    finally:
        _xv44.verify = _orig44
    # ★ 判红还不够:说明里必须带**修复命令**,否则用户只知道"坏了"不知道"怎么办"
    #   (体检的设计前提就是"状态 ≠ 动作")
    check("★ 补丁被洗掉 ⇒ 体检判红,且说明里带修复命令(不是只报红不给动作)",
          _ok44 is False and "_extract_vendor.py --verify" in _note44
          and "quota_info" in _note44, f"{_ok44}/{_txt44}/{_note44}")

    print("\n=== 45. 微博存活判据只认 200/404,其余一律'未知' ===")
    import app.infra.http as _http45

    from app.adapters.weibo import WeiboAdapter as _WB45

    class _Resp45:
        def __init__(self, code: int):
            self.status_code = code

        def json(self):
            raise ValueError("不是 JSON")

    _code45 = [200]

    def _fake45(ctx, method, url, cookie="", headers=None, timeout=15, **kw):
        if "container/getIndex" in url:
            return _Resp45(200)          # 指标那一路不关心(本组只验判据)
        return _Resp45(_code45[0])

    _orig45 = _http45.request_via
    _http45.request_via = _fake45
    try:
        _wb45 = _WB45()
        _u45 = "https://m.weibo.cn/detail/5001"
        _cases45 = [(200, True, ""), (404, False, "deleted"), (410, False, "deleted"),
                    (403, True, "probe_failed"), (429, True, "probe_failed"),
                    (500, True, "probe_failed")]
        for _c45, _exp_alive, _exp_reason in _cases45:
            _code45[0] = _c45
            _a45, _r45 = _wb45.check_alive(_u45, cookie="SUB=x")
            check(f"HTTP {_c45} ⇒ alive={_exp_alive} reason={_exp_reason or '活着'}",
                  _a45 is _exp_alive and _r45 == _exp_reason, f"{_a45}/{_r45}")

        # ★ 反假绿(第 ② 条:"操作成功返回"≠事情做成了):403 风控页 + 指标 ok:0
        #   两条路都认不出形态 ⇒ 必须 probe_failed,**不许判死也不许判活**。
        _code45[0] = 403
        _a45, _r45, _m45 = _wb45.probe(_u45, cookie="SUB=x")
        check("★ ok:0 + 403 风控页 ⇒ probe_failed(以前会被读成'帖子还在')",
              _a45 is True and _r45 == "probe_failed" and _m45 is None,
              f"{_a45}/{_r45}/{_m45}")
    finally:
        _http45.request_via = _orig45
        _http45.reset_sessions()

    print("\n=== 46. PostMetric 保留期清理:旧快照删得掉,每帖最新一条删不得 ===")
    from app.db.models import PostMetric as _PM46, PublishedPost as _PP46
    from app.services.strategist import _has_engagement as _eng46
    from app.services.survival import prune_metrics as _prune46

    with get_session_factory()() as _db46:
        from app.services.matrix import register as _reg46

        _acc46 = _reg46(_db46, "tieba", f"smoke-{uuid.uuid4().hex[:6]}",
                        domain="考研资料")
        _now46 = datetime.now()
        _old46 = _now46 - timedelta(days=45)        # 超默认 30 天保留期
        _mid46 = _now46 - timedelta(days=10)        # 保留期内
        # 帖子①:新旧混合(两条超龄 + 一条保留期内)
        _p146 = _PP46(account_id=_acc46.id, platform="tieba",
                      url="https://tieba.baidu.com/p/4601", tid="4601",
                      alive=True, published_at=_now46 - timedelta(days=42))
        # 帖子②:**只有超龄快照**(3 条全零互动)—— "死了还没回流"的帖,
        #   正是"剃掉最新一条会把判失败洗成不判失败"的靶子
        _p246 = _PP46(account_id=_acc46.id, platform="tieba",
                      url="https://tieba.baidu.com/p/4602", tid="4602",
                      alive=False, death_reason="deleted",
                      published_at=_now46 - timedelta(days=50))
        # 帖子③:没有快照(对照组:_has_engagement 没数据不判失败)
        _p346 = _PP46(account_id=_acc46.id, platform="tieba",
                      url="https://tieba.baidu.com/p/4603", tid="4603",
                      alive=True, published_at=_now46 - timedelta(days=42))
        _db46.add_all([_p146, _p246, _p346])
        _db46.commit()
        _db46.add_all([
            _PM46(post_id=_p146.id, ts=_now46 - timedelta(days=40)),
            _PM46(post_id=_p146.id, ts=_now46 - timedelta(days=38)),
            _PM46(post_id=_p146.id, ts=_mid46, replies=3, likes=4),
            _PM46(post_id=_p246.id, ts=_now46 - timedelta(days=47)),
            _PM46(post_id=_p246.id, ts=_now46 - timedelta(days=46)),
            _PM46(post_id=_p246.id, ts=_old46),
        ])
        _db46.commit()

        _n46 = _prune46(_db46, Settings(post_metric_retain_days=30))
        # ★ 查询必须 scope 到本组的三张帖:前面各组(20/42)也落 PostMetric,
        #   数全表会把别人的行算进来(第 ㉛ 条"清到被测查询的完整范围",
        #   首跑就在这里红过 —— 实现是对的,断言自己的视野是错的)
        _mine46 = [_p146.id, _p246.id, _p346.id]
        _left46 = _db46.query(_PM46).filter(
            _PM46.post_id.in_(_mine46)).all()
        _kept246 = sum(1 for m in _left46 if m.post_id == _p246.id)
        check("超龄旧快照被删掉(40/38/47/46 天前共 4 条)",
              _n46 == 4, f"删除 {_n46} 条")
        check("保留期内的快照不动(帖子① 10 天前那条还在)",
              any(m.post_id == _p146.id and m.ts == _mid46
                  for m in _left46), f"本组剩 {len(_left46)} 条")
        check("★ 每帖最新一条永留,哪怕超龄(帖子② 45 天前那条没被删)",
              _kept246 == 1, f"帖子② 剩 {_kept246} 条")
        check("清理后本组夹具只剩 2 条(每帖各留最新一条,不是全表清空)",
              len(_left46) == 2, f"剩 {len(_left46)} 条")
        # --- 读判据保护:删数据不许把"判失败"洗成"不判失败" ---
        #   _has_engagement:没有快照 → True(没数据不判失败);有快照且
        #   replies+likes==0 → False(判失败)。帖子②剃成空 ⇒ 翻 True。
        check("★ 清理后 _has_engagement 仍读到帖子②的快照(零互动仍判失败)",
              _eng46(_db46, _p246.id) is False,
              "最新快照被删就会翻成 True(没数据不判失败)")
        check("对照组:没有快照的帖子③ ⇒ _has_engagement 为 True(没数据不判失败)",
              _eng46(_db46, _p346.id) is True)
        # --- 保留期天数真的读配置(换值换行为,不是假配置) ---
        _db46.add(_PM46(post_id=_p146.id, ts=_now46 - timedelta(days=9)))
        _db46.commit()
        _n46b = _prune46(_db46, Settings(post_metric_retain_days=7))
        _left46b = _db46.query(_PM46).filter(
            _PM46.post_id.in_(_mine46)).all()
        check("保留期读配置(7 天 ⇒ 帖子① 9 天前那条被删,10 天前的最新一条仍留)",
              _n46b == 1 and len(_left46b) == 2,
              f"删除 {_n46b} 条,本组剩 {len(_left46b)} 条")
        # --- ≤0 = 显式关掉清理(不是"默认不清"的歧义) ---
        _db46.add(_PM46(post_id=_p146.id, ts=_now46 - timedelta(days=100)))
        _db46.commit()
        _n46c = _prune46(_db46, Settings(post_metric_retain_days=0))
        _left46c = _db46.query(_PM46).filter(
            _PM46.post_id.in_(_mine46)).all()
        check("保留期配 0 ⇒ 关掉清理,一条不删(显式语义)",
              _n46c == 0 and len(_left46c) == 3,
              f"删除 {_n46c} 条,本组剩 {len(_left46c)} 条")
        # --- 幂等:再跑一遍默认保留期,没有新超龄行就不动 ---
        check("重复清理幂等(没有新超龄行 ⇒ 删 0 条)",
              _prune46(_db46, Settings(post_metric_retain_days=30)) == 0)

        # --- 假接线检查:prune 写了没人调 = 白写(audit 作业才是调用点) ---
        import app.services.scheduler as _sch46
        import app.services.survival as _surv46

        _calls46: list[int] = []
        _orig_prune46 = _surv46.prune_metrics
        _surv46.prune_metrics = lambda db, st=None: (_calls46.append(1), 0)[1]
        try:
            _sch46._run_audit()
        finally:
            _surv46.prune_metrics = _orig_prune46
        check("★ audit 作业真的调用 prune_metrics(不是写了没人调的假接线)",
              len(_calls46) == 1, f"调用 {len(_calls46)} 次")

        _drop_account(_db46, _acc46)

    print("\n=== 47. 网盘自检容量判据:超阈值必须判红(不是只进文案) ===")
    import app.services.pan_accounts as _pa47

    from app.services.pan_health import run_checks as _rc47
    from app.services.pan_health import tick as _tick47

    class _Cred47:
        """pan_health 的容量分支只碰 `.cookie` 和 `.short` 两个属性。"""

        def __init__(self, label, cookie):
            self.kind = "baidu"
            self.label = label
            self.cookie = cookie
            self.account_id = 1
            self.source = "pool"

        @property
        def short(self):
            return f"baidu/{self.label}"

    _TB47 = 1024 ** 4

    def _st47(warn=0.9):
        # ★ webhook 显式留空:冒烟不许因为 .env 里配了通知就真发出去
        return Settings(pan_quota_warn_ratio=warn, alert_webhook_url="")

    # 配额桩:可以是固定 dict,也可以是 cookie → dict 的 lambda(多号池用)
    _quota47 = {"v": None}
    _pool47 = {"v": []}

    def _q47(cookie, st=None, timeout=30.0, force=False, kind="baidu"):
        _v = _quota47["v"]
        return _v(cookie) if callable(_v) else _v

    _orig_pool47 = _pa47.pool
    _orig_quota47 = _pa47.quota_for
    _pa47.pool = lambda db, kind=None, st=None, include_disabled=False: _pool47["v"]
    _pa47.quota_for = _q47
    try:
        with get_session_factory()() as _db47:
            from sqlalchemy import select as _sel47

            def _cap47(st):
                _res = _rc47(_db47, st)
                return next(c for c in _res["checks"] if c["key"] == "capacity")

            # ① 没有号 ⇒ 不猜不报
            _pool47["v"] = []
            _c = _cap47(_st47())
            check("没有百度号 ⇒ capacity 判绿且说明'不猜也不报'",
                  _c["ok"] is True and "没有百度账号" in _c["message"],
                  _c["message"][:50])
            # ② 健康号(50%)⇒ 判绿
            _pool47["v"] = [_Cred47("一号", "BDUSS=a")]
            _quota47["v"] = {"ok": True, "total": 2 * _TB47, "used": _TB47,
                             "left": _TB47, "blocked": False, "reason": ""}
            _c = _cap47(_st47())
            check("使用率 50% < 阈值 ⇒ capacity 判绿",
                  _c["ok"] is True, _c["message"][:60])
            # ③ 超阈值(95%)⇒ 必须判红 + warning 级 + 文案带阈值
            _quota47["v"] = {"ok": True, "total": 100 * _TB47, "used": 95 * _TB47,
                             "left": 5 * _TB47, "blocked": False, "reason": ""}
            _c = _cap47(_st47())
            check("★ 使用率 95% ≥ 阈值 ⇒ capacity 判红(以前只进文案,恒绿)",
                  _c["ok"] is False and _c["level"] == "warning"
                  and "超过阈值 90%" in _c["message"],
                  f"ok={_c['ok']} level={_c['level']}")
            # ④ 边界:恰好 90%(含等于)判红;差一点判绿
            _quota47["v"] = {"ok": True, "total": 1000, "used": 900,
                             "left": 100, "blocked": False, "reason": ""}
            check("边界:恰好等于阈值(90%)也判红(≥ 不是 >)",
                  _cap47(_st47())["ok"] is False)
            _quota47["v"] = {"ok": True, "total": 1000, "used": 899,
                             "left": 101, "blocked": False, "reason": ""}
            check("边界:差一点(89.9%)判绿", _cap47(_st47())["ok"] is True)
            # ⑤ 全被锁 ⇒ critical + "所有号都写不了"
            _quota47["v"] = {"ok": True, "total": 100 * _TB47, "used": 10 * _TB47,
                             "left": 90 * _TB47, "blocked": True,
                             "reason": "空间不足,请升级"}
            _c = _cap47(_st47())
            check("全被锁 ⇒ critical 且文案说'所有号都写不了'",
                  _c["ok"] is False and _c["level"] == "critical"
                  and "所有号都写不了" in _c["message"], _c["level"])
            # ⑥ 探针失败 ⇒ 不据此下结论(不知道 ≠ 满)
            _quota47["v"] = {"ok": False, "reason": "接口超时"}
            _c = _cap47(_st47())
            check("配额探针失败 ⇒ 不据此下结论(放行,不知道 ≠ 满)",
                  _c["ok"] is True and "不据此下结论" in _c["message"],
                  _c["message"][:60])
            # ⑦ 阈值读配置,不是写死 0.9
            _quota47["v"] = {"ok": True, "total": 1000, "used": 600,
                             "left": 400, "blocked": False, "reason": ""}
            check("阈值读配置(配 0.5 ⇒ 60% 也判红,不是写死 0.9)",
                  _cap47(_st47(0.5))["ok"] is False
                  and _cap47(_st47(0.9))["ok"] is True)
            # ⑧ 多号池:任一号超阈值就预警(另一个号健康也报)
            _pool47["v"] = [_Cred47("一号", "BDUSS=a"), _Cred47("二号", "BDUSS=b")]
            _quota47["v"] = lambda ck: (
                {"ok": True, "total": 100 * _TB47, "used": 95 * _TB47,
                 "left": 5 * _TB47, "blocked": False, "reason": ""}
                if ck == "BDUSS=a" else
                {"ok": True, "total": 100 * _TB47, "used": 50 * _TB47,
                 "left": 50 * _TB47, "blocked": False, "reason": ""})
            _c = _cap47(_st47())
            check("★ 多号池:一个超阈值就判红(另一个健康也报 —— 阈值是预警不是闸门)",
                  _c["ok"] is False and "一号" in _c["message"]
                  and "二号" in _c["message"], _c["message"][:80])
            # ⑨ 告警接线:判红要有人看见,恢复要自动消警
            from app.db.models import Alert as _Al47

            _quota47["v"] = {"ok": True, "total": 100 * _TB47, "used": 95 * _TB47,
                             "left": 5 * _TB47, "blocked": False, "reason": ""}
            _tick47(_db47, _st47())
            _db47.expire_all()
            _a47 = _db47.scalars(_sel47(_Al47).where(
                _Al47.kind == "pan_health", _Al47.key == "capacity")).all()
            check("★ 超阈值 ⇒ tick 落 pan_health/capacity 告警(判红要有人看见)",
                  any(a.resolved_at is None for a in _a47), f"{len(_a47)} 条")
            _quota47["v"] = {"ok": True, "total": 100 * _TB47, "used": 10 * _TB47,
                             "left": 90 * _TB47, "blocked": False, "reason": ""}
            _tick47(_db47, _st47())
            _db47.expire_all()
            _a47 = _db47.scalars(_sel47(_Al47).where(
                _Al47.kind == "pan_health", _Al47.key == "capacity")).all()
            check("清空间后 ⇒ 容量告警自动消(恢复确认纪律)",
                  bool(_a47) and all(a.resolved_at is not None for a in _a47),
                  f"{len(_a47)} 条")
    finally:
        _pa47.pool = _orig_pool47
        _pa47.quota_for = _orig_quota47

    print("\n=== 48. 「排过」≠「发过」:素材间隔/相似度都只认真实发布 ===")
    from app.services.matrix import material_reuse_ok as _mro48
    from app.services import publisher as _pub48

    with get_session_factory()() as _db48:
        from app.services.matrix import register as _reg48

        # ---- 素材间隔:任务状态不占坑,真实发布才占坑 ----
        _acc48 = _reg48(_db48, "tieba", f"smoke-{uuid.uuid4().hex[:6]}",
                        domain="考研资料")
        _acc48.state = "healthy"
        _acc48.warm_level = 60
        _acc48.cooldown_until = None
        _db48.add(_acc48)
        _db48.commit()
        _st48 = Settings(material_reuse_interval_h=2,
                         similarity_window_hours=24, alert_webhook_url="")
        _body48 = "考研数学一真题整理,含 2010-2025 全套解析,链接自取哦"

        def _mat48(tag):
            _m = Material(title=f"间隔测试料-{tag}", body=_body48,
                          domain="考研资料", state="pending")
            _db48.add(_m)
            _db48.commit()
            return _m

        # ① pending 任务(没有发布记录)⇒ 不占坑
        _m1 = _mat48("pending")
        _db48.add(PublishTask(material_id=_m1.id, account_id=_acc48.id,
                              status="pending"))
        _db48.commit()
        ok, why = _mro48(_db48, _m1.id, _st48)
        check("★ pending 任务不占坑(一条都没发过,凭什么拦投放)",
              ok, why)
        # ② failed 任务 ⇒ 不占坑
        _m2 = _mat48("failed")
        _db48.add(PublishTask(material_id=_m2.id, account_id=_acc48.id,
                              status="failed", fail_reason="适配器炸了"))
        _db48.commit()
        ok, why = _mro48(_db48, _m2.id, _st48)
        check("failed 任务不占坑(硬失败没发出去,间隔无从谈起)", ok, why)
        # ③ cancelled 任务 ⇒ 不占坑
        _m3 = _mat48("cancelled")
        _db48.add(PublishTask(material_id=_m3.id, account_id=_acc48.id,
                              status="cancelled", fail_reason="重试耗尽"))
        _db48.commit()
        ok, why = _mro48(_db48, _m3.id, _st48)
        check("cancelled 任务不占坑(放弃的任务更不是发布)", ok, why)
        # ④ done 任务 + 真实发布记录(1 小时前,窗口 2h)⇒ 拦
        _m4 = _mat48("done-in")
        _t4 = PublishTask(material_id=_m4.id, account_id=_acc48.id,
                          status="done")
        _db48.add(_t4)
        _db48.commit()
        _db48.add(PublishedPost(task_id=_t4.id, account_id=_acc48.id,
                                platform="tieba",
                                url="https://tieba.baidu.com/p/48001",
                                tid="48001", alive=True,
                                published_at=datetime.now() - timedelta(hours=1)))
        _db48.commit()
        ok, why = _mro48(_db48, _m4.id, _st48)
        check("真发过(窗口内)⇒ 素材间隔拦得住", not ok and "间隔" in why, why)
        # ⑤ 发布记录超出窗口(3 小时前)⇒ 放行 —— 窗口真的在起作用
        _m5 = _mat48("done-out")
        _t5 = PublishTask(material_id=_m5.id, account_id=_acc48.id,
                          status="done")
        _db48.add(_t5)
        _db48.commit()
        _db48.add(PublishedPost(task_id=_t5.id, account_id=_acc48.id,
                                platform="tieba",
                                url="https://tieba.baidu.com/p/48002",
                                tid="48002", alive=True,
                                published_at=datetime.now() - timedelta(hours=3)))
        _db48.commit()
        ok, why = _mro48(_db48, _m5.id, _st48)
        check("发布超窗(3h > 2h)⇒ 放行(窗口不是永远拦)", ok, why)

        # ---- 相似度门:failed 任务的物料不算"已发" ----
        _gacc = _reg48(_db48, "tieba", f"smoke-{uuid.uuid4().hex[:6]}",
                       domain="设计素材")
        _gacc.state = "healthy"
        _gacc.warm_level = 60
        _gacc.cooldown_until = None
        _db48.add(_gacc)
        _db48.commit()
        _gbody = "设计素材包 PS 分层源文件 2026 版,看完记得点点关注"
        _gm1 = Material(title="相似度-失败任务料", body=_gbody,
                        domain="设计素材", state="pending")
        _db48.add(_gm1)
        _db48.commit()
        _db48.add(PublishTask(material_id=_gm1.id, account_id=_gacc.id,
                              status="failed", fail_reason="被限流"))
        _db48.commit()
        _gcand = Material(title="相似度-候选料", body=_gbody,
                          domain="设计素材", state="pending")
        _db48.add(_gcand)
        _db48.commit()
        # ★ 静默时段桩:夜审窗口 22:00-08:59 覆盖默认静默段(1-7 点),
        #   不桩会把"第 8 关"的拦截读成"第 4 关"的(照第 16 组打法)
        _orig_qh48 = _pub48.in_quiet_hours
        _pub48.in_quiet_hours = lambda *a, **k: False
        try:
            _gok, _gwhy = _pub48.Gate(_db48, _st48).check(_gacc, _gcand)
            check("★ failed 任务的物料不算'已发'(相似度门不误拦)",
                  _gok, _gwhy)
            # ⑥ 再补一条"真发过"的相同正文 ⇒ 同一道门必须拦得住
            _gm2 = Material(title="相似度-已发料", body=_gbody,
                            domain="设计素材", state="used")
            _db48.add(_gm2)
            _db48.commit()
            _t6 = PublishTask(material_id=_gm2.id, account_id=_gacc.id,
                              status="done")
            _db48.add(_t6)
            _db48.commit()
            _db48.add(PublishedPost(task_id=_t6.id, account_id=_gacc.id,
                                    platform="tieba",
                                    url="https://tieba.baidu.com/p/48003",
                                    tid="48003", alive=True,
                                    published_at=datetime.now()))
            _db48.commit()
            _gok2, _gwhy2 = _pub48.Gate(_db48, _st48).check(_gacc, _gcand)
            check("★ 真发过相同正文 ⇒ 相似度门拦得住(证明上一关不是形同虚设)",
                  (not _gok2) and "太像" in _gwhy2, _gwhy2)
        finally:
            _pub48.in_quiet_hours = _orig_qh48
        _drop_account(_db48, _acc48)
        _drop_account(_db48, _gacc)

    # ★ 账号卫生总闸(2026-10-22 夜审第 4 轮):各组 register 的号用完即清,
    #   只许留第 3 组那个 `.first()` fixture(146 行的 a —— 后面 7/8/11/15/
    #   24 组都靠 `db.query(Account).first()` 取它,validate_isolation 的
    #   "本机出口"告警也靠它这个裸号)。哪组再漏删,这里直接红:
    #   "池子被前人的行占着"是第 ㉛ 条,账号版同理。
    with get_session_factory()() as _db_fin:
        from app.db.models import Account as _AC_fin

        _n_acc_fin = _db_fin.query(_AC_fin).count()
        check("各组注册的号用完即清(账号池里只留 .first() fixture)",
              _n_acc_fin == 1, f"{_n_acc_fin} 个号")

    print("\n=== 49. 凭据 debug 日志里的临时密钥必须是真的 ===")
    # ★ 2026-10-26 夜审第 4 轮:`_fernet()` 没配 secret_key 时走固定口令
    #   `dev-insecure` 确定性派生,debug 日志会打印"本次临时密钥"。旧代码
    #   在那里现生成一个**随机** key 打出去(`Fernet.generate_key()`)——
    #   日志写着"本次临时密钥",给的却是一个从未参与加解密的 key,照它排查
    #   "凭据为什么解不开"会被彻底带偏(假接线:看着打印了 key,实际接的是
    #   别的东西)。本轮把日志锚到**真正在用的**密钥上,并用端到端断言锁住:
    #   日志里那个 key 必须真的能解开 `encrypt()` 产出的 blob。
    #   ⚠️ 本机 .env 配了 SECRET_KEY ⇒ 不写桩的话这条路径**从来没被跑到过**,
    #   打桩强制走"没配 secret_key + debug"分支(与第 16 组静默时段同款打法)。
    import logging as _logging49

    import app.infra.credentials as _cred49
    from config.settings import Settings as _Settings49
    from cryptography.fernet import Fernet

    class _Cap49(_logging49.Handler):
        def __init__(self):
            super().__init__()
            self.msgs: list[str] = []

        def emit(self, record):
            self.msgs.append(record.getMessage())

    def _run_fernet49(debug: bool) -> tuple[str, list[str]]:
        """打桩走临时密钥路径,返回 (encrypt 产出的 blob, 捕获到的日志)。"""
        _orig_gs49 = _cred49.get_settings
        _orig_warned49 = _cred49._WARNED
        _cred49.get_settings = lambda: _Settings49(secret_key="", debug=debug)
        _cred49._WARNED = False          # dedup 旗标复位,让 warning 真打一次
        _cap49 = _Cap49()
        _lg49 = _logging49.getLogger("app.infra.credentials")
        _old_lv49 = _lg49.level
        _lg49.setLevel(_logging49.DEBUG)
        _lg49.addHandler(_cap49)
        try:
            return _cred49.encrypt("smoke-temp-key-49"), _cap49.msgs
        finally:
            _lg49.removeHandler(_cap49)
            _lg49.setLevel(_old_lv49)
            _cred49.get_settings = _orig_gs49
            _cred49._WARNED = _orig_warned49

    def _dec_with49(key: str, blob: str) -> str:
        """用日志里那个 key 解 blob;解不开返回空串(**不许抛** ——
        与 `credentials.decrypt` 同款鲁棒:错误密钥抛 InvalidToken,
        测试若让它抛出去,旧构型下是整个冒烟 traceback 而不是断言判红)。"""
        try:
            return Fernet(key.encode()).decrypt(blob.encode()).decode()
        except Exception:  # noqa: BLE001
            return ""

    _blob49, _recs49 = _run_fernet49(True)
    _key49 = next((r.split("本次临时密钥:", 1)[1].strip()
                   for r in _recs49 if "本次临时密钥:" in r), "")
    check("★ debug 日志打印的临时密钥**真的能解开**模块加密的 blob"
          "(不是随机 key —— 旧构型这里必红)",
          bool(_key49) and _dec_with49(_key49, _blob49) == "smoke-temp-key-49",
          _key49[:24] or "日志里没有密钥")
    _blob49b, _recs49b = _run_fernet49(False)
    check("非 debug 模式不打印密钥本体(只提示去 .env 生成)",
          not any("本次临时密钥:" in r for r in _recs49b)
          and any(".env" in r for r in _recs49b),
          f"{len(_recs49b)} 条日志")
    _blob49c, _recs49c = _run_fernet49(True)
    _key49c = next((r.split("本次临时密钥:", 1)[1].strip()
                    for r in _recs49c if "本次临时密钥:" in r), "")
    check("临时密钥确定性派生(同一进程两次调用同一个,加密互相解得开)",
          _key49c == _key49 and _dec_with49(_key49c, _blob49c)
          == "smoke-temp-key-49")

    print("\n" + "=" * 60)
    if FAILS:
        print(f"✗ {len(FAILS)} 项未通过:{FAILS}")
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
