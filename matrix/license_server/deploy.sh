#!/usr/bin/env bash
# =====================================================================
# 授权服务器一键部署(单台 VPS 即可,1核1G 起步;Debian/Ubuntu)
#
# 前置(在你的 Windows 机器上):
#   1) 上传整个 license_server/ 到服务器 /opt/license_server :
#      scp -r license_server root@服务器IP:/opt/
#      ★ 必带: app.py boot.py .admin_key .sign_key data/licenses.db
#        (.sign_key 不带 = 所有已发卡密作废重发;licenses.db 不带 = 卡库清零)
#   2) 域名一条 A 记录指到服务器 IP(没有域名可先注册免费 DuckDNS
#      子域 duckdns.org;客户端强制 HTTPS,纯 IP 无法用)
#
# 服务器上执行:
#   sudo DOMAIN=lic.你的域名.com bash deploy.sh
#
# 完成后回到 Windows:
#   .env 改 LICENSE_SERVER_URL=https://lic.你的域名.com → 重启主服务
# =====================================================================
set -euo pipefail

DOMAIN=${DOMAIN:?用法: DOMAIN=lic.你的域名.com bash deploy.sh(需要域名做 HTTPS)}
APP=/opt/license_server
EMAIL=${EMAIL:-}

[ -f "$APP/app.py" ] || { echo "缺少 $APP/app.py,先上传 license_server/ 目录"; exit 1; }
[ -f "$APP/.sign_key" ] || echo "⚠️  未找到 .sign_key —— 已发卡密将全部作废,客户需重新激活"
[ -f "$APP/data/licenses.db" ] || echo "⚠️  未找到 data/licenses.db —— 卡库为空,需重新发卡"

echo "[1/5] 系统依赖(python3-venv + caddy 自动 HTTPS)"
apt-get update -qq
apt-get install -y -qq python3-venv curl >/dev/null
if ! apt-get install -y -qq caddy >/dev/null 2>&1; then
    # 老系统走官方源
    apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl >/dev/null
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        -o /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -qq && apt-get install -y -qq caddy >/dev/null
fi

echo "[2/5] Python 虚拟环境与依赖(fastapi/uvicorn/cryptography)"
[ -d "$APP/.venv" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q fastapi "uvicorn[standard]" cryptography

echo "[3/5] systemd 常驻(崩溃自动拉起)"
ADMIN_KEY=$(cat "$APP/.admin_key" 2>/dev/null || true)
cat > /etc/systemd/system/license-server.service <<UNIT
[Unit]
Description=License Server (card auth / action tokens / llm proxy)
After=network.target

[Service]
WorkingDirectory=$APP
Environment=LICENSE_DB=$APP/data/licenses.db
Environment=LICENSE_ADMIN_KEY=$ADMIN_KEY
ExecStart=$APP/.venv/bin/python $APP/boot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now license-server
sleep 2
systemctl is-active --quiet license-server || { journalctl -u license-server -n 20 --no-pager; exit 1; }
curl -s -X POST http://127.0.0.1:9777/heartbeat -d '{}' | grep -qE '422|detail|400' \
    && echo "    本机 9777 存活 ✓" || { echo "    ⚠️ 9777 探活失败,查 journalctl -u license-server"; exit 1; }

echo "[4/5] Caddy 反代 + Let's Encrypt 证书(自动续期)"
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
    reverse_proxy 127.0.0.1:9777
}
CADDY
systemctl restart caddy

echo "[5/5] 防火墙放行 80/443(如启用 ufw)"
command -v ufw >/dev/null && ufw status | grep -q "Status: active" && ufw allow 80,443/tcp || true

echo
echo "外部验证(等证书签发约 10-30 秒):"
echo "  curl -s -X POST https://$DOMAIN/heartbeat -d '{}'   # 返回 422/detail = 活了"
echo
echo "回到 Windows 收尾:"
echo "  .env: LICENSE_SERVER_URL=https://$DOMAIN"
echo "  然后重启主服务(心跳自动续上,本地缓存无需重新激活)"
