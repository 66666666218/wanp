# -*- coding: utf-8 -*-
"""知乎发帖夜测(2026-11-06 00:00,automation 5d44d8c0)。

流程:
1. 低风险探针:zh2 一次 browse(登录态探测,白名单低风险动作)
2. 探针通过 → AccountHub.note_relogin 恢复(relogin 流程)
3. 直接落 publish_task(素材#13,链#1378 夸克 done)→ run_task 单发执行
4. 成功则探活文章 URL
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    from datetime import datetime

    from app.db.database import get_session_factory
    from app.db.models import Account, Material, PublishTask
    from app.services.account_hub import AccountHub
    from app.services.scheduler import run_task
    from config.settings import get_settings

    st = get_settings()
    db = get_session_factory()()
    try:
        acc = db.get(Account, 2)
        mat = db.get(Material, 13)
        if acc is None or mat is None:
            print("✗ 账号#2 或素材#13 不存在")
            return 1
        print(f"[0] 账号#{acc.id}({acc.label}) state={acc.state} "
              f"warm={acc.warm_level} cooldown_until={acc.cooldown_until} "
              f"last_post={acc.last_post_at}")
        print(f"[0] 素材#{mat.id} state={mat.state} 链#{mat.pan_link_id}")

        # 1) 低风险登录态探针:一次 browse
        from app.adapters.base import WarmAction, get_adapter
        adapter = get_adapter(acc.platform)
        probe_url = "https://zhuanlan.zhihu.com/p/2101636292937248981"
        probe_ok = False
        try:
            probe_ok = adapter.warm(acc, WarmAction(kind="browse", url=probe_url))
        except Exception as exc:  # noqa: BLE001
            print(f"[1] 探针异常:{type(exc).__name__}: {exc}")
        print(f"[1] 登录态探针(browse):{'OK' if probe_ok else 'FAIL'}")
        if not probe_ok:
            print("!! 探针未通过,不烧号。账号#2 列入待人工(人工完成一次安全验证)。")
            return 2

        # 2) relogin 流程恢复
        hub = AccountHub(db, st)
        new_state = hub.note_relogin(acc)
        print(f"[2] relogin 恢复:state={new_state}")

        # 3) 直接落任务(素材#13 → 账号#2)并单发执行
        t = PublishTask(material_id=13, account_id=2, target_id=None,
                        scheduled_at=datetime.now())
        db.add(t)
        db.commit()
        tid = t.id
        print(f"[3] 已落任务 #{tid},单发执行…")
        t = db.get(PublishTask, tid)
        status, res = run_task(db, t, st)
        print(f"[3] 执行结果:{status}")
        if res is not None:
            print(f"    ok={getattr(res, 'ok', None)} url={getattr(res, 'url', '')}")
            print(f"    error={getattr(res, 'error', '')}")
        if status == "failed":
            reason = t.fail_reason or ""
            if "安全验证" in reason:
                print("!! 再撞安全验证墙 —— 按纪律不重试,账号#2 列入待人工。")
            return 1 if status != "done" else 0

        # 4) 探活
        url = getattr(res, "url", "") if res else ""
        if url:
            ok, why = adapter.check_alive(url)
            print(f"[4] 探活 {url}: alive={ok} {why}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
