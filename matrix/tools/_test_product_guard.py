# -*- coding: utf-8 -*-
"""多产品归属校验自测(2026-11-02):一张卡不能在别的软件上激活。
用 TestClient + 临时库,不碰真实卡库。"""
import os, sys, tempfile
sys.stdout.reconfigure(encoding="utf-8")

_tmp = tempfile.mkdtemp(prefix="lic_test_")
os.environ["LICENSE_DB"] = os.path.join(_tmp, "licenses.db")
os.environ["LICENSE_ADMIN_KEY"] = "test123"
sys.path.insert(0, r"D:\code\zidongfatieyanghao")

from fastapi.testclient import TestClient
from license_server import app as ls

# 注册第二个产品(模拟"好几个软件共用一个卡密系统")
ls._PRODUCTS["other"] = {"name": "另一款软件", "desc": "测试用"}

client = TestClient(ls.app)
H = {"X-Admin-Key": "test123", "Content-Type": "application/json"}
results = []
def check(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS" if ok else "FAIL"), name, detail)

def issue(product):
    r = client.post("/admin/issue", headers=H,
                    json={"product": product, "n": 1, "duration_days": 30})
    return r.json()["keys"][0]

def activate(card, product=""):
    body = {"card_key": card, "machine_code": "MC-TEST"}
    if product:
        body["product"] = product
    return client.post("/activate", json=body)

# 1) matrix 卡 + 别的产品客户端 → 必须拒
c1 = issue("matrix")
r = activate(c1, "other")
check("A产品卡在B软件激活被拒(403)", r.status_code == 403, r.text[:80])

# 2) matrix 卡 + matrix 客户端 → 放行
r = activate(c1, "matrix")
check("同产品激活放行", r.status_code == 200, r.text[:80])

# 3) 旧版客户端不带 product → 放行(兼容已发货旧包)
c2 = issue("matrix")
r = activate(c2)
check("旧客户端不带product放行", r.status_code == 200)

# 4) other 卡 + other 客户端 → 放行
c3 = issue("other")
r = activate(c3, "other")
check("B产品卡在B软件激活放行", r.status_code == 200)

# 5) 心跳也拦:matrix 卡(已绑MC-TEST)+ other 客户端心跳
r = client.post("/heartbeat", json={"card_key": c1, "machine_code": "MC-TEST",
                                    "product": "other"})
check("跨产品心跳被拒(ok=False)", r.status_code == 200 and r.json().get("ok") is False,
      r.text[:80])
r = client.post("/heartbeat", json={"card_key": c1, "machine_code": "MC-TEST",
                                    "product": "matrix"})
check("同产品心跳放行", r.status_code == 200 and r.json().get("ok") is True)

# 6) 动作令牌也拦
r = client.post("/action_token", json={"card_key": c1, "machine_code": "MC-TEST",
                                       "action": "publish", "product": "other"})
check("跨产品动作令牌被拒(403)", r.status_code == 403)
r = client.post("/action_token", json={"card_key": c1, "machine_code": "MC-TEST",
                                       "action": "publish", "product": "matrix"})
check("同产品动作令牌放行", r.status_code == 200 and r.json().get("ok") is True)

# 7) 审计留痕(服务器版事件名 *_wrong_product)
r = client.get("/admin/events?card=" + c1, headers={"X-Admin-Key": "test123"})
kinds = [e["kind"] for e in r.json()["events"]]
check("审计有跨产品拦截记录", any("wrong_product" in k for k in kinds), str(kinds[:5]))

n_pass = sum(1 for _, ok in results if ok)
print(f"\n{n_pass}/{len(results)} PASS")
sys.exit(0 if n_pass == len(results) else 1)
