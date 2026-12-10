#!/usr/bin/env bash
set -Eeuo pipefail

[[ "${EUID}" -eq 0 ]] || { echo "Bu HTTPS yardımcısını root olarak kurun." >&2; exit 1; }
APP_USER="selovideomanager"
APP_DIR="/opt/selovideomanager"
DATA_DIR="/var/lib/selovideomanager"
SOURCE="${APP_DIR}/selovideomanager/deploy/https_apply.py"

[[ -r "$SOURCE" ]] || { echo "HTTPS helper dosyası bulunamadı: $SOURCE" >&2; exit 1; }
id "$APP_USER" >/dev/null 2>&1 || { echo "Uygulama servis hesabı bulunamadı." >&2; exit 1; }
[[ -f /etc/nginx/sites-available/selovideomanager ]] || { echo "SeloVideoManager Nginx yapılandırması bulunamadı." >&2; exit 1; }
install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$DATA_DIR"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y certbot
install -o root -g root -m 755 "$SOURCE" /usr/local/sbin/selovideomanager-https-apply
install -d -o root -g root -m 755 /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/selovideomanager-nginx-reload <<'EOF'
#!/bin/sh
systemctl reload nginx
EOF
chmod 755 /etc/letsencrypt/renewal-hooks/deploy/selovideomanager-nginx-reload

cat > /etc/systemd/system/selovideomanager-https-apply.service <<'EOF'
[Unit]
Description=Apply validated SeloVideoManager HTTPS request
After=network-online.target nginx.service
Wants=network-online.target

[Service]
Type=oneshot
User=root
Group=root
ExecStart=/usr/local/sbin/selovideomanager-https-apply
TimeoutStartSec=360
UMask=0022
EOF

cat > /etc/systemd/system/selovideomanager-https.path <<'EOF'
[Unit]
Description=Watch for a SeloVideoManager HTTPS request

[Path]
PathExists=/var/lib/selovideomanager/https-request.json
Unit=selovideomanager-https-apply.service

[Install]
WantedBy=multi-user.target
EOF

chmod 644 /etc/systemd/system/selovideomanager-https-apply.service /etc/systemd/system/selovideomanager-https.path
systemctl daemon-reload
systemctl enable --now selovideomanager-https.path
systemctl is-active --quiet selovideomanager-https.path
echo "SeloVideoManager HTTPS yardımcısı etkinleştirildi."
