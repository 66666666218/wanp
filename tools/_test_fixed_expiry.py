# -*- coding: utf-8 -*-
"""固定到期日/永久卡/自定义天数 发卡自测。"""
import json, re, sys, time, urllib.request, urllib.error
import http.cookiejar
sys.stdout.reconfigure(encoding="utf-8")
B = "http://127.0.0.1:9778"

jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

def req(path, data=None, headers=None, opener=op):
    r = urllib.request.Request(B + path, data=data, headers=headers or {})
    try:
        with opener.open(r, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")

results = []
def check(name, ok, detail=""):
    results.append((name, ok)); print(("PASS" if ok else "FAIL"), name, detail)

# 登录
req("/adminweb/login", data=b"key=test123")
s, b = req("/adminweb")
csrf = b.split('name=csrf value="')[1].split('"')[0]
check("登录+取CSRF", len(csrf) > 10)
check("表单含快捷按钮", "年卡" in b and "永久" in b and "expire_date" in b)

# 1. 指定到期日发卡
s, b = req("/adminweb/issue",
           data=f"csrf={csrf}&product=matrix&n=1&days=30&expire_date=2027-06-30&note=fixdate".encode())
check("固定到期日发卡成功", "有效期至 2027-06-30" in b)
k1 = re.findall(r"<li[^>]*>([0-9a-f]{20})</li>", b)[0]

# 2. 该卡激活后 expires_at 必须 = 2027-06-30 23:59:59(不随激活日漂移)
s, b = req("/activate", data=json.dumps({"card_key": k1, "machine_code": "FX-MC-1"}).encode(),
           headers={"Content-Type": "application/json"})
exp = json.loads(b)["expires_at"]
check("激活后到期=固定日期", exp == "2027-06-30 23:59:59", exp)

# 3. 普通天数卡:激活后 = 激活时刻 + N 天
s, b = req("/adminweb/issue", data=f"csrf={csrf}&product=matrix&n=1&days=7".encode())
k2 = re.findall(r"<li[^>]*>([0-9a-f]{20})</li>", b)[0]
s, b = req("/activate", data=json.dumps({"card_key": k2, "machine_code": "FX-MC-2"}).encode(),
           headers={"Content-Type": "application/json"})
exp2 = json.loads(b)["expires_at"]
check("7天卡从激活日起算", exp2[:4] == "2026" and exp2 != "2027-06-30 23:59:59", exp2)

# 4. 永久卡(3650天)
s, b = req("/adminweb/issue", data=f"csrf={csrf}&product=matrix&n=1&days=3650".encode())
check("永久卡标签", "永久卡" in b)
k3 = re.findall(r"<li[^>]*>([0-9a-f]{20})</li>", b)[0]
s, b = req("/activate", data=json.dumps({"card_key": k3, "machine_code": "FX-MC-3"}).encode(),
           headers={"Content-Type": "application/json"})
exp3 = json.loads(b)["expires_at"]
check("永久卡到期≈10年后", exp3[:4] == "2036", exp3)

# 5. 过去日期被拒
s, b = req("/adminweb/issue", data=f"csrf={csrf}&product=matrix&n=1&expire_date=2020-01-01".encode())
check("过去日期拒绝", "必须晚于现在" in b)

# 6. CLI 接口 fixed_expires
s, b = req("/admin/issue", data=json.dumps({"n": 1, "fixed_expires": "2027-12-31"}).encode(),
           headers={"X-Admin-Key": "test123", "Content-Type": "application/json"})
k4 = json.loads(b)["keys"][0]
s, b = req("/activate", data=json.dumps({"card_key": k4, "machine_code": "FX-MC-4"}).encode(),
           headers={"Content-Type": "application/json"})
exp4 = json.loads(b)["expires_at"]
check("CLI固定日期生效", exp4 == "2027-12-31 23:59:59", exp4)

# 7. 客户查询页显示"激活后有效期至"
s, b = req("/adminweb/issue", data=f"csrf={csrf}&product=matrix&n=1&expire_date=2027-03-15".encode())
k5 = re.findall(r"<li[^>]*>([0-9a-f]{20})</li>", b)[0]
s, b = req("/console/lookup", data=f"card_key={k5}".encode())
check("客户查询显示固定到期", "激活后有效期至 2027-03-15" in b)

# 8. 后台列表显示未激活固定卡的到期
s, b = req("/adminweb")
check("后台列表显示激活后至", "激活后至" in b)

# 9. 回归:换绑后重新激活,固定日期不变
s, b = req("/admin/reset", data=json.dumps({"card_key": k1}).encode(),
           headers={"X-Admin-Key": "test123", "Content-Type": "application/json"})
s, b = req("/activate", data=json.dumps({"card_key": k1, "machine_code": "FX-MC-1b"}).encode(),
           headers={"Content-Type": "application/json"})
exp1b = json.loads(b)["expires_at"]
check("换绑重激活到期不变", exp1b == "2027-06-30 23:59:59", exp1b)

print(); print("FAILED:", [n for n, ok in results if not ok] or "无")
