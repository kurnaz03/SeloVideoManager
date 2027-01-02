#!/usr/bin/env bash
set -Eeuo pipefail

RELEASE_TAG="${1:-}"
APP_DIR="/opt/selovideomanager-agent"
AGENT_USER="selovideomanager-agent"
SERVICE="selovideomanager-agent.service"
fail() { printf 'HATA: %s\n' "$*" >&2; exit 1; }
log() { printf '\n==> %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || fail "Ajan güncellemesi root yetkisi ister; sudo ile çalıştır."
[[ "$RELEASE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Sürüm etiketi geçersiz."
[ -x "$APP_DIR/venv/bin/python" ] || fail "Ajan Python ortamı bulunamadı."
[ -f "$APP_DIR/balance_agent.py" ] || fail "Kurulu ajan dosyası bulunamadı."
systemctl cat "$SERVICE" >/dev/null 2>&1 || fail "Ajan systemd servisi bulunamadı."

tmp="$(mktemp)"
backup="$APP_DIR/balance_agent.py.previous"
cleanup() { rm -f "$tmp"; }
trap cleanup EXIT

log "Torrent bileşeni kuruluyor"
apt-get update
apt-get install -y python3-libtorrent

log "Resmî $RELEASE_TAG ajanı indiriliyor"
curl --fail --silent --show-error --location \
  "https://raw.githubusercontent.com/kurnaz03/SeloVideoManager/$RELEASE_TAG/selovideomanager/balance_agent.py" \
  -o "$tmp"
"$APP_DIR/venv/bin/python" -m py_compile "$tmp" || fail "Yeni ajan dosyasının Python kontrolü başarısız."
chown "$AGENT_USER:$AGENT_USER" "$tmp"
chmod 755 "$tmp"

for group in render video; do
  if getent group "$group" >/dev/null; then usermod -a -G "$group" "$AGENT_USER"; fi
done

log "Ajan dosyası yedekleniyor ve yenileniyor"
cp -p "$APP_DIR/balance_agent.py" "$backup"
install -o "$AGENT_USER" -g "$AGENT_USER" -m 755 "$tmp" "$APP_DIR/balance_agent.py"
if systemctl restart "$SERVICE"; then
  for _ in $(seq 1 15); do
    if systemctl is-active --quiet "$SERVICE"; then
      rm -f "$backup"
      log "Ajan $RELEASE_TAG sürümüne güncellendi"
      exit 0
    fi
    sleep 1
  done
fi

log "Yeni ajan başlamadı; önceki sürüm geri yükleniyor"
install -o "$AGENT_USER" -g "$AGENT_USER" -m 755 "$backup" "$APP_DIR/balance_agent.py"
systemctl restart "$SERVICE" || true
fail "Ajan güncellemesi başarısız oldu; önceki sürüm geri yüklendi."

