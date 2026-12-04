# -*- coding: utf-8 -*-
"""网页控制台自测(UTF-8 文件运行,避免 stdin 编码坑)。"""
import json, re, sys, time, urllib.request, urllib.error
sys.stdout.reconfigure(encoding="utf-8")
B = "http://127.0.0.1:9778"

def req(path, data=None, headers=None):
    r = urllib.request.Request(B + path, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, \
                resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, \
            e.read().decode("utf-8", "ignore")

results = []
def check(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS" if ok else "FAIL"), name, detail)

s, h, b = req("/")
check("首页200", s == 200)
check("首页有产品名", "自动发帖矩阵系统" in b)
check("首页预留模块", "敬请期待" in b and "下载中心" in b)
check("noindex", "noindex" in b)
s, h, b = req("/openapi.json")
check("openapi关闭(404)", s == 404)
s, h, b = req("/docs")
check("docs关闭(404)", s == 404)
s, h, b = req("/console")
check("控制台页200", s == 200)
check("安全头", h.get("x-content-type-options") == "nosniff"
      and h.get("x-frame-options") == "DENY")
s, h, b = req("/console/lookup", data=b"card_key=abcdefghij0123456789")
check("无效卡密通用报错", "卡密无效或不正确" in b)
s, h, b = req("/console/lookup", data=b"card_key=short")
check("格式错同话报错", "卡密无效或不正确" in b)

s, h, b = req("/admin/issue",
              data=json.dumps({"n": 1, "duration_days": 30, "note": "webtest"}).encode(),
              headers={"X-Admin-Key": "test123", "Content-Type": "application/json"})
card = json.loads(b)["keys"][0]
check("发卡返回product", json.loads(b).get("product") == "matrix")
s, h, b = req("/console/lookup", data=f"card_key={card}".encode())
check("有效卡查询显示产品", "所属软件" in b and "自动发帖矩阵系统" in b)
check("显示未激活", "未激活" in b)

s, h, b = req("/admin/issue",
              data=json.dumps({"product": "hacker"}).encode(),
              headers={"X-Admin-Key": "test123", "Content-Type": "application/json"})
check("未知产品拒绝400", s == 400)

s, h, b = req("/activate",
              data=json.dumps({"card_key": card, "machine_code": "MC-TEST-001"}).encode(),
              headers={"Content-Type": "application/json"})
check("激活成功", s == 200)
s, h, b = req("/console/lookup", data=f"card_key={card}".encode())
m = re.search(r'name=csrf value="([^"]+)"', b)
csrf = m.group(1) if m else ""
check("换绑表单有csrf", bool(csrf))
s, h, b = req("/console/rebind",
              data=f"card_key={card}&machine_code=WRONG&csrf={csrf}".encode())
check("错机器码拒绝", "不一致" in b)
s, h, b = req("/console/rebind",
              data=f"card_key={card}&machine_code=MC-TEST-001&csrf={csrf}".encode())
check("CSRF重放拒绝", "已过期" in b)
s, h, b = req("/console/lookup", data=f"card_key={card}".encode())
csrf = re.search(r'name=csrf value="([^"]+)"', b).group(1)
s, h, b = req("/console/rebind",
              data=f"card_key={card}&machine_code=MC-TEST-001&csrf={csrf}".encode())
check("正确换绑成功", "换绑成功" in b)
s, h, b = req("/activate",
              data=json.dumps({"card_key": card, "machine_code": "MC-TEST-001"}).encode(),
              headers={"Content-Type": "application/json"})
check("换绑后可重新激活", s == 200)

s, h, b = req("/console/lookup", data=b"card_key=<script>alert(1)</script>")
check("XSS输入被拦/转义", "<script>" not in b)

codes = []
for i in range(9):
    s, h, b = req("/console/lookup", data=b"card_key=00000000000000000000")
    codes.append(s)
check("查询限流429", codes[-1] == 429, str(codes))

print()
print("FAILED:", [n for n, ok in results if not ok] or "无")
