# -*- coding: utf-8 -*-
"""管理后台(/adminweb)自测:登录→发卡→列表→禁用/解绑→审计→登出。"""
import json, sys, time, urllib.request, urllib.error, urllib.parse
import http.cookiejar
sys.stdout.reconfigure(encoding="utf-8")
B = "http://127.0.0.1:9778"

jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

def req(path, data=None, headers=None, opener=op):
    r = urllib.request.Request(B + path, data=data, headers=headers or {})
    try:
        with opener.open(r, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, \
                resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, \
            e.read().decode("utf-8", "ignore")

results = []
def check(name, ok, detail=""):
    results.append((name, ok)); print(("PASS" if ok else "FAIL"), name, detail)

# 1. 未登录访问 → 登录页,且 no-store
s, h, b = req("/adminweb")
check("未登录见登录页", "管理后台登录" in b)
check("no-store", "no-store" in h.get("cache-control", ""))
sess = next((c for c in jar if c.name == "lwsess"), None)
check("未登录无会话Cookie", sess is None)

# 2. 错误密钥 403
s, h, b = req("/adminweb/login", data=b"key=wrongkey")
check("错密钥403", s == 403 and "密钥不正确" in b)

# 3. 正确密钥 → 会话
s, h, b = req("/adminweb/login", data=b"key=test123")
sess = next((c for c in jar if c.name == "lwsess"), None)
check("登录得会话Cookie", sess is not None, f"status={s}")

# 4. 仪表盘
s, h, b = req("/adminweb")
check("仪表盘200", s == 200 and "发卡" in b and "卡列表" in b)
check("仪表盘有卡列表", "卡密" in b and "产品" in b)
csrf = b.split('name=csrf value="')[1].split('"')[0]
check("取到会话CSRF", len(csrf) > 10)

# 5. 网页发卡 2 张
s, h, b = req("/adminweb/issue",
              data=f"csrf={csrf}&product=matrix&n=2&days=30&note=awtest".encode())
check("网页发卡成功", "发卡成功:2 张" in b and "只显示这一次" in b)
import re
new_keys = re.findall(r"<li[^>]*>([0-9a-f]{20})</li>", b)
check("展示2张新卡密", len(new_keys) == 2, str(new_keys))

# 6. CSRF 篡改发卡被拒
s, h, b = req("/adminweb/issue",
              data=f"csrf=evil&product=matrix&n=1&days=30".encode())
check("CSRF错被拒", "已过期" in b)

# 7. 新卡出现在列表
s, h, b = req("/adminweb")
check("新卡在列表", new_keys[0] in b)

# 8. 网页解绑一张新卡(未激活也可解绑→会走 _do_reset,unused 状态也能解)
card = new_keys[0]
s, h, b = req("/adminweb/reset", data=f"csrf={csrf}&card_key={card}".encode())
check("网页解绑执行", "解绑" in b, f"status={s}")

# 9. 网页禁用另一张
card2 = new_keys[1]
s, h, b = req("/adminweb/revoke", data=f"csrf={csrf}&card_key={card2}".encode())
check("网页禁用成功", "已禁用" in b, f"status={s}")
s, h, b = req("/adminweb")
check("列表显示已停用", "已停用" in b)

# 10. 审计页
s, h, b = req(f"/adminweb/events?card={card}")
check("审计页有rebind/admin记录", "admin_reset" in b)

# 11. 登录限速:第 11 次错密钥 → 429
codes = []
op2 = urllib.request.build_opener()
for i in range(11):
    s, h, b = req("/adminweb/login", data=b"key=bad", opener=op2)
    codes.append(s)
check("登录限速429", codes[-1] == 429, str(codes))

# 12. 登出后需重登
s, h, b = req("/adminweb/logout", data=f"csrf={csrf}".encode())
s, h, b = req("/adminweb")
check("登出后回登录页", "管理后台登录" in b)

print()
print("FAILED:", [n for n, ok in results if not ok] or "无")
