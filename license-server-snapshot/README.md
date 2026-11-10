# license-server 快照(2026-11-09)

> 容灾备份:license-server(部署于 103.117.136.167:/opt/license_server)的代码快照。
> 背景:2026-11-06 曾发生服务器文件被旧版本覆盖的事故(见 CHANGELOG),本地留底。

| 文件 | 说明 |
|---|---|
| `app.py` | OpenAPI 支付层最终版(2.1.7,含续费顺延 + dulupay 嘘噜支付 RSA 自动发卡) |
| `test_order.py` | 0.01 元测试单脚本(验证签名/域名白名单/回调链路) |

## 同步方式

服务器改动后,把新版本拷回本目录并提交 git:

```bash
# 拉取
scp root@103.117.136.167:/opt/license_server/app.py ./app.py
# 部署(先备份再替换,替换前 py_compile 校验)
```

## 本版支付层要点(2026-11-09)

- **协议**:dulupay 嘟噜支付 OpenAPI(`https://api.dulupay.com/openapi/v1`),
  JSON 正文 + HTTP 头认证(DuluPay-User-No/Key-Id/Timestamp/Nonce/Signature),
  RSA-2048/SHA-256,签名串 `DULUPAY-REQUEST-V1` LF 分行(末行含 LF)。
  ⚠️ 区分两套体系:本组凭据**独立于易支付兼容接口**(/api/* 端点用兼容凭据)。
- **接口**:cashier(收银台)/pay/query(查询)/pay/notify(JSON POST 通知,
  验签串 DULUPAY-NOTIFY-V1,应答正文恰为 `success`)
- **续费顺延**:`/activate` 同机器码已有有效卡时,新卡到期 = max(旧到期, now) + 天数;
  reset 冻结的 fixed 卡不参与(2026-11-02 防刷周期防线不破坏)
- **配置**:`/opt/license_server/.pay_config`(600):EPAY_PID / EPAY_USER_NO /
  EPAY_KEY_ID / **EPAY_PLATFORM_KEY_ID**(商户后台「平台密钥编号」原样填) /
  EPAY_PRIVATE_KEY(单行base64) / EPAY_PLATFORM_PUBLIC_KEY(单行base64) /
  EPAY_GATEWAY。`EPAY_PLATFORM_KEY_ID` 缺省时回退为平台公钥 DER SHA-256 前 32 hex;
  两者不一致会打 `[pay] plat_kid_mismatch` 日志,但**以配置值为准**。
- **自检**:`GET /pay/health`(Header `X-Admin-Key`)回显 user_no/key_id/plat_kid
  与推导值、密钥加载状态,用于和商户后台逐项核对(2026-11-10 新增)。
- **已知问题(2026-11-10 探测)**:查单 `/openapi/v1/pay/query` 返回 HTML 404
  (路由不存在),回调丢失时的兜底查单暂不可用;收银台 `/pay/cashier` 正常
  (空参数返回 JSON 400)。待商户后台「接入文档」核对正确查单路径。
- **备份**:`app.py.bak23-renew-20261109`(重写支付层前的状态)
