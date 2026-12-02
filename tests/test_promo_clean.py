# -*- coding: utf-8 -*-
"""目录名清洗规则的回归测试(纯函数,不联网、不碰网盘)。

为什么单独测:
  这条规则会去**改用户网盘里真实目录的名字**,误删的代价不是"多跑一次",
  而是"资源名字被洗没了、读者存下来不知道是什么"。所以两个方向都要钉住:
    · **该删的必须删干净**:同行公众号/微信号留在链上 = 替同行导流;
    · **不该动的一个字都不能动**:「【2026版】」「(无水印)」这类信息性括号
      一旦被误删,资源描述就失真了。
  以及兜底:洗没了/洗太短 → 宁可**不改**(脏名字比错名字安全)。

跑法: python tests/test_promo_clean.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.pan_bridge import clean_promo_name  # noqa: E402

#: (原名, 期望) —— 真实样本在最前面(采集到的目录名原样)
CASES: list[tuple[str, str]] = [
    # --- 必须洗掉的 ---
    ("svip2026公共课【公众号：玉子学习资料】", "svip2026公共课"),
    ("26考研英语真题【公众号：某某资料】+笔记", "26考研英语真题+笔记"),
    ("考研政治[加微信 abc123]全程", "考研政治全程"),
    ("张宇1000题（公众号:xuexi）", "张宇1000题"),
    ("李永乐线代【vx：kaoyan888】", "李永乐线代"),
    ("英语一真题(关注公众号领)", "英语一真题"),
    ("数学全程【群号 123456】", "数学全程"),
    # --- 一个字都不能动的(信息性括号/本来就干净) ---
    ("【2026版】数学全程班(无水印)", "【2026版】数学全程班(无水印)"),
    ("考研英语二真题解析", "考研英语二真题解析"),
    ("汤家凤1800题【高清版】", "汤家凤1800题【高清版】"),
    ("专业课资料（含真题）", "专业课资料（含真题）"),
    # --- 兜底:洗没了就保持原样 ---
    ("公众号：玉子学习资料", "公众号：玉子学习资料"),
    ("加微信领取全套", "加微信领取全套"),
    ("", ""),
    ("   ", ""),
]

FAILS: list[str] = []


def check(name: str, got: object, want: object) -> None:
    if got != want:
        FAILS.append(f"{name}: 得到 {got!r} 期望 {want!r}")


def main() -> int:
    for raw, want in CASES:
        got = clean_promo_name(raw)
        check(f"清洗 {raw!r}", got, want)
        # 幂等:洗过的再洗一次不该继续变
        check(f"幂等 {raw!r}", clean_promo_name(got), got)

    # 结构保护:结果永远是字符串、不超长
    long_raw = "很长的资源名" * 40 + "【公众号：某某】"
    out = clean_promo_name(long_raw)
    check("超长截断", len(out) <= 120, True)
    check("超长仍含描述", out.startswith("很长的资源名"), True)

    # 广告关键词不得残留在结果里(这是本功能的目的)
    for raw, _ in CASES:
        out = clean_promo_name(raw)
        if out == raw:
            continue          # 兜底回退的情况不算
        for kw in ("公众号", "微信", "vx", "wx", "群号"):
            check(f"残留 {kw} in {raw!r}", kw in out.lower(), False)

    if FAILS:
        print(f"✗ {len(FAILS)} 项失败")
        for f in FAILS:
            print("   ", f)
        return 1
    print(f"✓ 清洗规则 {len(CASES)} 组 + 幂等 + 边界 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
