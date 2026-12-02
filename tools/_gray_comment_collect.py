# -*- coding: utf-8 -*-
"""一次性灰度:只跑 贴吧#4 的 comment / 微博#3 的 collect 一条真号动作。

为什么要专门脚本(2026-11-28):
  - 全局 warm_round / API / Web 按钮都是**整轮全号全动作**,会连别的号和
    sign(连签20吧)一起跑 —— 灰度不能这么干;
  - PROB 是模块级硬编码、没有 env 通道,改代码要重启;这里在**本进程内**
    monkeypatch,进程退出即恢复,不碰源码、不重启服务;
  - 走完整 `warm_account` 链路(排程→文案闸→真实判据→WarmLog),但隔离
    状态机/积分/一致性/休眠副作用 —— 只验证"这条动作成没成",不改养号
    发育状态和发帖门禁。

隔离清单(全部 try/finally 还原):
  PROB[comment/collect]=1.0  → 概率门恒过
  pick_actions()             → 只返回 1 条目标动作(绕过 1/16 抽中率)
  _nap()                     → no-op(不等 20-120s)
  AccountHub.report/add_warm → no-op(不改 state/warm_level/冷却)
  _refresh_consistency       → no-op(不碰发帖门禁)
  _llm_ready                 → False(评论走兜底池,不打外部 LLM)
  acc.next_warm_at           → 临时置 None 绕过调度闸,跑完还原

WarmLog 照常写(这是成功判据的本据,也是跨轮去重的依据)。

用法:
  python -m tools._gray_comment_collect --dry          # 预演:只打印将发的动作/文案
  python -m tools._gray_comment_collect --apply        # 真发(默认各 1 条)
  python -m tools._gray_comment_collect --apply --only comment
"""
from __future__ import annotations

import argparse
import sys


def _build_action(db, acc, kind, st):
    """按 kind 生成一条 WarmAction,复用生产排程的素材/文案闸。"""
    from app.adapters.base import WarmAction
    from app.services import warmer

    if kind == "comment":
        tids = warmer.pick_thread_ids(db, acc.platform)
        done = {str(x) for x in db.scalars(
            __import__("sqlalchemy").select(warmer.WarmLog.target).where(
                warmer.WarmLog.account_id == acc.id,
                warmer.WarmLog.action == "comment",
                warmer.WarmLog.ok.is_(True))).all() if x}
        fresh = [t for t in tids if t not in done]
        if not fresh:
            return None, "贴吧无可评素材(pick_thread_ids 空或全评过)"
        tid = fresh[0]
        from app.services.warm_comment import make_comment
        payload = make_comment(db, acc, tid, st)
        if not payload:
            return None, f"tid={tid} 未生成合规文案"
        return WarmAction(kind="comment", target=tid, payload=payload), ""

    if kind == "collect":
        mids = warmer.pick_collect_mids(db, acc.platform)
        done = {str(x) for x in db.scalars(
            __import__("sqlalchemy").select(warmer.WarmLog.target).where(
                warmer.WarmLog.account_id == acc.id,
                warmer.WarmLog.action == "collect",
                warmer.WarmLog.ok.is_(True))).all() if x}
        fresh = [m for m in mids if m not in done]
        if not fresh:
            return None, "微博无可收藏素材"
        return WarmAction(kind="collect", target=fresh[0]), ""

    return None, f"不支持的灰度动作 {kind}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评论/收藏单动作灰度")
    ap.add_argument("--apply", action="store_true", help="真发;不带则只预演")
    ap.add_argument("--dry", action="store_true", help="同默认:只预演")
    ap.add_argument("--only", choices=("comment", "collect"), default="")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.services import warmer
    from config.settings import get_settings

    st = get_settings()
    targets = [("comment", 4), ("collect", 3)]
    if args.only:
        targets = [(k, i) for k, i in targets if k == args.only]

    # 保存现场
    old_prob = dict(warmer.PROB)
    old_pick = warmer.pick_actions
    old_nap = warmer._nap
    old_refresh = warmer._refresh_consistency
    from app.services.account_hub import AccountHub
    old_report = AccountHub.report
    old_addwarm = AccountHub.add_warm
    from app.services import warm_comment
    old_llm = warm_comment._llm_ready

    results: list[tuple] = []
    try:
        # ★ 临时调高概率门 + 隔离副作用
        warmer.PROB["comment"] = 1.0
        warmer.PROB["collect"] = 1.0
        warmer._nap = lambda *a, **kw: None
        warmer._refresh_consistency = lambda *a, **kw: None
        AccountHub.report = lambda self, acc, ok, *a, **kw: None
        AccountHub.add_warm = lambda self, acc, *a, **kw: None
        warm_comment._llm_ready = lambda st: False   # 兜底文案,不打外部 LLM

        db = get_session_factory()()
        try:
            for kind, acc_id in targets:
                acc = db.get(Account, acc_id)
                if acc is None:
                    results.append((kind, acc_id, "账号不存在", ""))
                    continue
                # 用闭包注入单动作(绕过 1/16 抽中率)
                action, why = _build_action(db, acc, kind, st)
                if action is None:
                    results.append((kind, acc_id, "无素材", why))
                    continue
                warmer.pick_actions = (lambda a=action: (lambda *x, **y: [a]))()

                if not args.apply:
                    results.append((kind, acc_id, "预演",
                                    f"target={action.target!r} "
                                    f"payload={action.payload!r}" if kind == "comment"
                                    else f"target={action.target!r}"))
                    continue

                # 临时绕过调度闸(跑完还原)
                old_next = acc.next_warm_at
                acc.next_warm_at = None
                db.commit()
                try:
                    out = warmer.warm_account(db, acc, st)
                    results.append((kind, acc_id, "已发", str(out)))
                finally:
                    acc.next_warm_at = old_next
                    db.commit()
        finally:
            db.close()
    finally:
        # ★ 恢复现场(进程内,不碰源码)
        warmer.PROB.clear()
        warmer.PROB.update(old_prob)
        warmer.pick_actions = old_pick
        warmer._nap = old_nap
        warmer._refresh_consistency = old_refresh
        AccountHub.report = old_report
        AccountHub.add_warm = old_addwarm
        warm_comment._llm_ready = old_llm

    for kind, acc_id, status, detail in results:
        print(f"[{kind}] #{acc_id} {status}: {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
