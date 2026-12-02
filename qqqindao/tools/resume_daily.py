"""解除/查看「自动停机」状态。

每日任务在**连续几轮一条都发不出去、且失败原因全是封禁/冻结**时会自动停机，
不再每轮去撞已经废掉的号（那是在给平台递"屡教不改"的证据，见
`services/autopause.py` 的说明）。

用法：

    python tools/resume_daily.py            # 看状态，需要时解除
    python tools/resume_daily.py --status   # 只看，不改
    python tools/resume_daily.py --reset    # 连"连续空转计数"一起清零
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.services import autopause              # noqa: E402


def _dir(arg: str) -> Path:
    return Path(arg)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="data/daily", help="daily 目录（默认 data/daily）")
    ap.add_argument("--status", action="store_true", help="只看状态，不改")
    ap.add_argument("--reset", action="store_true", help="连空转计数一起清零")
    args = ap.parse_args()

    d = _dir(args.dir)
    st = autopause.load(d)
    if not st:
        print(f"{d} 下没有停机状态（{autopause.FILENAME} 不存在或为空）—— 正常。")
        return 0

    dead = int(st.get("dead_rounds") or 0)
    print(f"连续零产出轮次 : {dead}")
    if st.get("last_zero_at"):
        print("最后一次零产出 : " + time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(int(st["last_zero_at"]))))
    if st.get("paused"):
        print("状态           : **已停机**")
        print("停机时间       : " + (time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(int(st["paused_at"])))
            if st.get("paused_at") else "未知"))
        print("原因           : " + str(st.get("reason") or "-"))
    else:
        print("状态           : 运行中（未停机）")

    if args.status:
        return 0
    if not st.get("paused"):
        if args.reset:
            autopause.resume(d)
            (d / autopause.FILENAME).unlink(missing_ok=True)
            print("已清空停机状态文件。")
        else:
            print("未停机，无需处理（要清空空转计数加 --reset）。")
        return 0

    if autopause.resume(d):
        print("已解除停机，下一轮会正常跑。")
        if args.reset:
            print("（空转计数也已清零）")
    else:
        print("解除失败：状态文件里没有 paused 标记。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
