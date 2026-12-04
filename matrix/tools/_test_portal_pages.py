# -*- coding: utf-8 -*-
"""产品详情页/下载中心自测(2026-11-02)。TestClient + 临时库,不碰真实服务。"""
import os, sys, tempfile
sys.stdout.reconfigure(encoding="utf-8")

_tmp = tempfile.mkdtemp(prefix="lic_test_")
os.environ["LICENSE_DB"] = os.path.join(_tmp, "licenses.db")
os.environ["LICENSE_ADMIN_KEY"] = "test123"
sys.path.insert(0, r"D:\code\zidongfatieyanghao")

from fastapi.testclient import TestClient
from license_server import app as ls

client = TestClient(ls.app)
results = []
def check(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS" if ok else "FAIL"), name, detail)

# 首页:每个产品都有详情链接
r = client.get("/")
check("首页200", r.status_code == 200)
for pid, p in ls._PRODUCTS.items():
    check(f"首页有{p['name']}详情链接", f'href=/product/{pid}' in r.text)
check("首页下载中心链接", "href=/downloads" in r.text)

# 详情页:介绍/功能/流程齐全
r = client.get("/product/matrix")
check("详情页200", r.status_code == 200)
check("详情页有介绍", "多平台发布" in r.text and "账号养护" in r.text)
check("详情页有使用流程", "使用流程" in r.text and "卡密激活" in r.text)
check("详情页无下载按钮(dl未配置)", "/dl/matrix" not in r.text)
r = client.get("/product/zhidao")
check("zhidao详情页200", r.status_code == 200 and "题目采集" in r.text)
r = client.get("/product/nope")
check("未知产品404", r.status_code == 404)

# 下载中心:未上传包时显示"整理中"
r = client.get("/downloads")
check("下载中心200", r.status_code == 200 and "整理中" in r.text)

# 下载:未配置 → 404 友好提示;配置了但文件不存在 → 404
r = client.get("/dl/matrix")
check("未配置下载404", r.status_code == 404)
ls._PRODUCTS["matrix"]["dl"] = "matrix-test.zip"
r = client.get("/dl/matrix")
check("文件不存在404", r.status_code == 404)
# 放一个真文件 → 200 + zip
ls._PRODUCT_FILE_DIR.mkdir(exist_ok=True)
(ls._PRODUCT_FILE_DIR / "matrix-test.zip").write_bytes(b"PK\x03\x04fake")
r = client.get("/dl/matrix")
check("文件存在200且为zip", r.status_code == 200 and r.content.startswith(b"PK"),
      r.headers.get("content-disposition", "")[:60])
(ls._PRODUCT_FILE_DIR / "matrix-test.zip").unlink()
ls._PRODUCTS["matrix"]["dl"] = ""

n_pass = sum(1 for _, ok in results if ok)
print(f"\n{n_pass}/{len(results)} PASS")
sys.exit(0 if n_pass == len(results) else 1)
