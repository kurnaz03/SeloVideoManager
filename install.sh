#!/usr/bin/env bash
set -Eeuo pipefail

APP_NAME="selovideomanager"
SERVICE_USER="selovideomanager"
PROJECT_DIR="${INSTALL_DIR:-/opt/selovideomanager}"
DATA_DIR="${DATA_DIR:-/var/lib/selovideomanager}"
NGINX_PORT="${NGINX_PORT:-8091}"
SERVICE_FILE="/etc/systemd/system/${APP_NAME}.service"
NGINX_AVAILABLE="/etc/nginx/sites-available/${APP_NAME}"
NGINX_ENABLED="/etc/nginx/sites-enabled/${APP_NAME}"
SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

log() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nHATA: %s\n' "$*" >&2; exit 1; }

[[ "${EUID}" -eq 0 ]] || fail "Kurulum root yetkisi ister. Komutu sudo ile çalıştırın."
[[ -r /etc/os-release ]] || fail "/etc/os-release okunamadı."
# shellcheck disable=SC1091
source /etc/os-release
[[ "${ID:-}" == "debian" && ( "${VERSION_ID:-}" == "12" || "${VERSION_ID:-}" == "13" ) ]] || \
  fail "Bu kurucu Debian 12 veya 13 içindir. Tespit edilen sistem: ${PRETTY_NAME:-bilinmiyor}"
[[ "$NGINX_PORT" =~ ^[0-9]+$ ]] && (( NGINX_PORT >= 1024 && NGINX_PORT <= 65535 )) || fail "NGINX_PORT 1024–65535 arasında olmalı."
[[ -f "$SOURCE_DIR/requirements.txt" && -f "$SOURCE_DIR/wsgi.py" ]] || fail "Kaynak kod dizininde requirements.txt veya wsgi.py bulunamadı."

export DEBIAN_FRONTEND=noninteractive

log "Debian ${VERSION_ID} sistem paketleri kuruluyor"
apt-get update
apt-get install -y ca-certificates curl ffmpeg git iproute2 nginx openssl python3 python3-dev python3-pip python3-venv rsync sqlite3 unar unzip

if ss -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "(^|:)${NGINX_PORT}$"; then
  fail "TCP ${NGINX_PORT} portu zaten kullanımda. NGINX_PORT ile başka bir port seçin."
fi

log "Servis hesabı ve veri dizini hazırlanıyor"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$PROJECT_DIR" --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" "$PROJECT_DIR" "$DATA_DIR"

log "Uygulama ${PROJECT_DIR} dizinine aktarılıyor"
if [[ "$SOURCE_DIR" != "$PROJECT_DIR" ]]; then
  rsync -a --exclude='.git/' --exclude='.venv/' --exclude='instance/' --exclude='.env' "$SOURCE_DIR/" "$PROJECT_DIR/"
fi
chown -R "$SERVICE_USER:$SERVICE_USER" "$PROJECT_DIR" "$DATA_DIR"
chmod 750 "$PROJECT_DIR" "$DATA_DIR"

if [[ ! -f "$PROJECT_DIR/.env" ]]; then
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 640 /dev/null "$PROJECT_DIR/.env"
  {
    printf 'SECRET_KEY=%s\n' "$(openssl rand -hex 32)"
    printf 'DATABASE_PATH=%s/app.db\n' "$DATA_DIR"
  } > "$PROJECT_DIR/.env"
  chown "$SERVICE_USER:$SERVICE_USER" "$PROJECT_DIR/.env"
fi

log "Python sanal ortamı ve uygulama paketleri kuruluyor"
if [[ ! -x "$PROJECT_DIR/.venv/bin/python" ]]; then
  python3 -m venv "$PROJECT_DIR/.venv"
fi
"$PROJECT_DIR/.venv/bin/python" -m pip install --upgrade pip setuptools wheel
"$PROJECT_DIR/.venv/bin/pip" install -r "$PROJECT_DIR/requirements.txt"

log "Deno JavaScript çalışma zamanı kuruluyor"
if [[ ! -x "$PROJECT_DIR/.local/bin/deno" ]]; then
  DENO_INSTALL="$PROJECT_DIR/.local" sh -c 'curl -fsSL https://deno.land/install.sh | sh'
fi
chown -R "$SERVICE_USER:$SERVICE_USER" "$PROJECT_DIR/.local"
chmod 750 "$PROJECT_DIR/.local" "$PROJECT_DIR/.local/bin"
chmod 750 "$PROJECT_DIR/.local/bin/deno"

log "Systemd servisi yapılandırılıyor"
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=SeloVideoManager Web Panel
After=network.target
Wants=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$PROJECT_DIR/.env
Environment=PATH=$PROJECT_DIR/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
ExecStart=$PROJECT_DIR/.venv/bin/gunicorn --workers 2 --bind 127.0.0.1:5000 --timeout 120 wsgi:app
Restart=on-failure
RestartSec=5
UMask=0027

[Install]
WantedBy=multi-user.target
EOF
chmod 644 "$SERVICE_FILE"

log "Nginx reverse proxy yapılandırılıyor"
cat > "$NGINX_AVAILABLE" <<EOF
server {
    listen ${NGINX_PORT} default_server;
    listen [::]:${NGINX_PORT} default_server;
    server_name _;
    client_max_body_size 512M;
    proxy_read_timeout 3600;
    proxy_connect_timeout 60;
    proxy_send_timeout 3600;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host \$http_host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
ln -sfn "$NGINX_AVAILABLE" "$NGINX_ENABLED"

nginx -t
systemctl daemon-reload
systemctl enable --now nginx
# An already running nginx does not load newly enabled sites via enable --now.
systemctl reload nginx
systemctl enable --now "$APP_NAME"

log "Yerel panel ve Nginx erişimi kontrol ediliyor"
for attempt in {1..15}; do
  if curl -fsS --max-time 3 -o /dev/null "http://127.0.0.1:${NGINX_PORT}/setup"; then
    break
  fi
  if [[ "$attempt" -eq 15 ]]; then
    fail "Panel 127.0.0.1:${NGINX_PORT} üzerinden yanıt vermedi. journalctl -u ${APP_NAME} -n 60 ve journalctl -u nginx -n 30 komutlarını kontrol edin."
  fi
  sleep 1
done
bash "$PROJECT_DIR/selovideomanager/deploy/install_ports_helper.sh"
bash "$PROJECT_DIR/selovideomanager/deploy/install_https_helper.sh"
bash "$PROJECT_DIR/selovideomanager/deploy/install_youtube_session.sh" "$PROJECT_DIR" "$SERVICE_USER"

VERSION="$(tr -d '[:space:]' < "$PROJECT_DIR/VERSION" 2>/dev/null || printf '1.0.0')"
log "Kurulum tamamlandı (sürüm ${VERSION})"
printf 'Panel: http://SUNUCU_IP:%s/setup\n' "$NGINX_PORT"
printf 'Servis: systemctl status %s --no-pager\n' "$APP_NAME"
printf 'Günlük: journalctl -u %s -f\n' "$APP_NAME"
printf 'Veri dizini: %s\n' "$DATA_DIR"
printf '\nYönetici girişini internete açmadan önce alan adı ve HTTPS yapılandırın.\n'
