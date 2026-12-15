#!/usr/bin/env bash
set -Eeuo pipefail

log() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nHATA: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "GPU onarımı root yetkisi ister."
[ -r /etc/os-release ] || fail "/etc/os-release okunamadı."
. /etc/os-release
[ "$ID" = debian ] && { [ "$VERSION_ID" = 12 ] || [ "$VERSION_ID" = 13 ]; } || fail "Yalnızca Debian 12 veya 13 destekleniyor."
command -v lspci >/dev/null 2>&1 || fail "lspci bulunamadı."
lspci -nn | grep -qi NVIDIA || fail "Sunucuda NVIDIA ekran kartı algılanmadı."

export DEBIAN_FRONTEND=noninteractive
log "Paket listeleri yenileniyor"
apt-get update
log "Çalışan Debian çekirdeği için başlıklar ve NVIDIA sürücüsü kuruluyor"
apt-get install -y linux-headers-amd64 nvidia-driver
log "NVIDIA DKMS modülleri"
if command -v dkms >/dev/null 2>&1; then
  dkms status 2>&1 | grep -i nvidia || true
fi
log "Initramfs güncelleniyor"
update-initramfs -u -k all
install -d -m 755 /var/lib/selovideomanager-agent
printf 'installed_reboot_recommended\n' > /var/lib/selovideomanager-agent/gpu-driver-state
chmod 644 /var/lib/selovideomanager-agent/gpu-driver-state
log "Sürücü paketi kuruldu; sunucu 8 saniye içinde yeniden başlatılacak"
nohup sh -c 'sleep 8; systemctl reboot' </dev/null >/dev/null 2>&1 &
