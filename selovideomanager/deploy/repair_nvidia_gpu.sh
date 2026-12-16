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
log "Çekirdek başlıkları, NVIDIA sürücüsü ve nvidia-smi kuruluyor"
apt-get install -y linux-headers-amd64 nvidia-driver nvidia-smi
log "NVIDIA DKMS modülleri"
if command -v dkms >/dev/null 2>&1; then
  dkms status 2>&1 | grep -i nvidia || true
fi
install -d -m 755 /var/lib/selovideomanager-agent
if nvidia-smi -L; then
  rm -f /var/lib/selovideomanager-agent/gpu-driver-state
  log "NVIDIA GPU hazır; yeniden başlatma gerekmiyor"
  printf 'GPU_STATUS_READY=1\n'
  exit 0
fi
log "GPU modülü hâlâ hazır değil; initramfs güncellenip sunucu yeniden başlatılacak"
update-initramfs -u -k all
printf 'installed_reboot_recommended\n' > /var/lib/selovideomanager-agent/gpu-driver-state
chmod 644 /var/lib/selovideomanager-agent/gpu-driver-state
printf 'GPU_STATUS_READY=0\n'
nohup sh -c 'sleep 8; systemctl reboot' </dev/null >/dev/null 2>&1 &
