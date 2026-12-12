#!/usr/bin/env bash
set -Eeuo pipefail

PANEL_URL="$1"
ENROLLMENT_TOKEN="$2"
SERVER_NAME="$3"
RELEASE_TAG="$4"
APP_DIR="/opt/selovideomanager-agent"
DATA_DIR="/var/lib/selovideomanager-agent"
AGENT_USER="selovideomanager-agent"
CONFIG_FILE="/etc/selovideomanager-agent.env"

fail() { printf 'HATA: %s\n' "$*" >&2; exit 1; }
log() { printf '\n==> %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || fail "Ajan kurulumu root yetkisi ister; sudo ile çalıştır."
case "$PANEL_URL" in https://*) ;; *) fail "Panel HTTPS kullanmalı." ;; esac
case "$ENROLLMENT_TOKEN" in *[!A-Za-z0-9_-]*|'') fail "Tek kullanımlık kayıt anahtarı geçersiz." ;; esac
[ "${#ENROLLMENT_TOKEN}" -ge 32 ] || fail "Tek kullanımlık kayıt anahtarı kısa."
[ -n "$SERVER_NAME" ] && [ "${#SERVER_NAME}" -le 80 ] || fail "Sunucu adı geçersiz."
case "$RELEASE_TAG" in v[0-9]*.[0-9]*.[0-9]*) ;; *) fail "Sürüm etiketi geçersiz." ;; esac
[ -r /etc/os-release ] || fail "/etc/os-release okunamadı."
. /etc/os-release
[ "$ID" = debian ] && { [ "$VERSION_ID" = 12 ] || [ "$VERSION_ID" = 13 ]; } || fail "Yalnızca Debian 12 veya 13 destekleniyor."

export DEBIAN_FRONTEND=noninteractive
log "Ajan paketleri kuruluyor"
apt-get update
apt-get install -y ca-certificates curl ffmpeg pciutils python3 python3-venv

GPU_KIND="none"
if lspci -nn 2>/dev/null | grep -qi NVIDIA; then
  GPU_KIND="nvidia"
elif lspci -nn 2>/dev/null | grep -Ei 'VGA compatible controller|3D controller|Display controller' | grep -qiE 'AMD|ATI'; then
  GPU_KIND="amd"
elif lspci -nn 2>/dev/null | grep -Ei 'VGA compatible controller|3D controller|Display controller' | grep -qi Intel; then
  GPU_KIND="intel"
fi
GPU_STATE="none"
install -d -m 755 "$DATA_DIR"

if [ "$GPU_KIND" = nvidia ]; then
  log "NVIDIA ekran kartı algılandı; resmî Debian nvidia-driver paketi kuruluyor"
  for source in /etc/apt/sources.list /etc/apt/sources.list.d/*.list; do
    [ -f "$source" ] || continue
    if grep -Eq '^[[:space:]]*deb(-src)?[[:space:]].*(deb.debian.org|security.debian.org)' "$source"; then
      [ -e "$source.selovideomanager-backup" ] || cp -a "$source" "$source.selovideomanager-backup"
      sed -E -i '/^[[:space:]]*deb(-src)?[[:space:]].*(deb.debian.org|security.debian.org)/ { /(^|[[:space:]])non-free([[:space:]]|$)/! s/[[:space:]]*$/ contrib non-free non-free-firmware/; }' "$source"
    fi
  done
  apt-get update
  if apt-get install -y nvidia-driver; then
    GPU_STATE="installed_reboot_recommended"
  else
    GPU_STATE="install_failed"
    log "NVIDIA sürücüsü kaynaklarda bulunamadı veya bu GPU ile uyumlu değil; kurulum devam ediyor"
  fi
elif [ "$GPU_KIND" = amd ]; then
  log "AMD ekran kartı algılandı; Debian firmware paketi kuruluyor"
  if apt-get install -y firmware-amd-graphics; then GPU_STATE="firmware_installed"; else GPU_STATE="firmware_install_failed"; fi
elif [ "$GPU_KIND" = intel ]; then
  log "Intel ekran kartı algılandı; Debian firmware ve VA-API paketleri kuruluyor"
  if apt-get install -y firmware-intel-graphics intel-media-va-driver; then GPU_STATE="firmware_installed"; else GPU_STATE="firmware_install_failed"; fi
fi
printf 'GPU_DRIVER_STATE=%s\n' "$GPU_STATE" > "$DATA_DIR/gpu-driver-state"

log "Ajan yazılımı indiriliyor"
install -d -m 755 "$APP_DIR" "$DATA_DIR"
curl --fail --silent --show-error --location "https://raw.githubusercontent.com/kurnaz03/SeloVideoManager/$RELEASE_TAG/selovideomanager/balance_agent.py" -o "$APP_DIR/balance_agent.py"
curl --fail --silent --show-error --location "https://raw.githubusercontent.com/kurnaz03/SeloVideoManager/$RELEASE_TAG/selovideomanager/updater.py" -o "$APP_DIR/updater.py"
chmod 755 "$APP_DIR/balance_agent.py" "$APP_DIR/updater.py"

log "YouTube çalışma zamanı güvenli SHA-256 doğrulamasıyla hazırlanıyor"
PYTHONPATH="$APP_DIR" python3 -c 'from pathlib import Path; from updater import install_deno; install_deno(Path("/opt/selovideomanager-agent"))'

log "İndirme ortamı hazırlanıyor"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/python" -m pip install --upgrade pip
"$APP_DIR/venv/bin/pip" install "yt-dlp[default]"

if ! id "$AGENT_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA_DIR" --create-home --shell /usr/sbin/nologin "$AGENT_USER"
fi
chown -R "$AGENT_USER:$AGENT_USER" "$APP_DIR" "$DATA_DIR"

log "Sunucu panelde eşleştiriliyor"
AGENT_TOKEN="$("$APP_DIR/venv/bin/python" "$APP_DIR/balance_agent.py" enroll "$PANEL_URL" "$ENROLLMENT_TOKEN" "$SERVER_NAME")"
case "$AGENT_TOKEN" in *[!A-Za-z0-9_-]*|'') fail "Panel geçerli bir ajan anahtarı döndürmedi." ;; esac
printf 'PANEL_URL=%s\nAGENT_TOKEN=%s\n' "${PANEL_URL%/}" "$AGENT_TOKEN" > "$CONFIG_FILE"
chown root:"$AGENT_USER" "$CONFIG_FILE"
chmod 640 "$CONFIG_FILE"

cat > /etc/systemd/system/selovideomanager-agent.service <<EOF
[Unit]
Description=SeloVideoManager Balance Worker
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=$AGENT_USER
Group=$AGENT_USER
EnvironmentFile=$CONFIG_FILE
Environment=SELO_AGENT_DATA=$DATA_DIR
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/balance_agent.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
ReadWritePaths=$DATA_DIR
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UMask=0027
[Install]
WantedBy=multi-user.target
EOF
chmod 644 /etc/systemd/system/selovideomanager-agent.service
systemctl daemon-reload
systemctl enable --now selovideomanager-agent.service

log "Kurulum tamamlandı"
printf 'Servis: systemctl status selovideomanager-agent --no-pager\n'
printf 'Günlük: journalctl -u selovideomanager-agent -f\n'
[ "$GPU_KIND" != nvidia ] || printf 'NVIDIA sürücüsü kurulduysa etkinleşmesi için sunucuyu yeniden başlatın.\n'
