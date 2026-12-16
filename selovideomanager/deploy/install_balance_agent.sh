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
  python3 - <<'PY'
from pathlib import Path
import re
from urllib.parse import urlsplit

def official(uri):
    try:
        host = (urlsplit(uri).hostname or "").lower()
        return host.endswith(".debian.org") or host == "debian.org"
    except ValueError:
        return False

def save(path, original, updated):
    if updated == original:
        return False
    backup = path.with_suffix(path.suffix + ".selovideomanager-backup")
    if not backup.exists():
        backup.write_text(original, encoding="utf-8")
    temp = path.with_suffix(path.suffix + ".selovideomanager-tmp")
    temp.write_text(updated, encoding="utf-8")
    temp.chmod(path.stat().st_mode & 0o777)
    temp.replace(path)
    return True

def update_list(path):
    if not path.is_file():
        return False
    original = path.read_text(encoding="utf-8")
    output = []
    for line in original.splitlines(keepends=True):
        ending = "\n" if line.endswith("\n") else ""
        raw = line.rstrip("\r\n")
        main, marker, comment = raw.partition("#")
        parts = main.split()
        if len(parts) < 4 or parts[0] not in {"deb", "deb-src"}:
            output.append(line)
            continue
        index = 1
        if parts[index].startswith("["):
            while index < len(parts) and not parts[index].endswith("]"):
                index += 1
            index += 1
        if index + 1 >= len(parts) or not official(parts[index]):
            output.append(line)
            continue
        components = parts[index + 2:]
        for item in ("contrib", "non-free", "non-free-firmware"):
            if item not in components:
                components.append(item)
        parts = parts[:index + 2] + components
        suffix = (" #" + comment) if marker else ""
        output.append(" ".join(parts) + suffix + ending)
    return save(path, original, "".join(output))

def update_sources(path):
    if not path.is_file():
        return False
    original = path.read_text(encoding="utf-8")
    stanzas = re.split(r"(\n\s*\n)", original)
    for index in range(0, len(stanzas), 2):
        stanza = stanzas[index]
        uri_lines = re.findall(r"(?im)^URIs:\s*(.+)$", stanza)
        if not uri_lines or not any(official(uri) for uri in uri_lines[0].split()):
            continue
        match = re.search(r"(?im)^Components:\s*(.*)$", stanza)
        if not match:
            continue
        components = match.group(1).split()
        missing = [item for item in ("contrib", "non-free", "non-free-firmware") if item not in components]
        if missing:
            start, end = match.span(1)
            stanzas[index] = stanza[:start] + match.group(1) + " " + " ".join(missing) + stanza[end:]
    return save(path, original, "".join(stanzas))

sources = [Path("/etc/apt/sources.list")]
sources += sorted(Path("/etc/apt/sources.list.d").glob("*.list"))
sources += sorted(Path("/etc/apt/sources.list.d").glob("*.sources"))
changed = False
for source in sources:
    changed |= update_sources(source) if source.suffix == ".sources" else update_list(source)
if not any(source.is_file() for source in sources):
    raise SystemExit("Debian paket kaynakları bulunamadı.")
print("Resmî Debian kaynakları sürücü paketleri için hazırlandı." if changed else "Debian sürücü paket bileşenleri zaten etkin.")
PY
  apt-get update
  if apt-get install -y linux-headers-amd64 nvidia-driver nvidia-smi; then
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
