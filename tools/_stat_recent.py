# -*- coding: utf-8 -*-
"""近几天运行概况统计(临时脚本)。"""
import re, sys, collections
sys.stdout.reconfigure(encoding="utf-8")

LOG = r"D:/code/zidongfatieyanghao/logs/matrix.log"
day_lines = collections.Counter()
bridge = []
publish_ok = 0
publish_fail = 0
xunlei_err = 0
baidu_space = 0

with open(LOG, encoding="utf-8", errors="ignore") as f:
    for line in f:
        m = re.match(r"(2026-\d\d-\d\d)", line)
        if m:
            day_lines[m.group(1)] += 1
        if "[bridge]" in line:
            bridge.append(line.strip())
        if ("发布成功" in line) or ("publish" in line.lower() and ("成功" in line or " ok" in line.lower())):
            publish_ok += 1
        if "发布失败" in line:
            publish_fail += 1
        if "迅雷刷新 token 失败" in line:
            xunlei_err += 1
        if "剩余空间不足" in line:
            baidu_space += 1

print("== 每日日志量 ==")
for d, n in sorted(day_lines.items())[-5:]:
    print(f"  {d}: {n} 行")
print(f"\n== 累计计数(本日志文件生命周期) ==")
print(f"  发布成功: {publish_ok}")
print(f"  发布失败: {publish_fail}")
print(f"  迅雷token失效错误: {xunlei_err}")
print(f"  百度网盘空间不足: {baidu_space}")
print("\n== 最近6轮转存桥汇总 ==")
for b in bridge[-6:]:
    print(" ", b[:200])
