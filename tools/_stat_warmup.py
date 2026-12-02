# -*- coding: utf-8 -*-
"""养号运行统计(临时脚本)。"""
import re, sys, collections
sys.stdout.reconfigure(encoding="utf-8")

LOG = r"D:/code/zidongfatieyanghao/logs/matrix.log"
ok = collections.Counter()
fail = collections.Counter()
fail_samples = []
nurture_jobs = collections.Counter()   # 每日养号任务执行次数

with open(LOG, encoding="utf-8", errors="ignore") as f:
    for line in f:
        m = re.match(r"(2026-\d\d-\d\d)", line)
        if "养号" in line and "executed successfully" in line and m:
            nurture_jobs[m.group(1)] += 1
        pm = re.search(r"(知乎|贴吧|微博)", line)
        if pm:
            p = pm.group(1)
            if "浏览" in line and ("成功" in line):
                ok[p] += 1
            elif re.search(r"(浏览|养号).*(失败|403|失效|风控)", line):
                fail[p] += 1
                if len(fail_samples) < 8:
                    fail_samples.append(line.strip()[:160])

print("== 养号任务执行(每4小时一轮) ==")
for d, n in sorted(nurture_jobs.items()):
    print(f"  {d}: {n} 轮")
print("\n== 浏览成功次数(按平台) ==")
for p, n in ok.most_common():
    print(f"  {p}: {n}")
print("\n== 浏览/养号失败次数(按平台) ==")
for p, n in fail.most_common():
    print(f"  {p}: {n}")
print("\n== 失败样本 ==")
for s in fail_samples:
    print(" ", s)
