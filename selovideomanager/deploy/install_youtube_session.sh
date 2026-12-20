#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="$(realpath "${1:-/opt/selovideomanager}")"
APP_USER="${2:-selovideomanager}"
BROWSER_DATA="/var/lib/selovideomanager/youtube-browser"
SERVICE_FILE="/etc/systemd/system/selovideomanager-youtube-browser.service"

[[ "${EUID}" -eq 0 ]] || { echo "Bu yardımcı root olarak çalıştırılmalıdır." >&2; exit 1; }
id "$APP_USER" >/dev/null 2>&1 || { echo "Uygulama kullanıcısı bulunamadı: $APP_USER" >&2; exit 1; }
[[ -x "$APP_DIR/.venv/bin/python" ]] || { echo "Python sanal ortamı bulunamadı: $APP_DIR/.venv" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y chromium chromium-sandbox xvfb xauth

install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$BROWSER_DATA"
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=SeloVideoManager private YouTube browser
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
Environment=HOME=$BROWSER_DATA
WorkingDirectory=$BROWSER_DATA
UMask=0077
ExecStart=/usr/bin/xvfb-run -a -s "-screen 0 1280x900x24" /usr/bin/chromium --user-data-dir=$BROWSER_DATA --remote-debugging-address=127.0.0.1 --remote-debugging-port=9223 --no-first-run --no-default-browser-check --disable-dev-shm-usage --window-size=1280,900 --disable-session-crashed-bubble https://www.youtube.com/
Restart=on-failure
RestartSec=5
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "$SERVICE_FILE"
systemctl daemon-reload
systemctl enable selovideomanager-youtube-browser.service
systemctl restart selovideomanager-youtube-browser.service
for attempt in $(seq 1 30); do
  if /usr/bin/python3 -c 'import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://127.0.0.1:9223/json/version", timeout=1).close()' >/dev/null 2>&1; then
    echo "Sunucu YouTube tarayıcısı hazır. Panel > Ayarlar > YouTube oturumu üzerinden giriş yapın."
    exit 0
  fi
  sleep 1
done
echo "YouTube tarayıcısına bağlanılamadı. Günlüğü kontrol edin:" >&2
echo "journalctl -u selovideomanager-youtube-browser.service -n 60 --no-pager" >&2
exit 1

