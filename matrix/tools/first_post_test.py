# -*- coding: utf-8 -*-
"""首帖试验:用还没养够分的**新号**真发一篇,验证端到端链路。

为什么要这个工具(2026-11-09):
  新号接进来,warm=0,按规矩要养 3 天到 40 分才能发。但整条发布链路
  (门禁→适配器→编辑器→发布→跳转→记账)在新号上从来没跑过 —— 老号
  全挂在"编辑器静默不挂载",新号是不是也一样,只能真发一次才知道。
  与其等三天再发现不行,不如第一天用一篇**纯干货、无引流**的内容试。

安全边界(三道,缺一不发):
  1. 必须是**真首帖**:该号 PublishedPost 数为 0。发过一次就再也走不了这条路。
  2. 必须是显式人工确认:不传 --yes 只做体检不发送。
  3. 豁免只覆盖"发育分/unknown 状态",出口同源、内容体检、相似度、
     24h 额度等其余门禁**全部照旧**(它们才是防封的主力)。

留痕:发之前写一条 account_event(kind=first_post_test),注明这是豁免发的。
事后看库能一眼分清"哪篇是养够分正常发的,哪篇是试验发的"。

用法:
  python -X utf8 tools/first_post_test.py --account 6 --material 22        # 只体检
  python -X utf8 tools/first_post_test.py --account 6 --material 22 --yes  # 真发
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import (  # noqa: E402
    Account,
    AccountEvent,
    Material,
    PublishedPost,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--material", type=int, required=True)
    ap.add_argument("--yes", action="store_true", help="真的发出去")
    a = ap.parse_args()

    with get_session_factory()() as db:
        acc = db.get(Account, a.account)
        mat = db.get(Material, a.material)
        if not acc or not mat:
            print("✗ 账号或素材不存在")
            return 1

        name = acc.nickname or acc.label
        print(f"账号 #{acc.id}「{name}」 {acc.platform} state={acc.state} "
              f"warm={acc.warm_level} enabled={acc.enabled}")
        print(f"素材 #{mat.id}「{mat.title}」 {len(mat.body)} 字 "
              f"hint={mat.platform_hint} state={mat.state}")

        # ---- 安全边界 1:真首帖 ----
        n = db.scalar(select(func.count()).select_from(PublishedPost)
                      .where(PublishedPost.account_id == acc.id)) or 0
        print(f"该号历史发布数:{n}")
        if n:
            print("✗ 这不是首帖 —— 首帖试验通道只对 0 发布记录的号开放")
            return 1

        # ---- 状态与素材一致性 ----
        if not acc.enabled:
            print("✗ 账号未启用")
            return 1
        if acc.state not in ("unknown", "healthy"):
            print(f"✗ 账号状态 {acc.state} 不在可试验范围(只许 unknown/healthy)")
            return 1
        if mat.state != "pending":
            print(f"✗ 素材状态 {mat.state} 不是 pending")
            return 1
        if mat.platform_hint and mat.platform_hint != acc.platform:
            print(f"✗ 素材平台 {mat.platform_hint} 与账号 {acc.platform} 不符")
            return 1
        if acc.in_cooldown:
            print("✗ 账号在冷却中")
            return 1

        if not a.yes:
            print("\n体检通过。加 --yes 才真的发出去。")
            return 0

        db.add(AccountEvent(
            account_id=acc.id, kind="first_post_test",
            note=(f"首帖试验:豁免发育分门槛(warm={acc.warm_level})与 unknown 状态,"
                  f"发素材#{mat.id}「{mat.title[:30]}」;其余门禁照旧")))
        db.commit()

    from app.services.publisher import publish

    with get_session_factory()() as db:
        acc = db.get(Account, a.account)
        mat = db.get(Material, a.material)
        print("\n开始发布……")
        res = publish(db, acc, mat, None, first_post_test=True)
        if res.ok:
            print(f"✓ 发布成功:{res.url}")
            print(f"  账号状态:{acc.state} warm={acc.warm_level}")
            print(f"  素材:{mat.state}")
            return 0
        print(f"✗ 发布失败:{res.error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
