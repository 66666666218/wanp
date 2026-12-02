# -*- coding: utf-8 -*-
"""盘链闸回归:脏判定、死链判定、旧分享保护。

这三条判错的代价各不相同,所以分开测:
  · `has_promo` 漏判 → 带同行公众号的链发出去,替同行导流;
  · `has_promo` 误判 → 好链被拦、发布线停摆;
  · `_looks_dead` 误判成 dead → 网盘接口抖一下就停掉全部发布;
    · 误判成 unknown → 死链照发,读者点开是空。
"""
from __future__ import annotations

import sys

from app.services.pan_bridge import _looks_dead, clean_promo_name, has_promo

FAILED = []


def check(cond: bool, label: str, extra: str = "") -> None:
    if cond:
        print(f"  ✓ {label}")
    else:
        print(f"  ✗ {label} {extra}")
        FAILED.append(label)


def main() -> int:
    print("[1] 脏判定:该抓的抓")
    for s in ("svip2026公共课【公众号：玉子学习资料】",
              "26考研英语【公众号：某某资料】+笔记",
              "考研政治[加微信 abc123]全程",
              "公众号：某某资料",
              "加微信领取全套",
              "张宇1000题（公众号:xuexi）",
              "资料【关注公众号 领取】"):
        check(has_promo(s), f"{s[:26]}")

    print("[2] 脏判定:不该抓的别抓")
    for s in ("考研英语二真题解析",
              "【2026版】数学全程班(无水印)",
              "张宇1000题（无水印）",
              "考研政治强化班合集",
              ""):
        check(not has_promo(s), f"{s or '(空)'}")

    print("[3] 关键差异:清洗会回退,判定不许跟着回退")
    whole_ad = "公众号：某某资料"
    check(clean_promo_name(whole_ad) == whole_ad, "整名是广告时 clean 原样返回")
    check(has_promo(whole_ad), "但 has_promo 仍判脏(否则漏判)")

    print("[4] 死链判定:明确措辞才算死")
    for err in ("夸克接口失败: 分享不存在", "夸克接口失败: 该分享已被取消",
                "夸克接口失败: 文件已删除", "夸克接口失败: 分享已失效"):
        check(_looks_dead(err), err[:24])
    for err in ("夸克网络异常:ConnectTimeout", "夸克接口失败: 66010 query fail",
                "夸克 Cookie 已失效,请重新复制 pan.quark.cn 的 Cookie"):
        check(not _looks_dead(err),
              f"{err[:26]} —— 不许当死链(否则接口抖动就停发布)")

    print()
    if FAILED:
        print(f"✗ {len(FAILED)} 项失败")
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
