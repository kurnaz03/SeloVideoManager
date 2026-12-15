#!/usr/bin/env bash
set -u

section() { printf '\n===== %s =====\n' "$*"; }
report() {
  local label="$1"; shift
  section "$label"
  "$@" 2>&1
  local code=$?
  printf '[exit %s]\n' "$code"
}

[ "$(id -u)" -eq 0 ] || { echo "HATA: Tanı root yetkisi ister."; exit 1; }
section "OS ve çalışan çekirdek"
cat /etc/os-release
uname -a
section "NVIDIA PCI cihazı"
lspci -nn 2>&1 | grep -i nvidia || true
report "Secure Boot" mokutil --sb-state
report "DKMS durumları" dkms status
report "NVIDIA modül bilgisi" modinfo -F version nvidia
report "Yüklenmiş NVIDIA modülleri" lsmod
section "NVIDIA modülü yükleme denemesi"
modprobe nvidia 2>&1
printf '[modprobe exit %s]\n' "$?"
report "nvidia-smi sonucu" nvidia-smi
section "Çekirdek günlüklerinde NVIDIA hataları"
dmesg 2>&1 | grep -Ei 'nvidia|NVRM|module verification|key was rejected|lockdown' | tail -n 80 || true
section "Tanı tamamlandı; paket veya sistem ayarı değiştirilmedi, yeniden başlatma yapılmadı"
