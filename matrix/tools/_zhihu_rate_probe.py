# -*- coding: utf-8 -*-
"""知乎读接口**频率阈值**阶梯实验（只读，不改任何状态）。

## 要回答的问题

2026-11-25 现场：
- 12:11 `zhihu_unhuman.py --account 5 --probe` → voters **200**（读侧已恢复）
- 12:14 脚本里以 1.2s 间隔连打 voters+comments（3 组）→ **全部 403**
- 12:16 之后 10s 间隔单打 → 仍 **403**

于是浮现一个与"账号被封"完全不同的解释：**unhuman 是频率惩罚窗口，不是账号级
永久降权**。一旦在短时间内打够若干个读请求就被打进 unhuman 通道，之后需要
静默一段时间才恢复。

若成立，存活巡检（20 条帖 × 2 请求 / 20 分钟 ≈ 2880 次/天）就是**系统自己
把好号打成 unhuman** 的元凶 —— 这比"#5 被平台封了"要好治得多。

## 阶梯设计（每一步之间都留足静默，避免互相污染）

    S1  静默 300s 后单请求        → 惩罚窗口有多长
    S2  静默  60s 后单请求        → 是否 1 分钟就够
    S3  15s × 3 连发              → 15s 间隔能否承受
    S4  45s × 3 连发              → 45s 间隔能否承受

用法：
    env -u PYTHONPATH "C:/Program Files/Python313/python.exe" -X utf8 \
        tools/_zhihu_rate_probe.py [--account 5] [--aid 2108...]
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account, PublishedPost  # noqa: E402


def _session(account):
    """按该号存档指纹 + 出口建会话（与 zhihu_unhuman.py 同一套）。"""
    from app.adapters.zhihu import ZhihuAdapter
    from app.infra.credentials import credential_of
    from app.infra.http import session_for

    cookie = credential_of(account, "cookie")
    if not cookie:
        raise SystemExit(f"账号 #{account.id} 没有 cookie")
    return session_for(ZhihuAdapter.ctx(account, xhr=True), cookie), cookie


def _latest_aid(db, account_id: int) -> str:
    rows = db.scalars(select(PublishedPost).where(
        PublishedPost.platform == "zhihu",
        PublishedPost.account_id == account_id).order_by(
        PublishedPost.id.desc()).limit(5)).all()
    for r in rows:
        import re
        m = re.search(r"/answer/(\d+)", r.url or "")
        if m:
            return m.group(1)
    raise SystemExit("库里没有该号已发回答 id")


def _hit(sess, aid: str, tag: str) -> int:
    """打一次 voters，返回状态码。判据只看 200 / 403。"""
    t0 = time.time()
    try:
        r = sess.get(
            f"https://www.zhihu.com/api/v4/answers/{aid}/voters?limit=1",
            timeout=15)
        code = r.status_code
        body = (r.text or "")[:70].replace("\n", " ")
    except Exception as exc:  # noqa: BLE001
        code, body = -1, f"{exc.__class__.__name__}: {exc}"
    print(f"  [{tag}] HTTP {code}  {time.time()-t0:.2f}s  {body}", flush=True)
    return code


def _quiet(sec: int, why: str) -> None:
    print(f"  … 静默 {sec}s（{why}）", flush=True)
    time.sleep(sec)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--aid", default="")
    args = ap.parse_args()

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            raise SystemExit(f"账号 #{args.account} 不存在")
        aid = args.aid or _latest_aid(db, acc.id)
        sess, _ = _session(acc)

    print(f"账号 #{args.account} {acc.nickname}  回答 {aid}", flush=True)
    result: dict[str, list[int]] = {}

    print("\n[S1] 静默 300s 后单请求 —— 惩罚窗口长度", flush=True)
    _quiet(300, "等惩罚窗口自然过期")
    result["S1_after300s"] = [_hit(sess, aid, "S1")]

    print("\n[S2] 静默 60s 后单请求 —— 1 分钟够不够", flush=True)
    _quiet(60, "回到基线")
    result["S2_after60s"] = [_hit(sess, aid, "S2")]

    print("\n[S3] 15s × 3 连发", flush=True)
    _quiet(60, "先回到基线")
    seq = []
    for i in range(3):
        seq.append(_hit(sess, aid, f"S3-{i+1}"))
        if i < 2:
            time.sleep(15)
    result["S3_gap15"] = seq

    print("\n[S4] 45s × 3 连发", flush=True)
    _quiet(300, "从 S3 的惩罚里恢复")
    seq = []
    for i in range(3):
        seq.append(_hit(sess, aid, f"S4-{i+1}"))
        if i < 2:
            time.sleep(45)
    result["S4_gap45"] = seq

    print("\n==== 汇总 ====", flush=True)
    for k, v in result.items():
        ok = sum(1 for c in v if c == 200)
        print(f"{k:16} {v}  成功 {ok}/{len(v)}", flush=True)

    # 判读：全 200 = 该间隔安全；出现 403 = 该间隔会触发惩罚
    print("\n判读：")
    if all(c == 200 for c in result.get("S3_gap15", [])):
        print("  15s 间隔安全 → 巡检限速 ≥15s/请求即可长期存活")
    elif all(c == 200 for c in result.get("S4_gap45", [])):
        print("  15s 会触发、45s 安全 → 巡检限速 ≥45s/请求")
    else:
        print("  45s 仍触发 → 需要更长间隔或减少单账号请求总量")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
