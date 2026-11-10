# -*- coding: utf-8 -*-
"""OpenAPI 0.01 元测试单: 直接构造签名调用收银台接口(验证协议正确性)。"""
import json
import sqlite3
import sys
import time
import textwrap
import urllib.error
import urllib.request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

cfg = {}
for line in open("/opt/license_server/.pay_config", encoding="utf-8"):
    s = line.strip()
    if s and not s.startswith("#") and "=" in s:
        k, v = s.split("=", 1)
        cfg[k.strip()] = v.strip()

priv = serialization.load_pem_private_key(
    ("-----BEGIN PRIVATE KEY-----\n"
     + "\n".join(textwrap.wrap(cfg["EPAY_PRIVATE_KEY"], 64))
     + "\n-----END PRIVATE KEY-----").encode(), password=None)
pub = serialization.load_pem_public_key(
    ("-----BEGIN PUBLIC KEY-----\n"
     + "\n".join(textwrap.wrap(cfg["EPAY_PLATFORM_PUBLIC_KEY"], 64))
     + "\n-----END PUBLIC KEY-----").encode())
import hashlib
der = pub.public_bytes(serialization.Encoding.DER,
                       serialization.PublicFormat.SubjectPublicKeyInfo)
plat_kid_derived = hashlib.sha256(der).hexdigest()[:32]
plat_kid = (cfg.get("EPAY_PLATFORM_KEY_ID") or plat_kid_derived).lower()
user_no = cfg["EPAY_USER_NO"]
key_id = cfg["EPAY_KEY_ID"]
print("USER_NO:", user_no, "KEY_ID:", key_id[:8] + "...", "PLAT_KID:", plat_kid[:8] + "...")
if cfg.get("EPAY_PLATFORM_KEY_ID"):
    print("PLAT_KID_MATCH:", plat_kid == plat_kid_derived,
          "(derived:", plat_kid_derived[:8] + "...)")

path = "/openapi/v1/pay/cashier"
order_no = "GZTEST" + time.strftime("%y%m%d%H%M%S")
body_obj = {
    "out_trade_no": order_no,
    "amount": "0.01",
    "subject": "公众号二创工作台 月卡(签名验证测试)",
    "notify_url": "https://wanp.tian1she.xyz/pay/notify",
    "client_ip": "103.117.136.167",
    "attach": "selftest",
    "return_url": "https://wanp.tian1she.xyz/pay/return",
    "sitename": "公众号二创工作台",
}
body_bytes = json.dumps(body_obj, ensure_ascii=False,
                        separators=(",", ":")).encode("utf-8")
ts = str(int(time.time()))
nonce = __import__("secrets").token_hex(16)
digest = hashlib.sha256(body_bytes).hexdigest()
lines = ["DULUPAY-REQUEST-V1", "POST", path, user_no, key_id, ts, nonce,
         digest, ""]
sign_str = "\n".join(lines)
sig = base64 = __import__("base64").b64encode(priv.sign(
    sign_str.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())).decode()

req = urllib.request.Request(
    "https://api.dulupay.com" + path, data=body_bytes, method="POST",
    headers={"Content-Type": "application/json; charset=UTF-8",
             "DuluPay-User-No": user_no, "DuluPay-Key-Id": key_id,
             "DuluPay-Timestamp": ts, "DuluPay-Nonce": nonce,
             "DuluPay-Signature": sig})
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        status = r.status
        rh = r.headers
except urllib.error.HTTPError as e:
    raw = e.read()
    status = e.code
    rh = e.headers
except Exception as e:  # noqa: BLE001
    print("HTTP_ERR", e)
    sys.exit(1)

# 响应验签(DULUPAY-RESPONSE-V1)
uh = {k.lower(): v for k, v in rh.items()}
digest_r = hashlib.sha256(raw).hexdigest()
resp_lines = ["DULUPAY-RESPONSE-V1", str(status), path, uh.get("dulupay-user-no", ""),
              uh.get("dulupay-request-nonce", ""), uh.get("dulupay-key-id", ""),
              uh.get("dulupay-timestamp", ""), uh.get("dulupay-nonce", ""),
              digest_r, ""]
try:
    pub.verify(base64.b64decode(uh.get("dulupay-signature", "")),
               "\n".join(resp_lines).encode("utf-8"),
               padding.PKCS1v15(), hashes.SHA256())
    verify = "RESP_VERIFY_OK"
except Exception:
    verify = "RESP_VERIFY_FAIL"
data = json.loads(raw.decode("utf-8"))
print("HTTP", status, verify)
print("RESP:", json.dumps(data, ensure_ascii=False)[:400])
if int(data.get("code", -1)) == 0:
    cashier = (data.get("data") or {}).get("cashier_url", "")
    conn = sqlite3.connect("/opt/license_server/data/licenses.db", timeout=10)
    conn.execute(
        "INSERT INTO orders(order_no, product, plan, money, machine_code,"
        " created_at, client_ip) VALUES(?,?,?,?,?,?,?)",
        (order_no, "gzhzdfw", "monthly", "0.01", "SELFTEST-OPENAPI",
         time.strftime("%Y-%m-%d %H:%M:%S"), "103.117.136.167"))
    conn.commit()
    conn.close()
    print("ORDER_SAVED:", order_no)
    print("CASHIER_URL:", cashier)
