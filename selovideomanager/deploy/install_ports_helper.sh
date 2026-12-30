#!/usr/bin/env bash
set -Eeuo pipefail
[[ "${EUID}" -eq 0 ]] || { echo "Root yetkisi gerekli." >&2; exit 1; }
SOURCE="/opt/selovideomanager/selovideomanager/deploy/ports_apply.py"
[[ -f "$SOURCE" && -x /usr/sbin/nginx ]] || { echo "SeloVideoManager veya Nginx bulunamadı." >&2; exit 1; }
id selovideomanager >/dev/null
install -d -o selovideomanager -g selovideomanager -m 750 /var/lib/selovideomanager
install -o root -g root -m 755 "$SOURCE" /usr/local/sbin/selovideomanager-ports-apply
cat > /etc/systemd/system/selovideomanager-ports-apply.service <<'EOF'
[Unit]
Description=Apply SeloVideoManager Nginx ports
After=nginx.service

[Service]
Type=oneshot
User=root
ExecStart=/usr/bin/python3 -I /usr/local/sbin/selovideomanager-ports-apply
TimeoutStartSec=90
UMask=0022
EOF
cat > /etc/systemd/system/selovideomanager-ports.path <<'EOF'
[Unit]
Description=Watch SeloVideoManager port requests

[Path]
PathExists=/var/lib/selovideomanager/ports-request.json
Unit=selovideomanager-ports-apply.service

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now selovideomanager-ports.path
echo "Port yardımcısı etkinleştirildi."
