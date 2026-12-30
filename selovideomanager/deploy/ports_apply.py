#!/usr/bin/env python3
"""Root-only, fixed-scope Nginx listener helper."""
import json
import os
import re
import socket
import subprocess
import tempfile
from pathlib import Path

DATA = Path("/var/lib/selovideomanager")
REQUEST = DATA / "ports-request.json"
STATUS = DATA / "ports-status.json"
CONF = Path("/etc/nginx/conf.d/selovideomanager-ports.conf")
PROXY = """proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 3600s;"""


def atomic_write(path, data, mode=0o644):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".selo-ports-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def status(stage, message):
    atomic_write(STATUS, json.dumps({"stage": stage, "message": message}, ensure_ascii=False))


def port(value):
    if value in ("", None):
        return None
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,5}", str(value)):
        raise ValueError("Geçersiz port.")
    number = int(value)
    if not 1024 <= number <= 65535:
        raise ValueError("Yeni dinleme portları 1024–65535 arasında olmalıdır.")
    return number


def block(number, panel):
    if panel:
        locations = "location / {\n        " + PROXY + "\n    }"
    else:
        locations = (
            "location ~ ^/(get\\.php|player_api\\.php|xmltv\\.php)$ {\n        " + PROXY + "\n    }\n"
            "    location ~ ^/(live|movie|series|playlist|customers)/ {\n        " + PROXY + "\n    }\n"
            "    location / { return 404; }"
        )
    return (
        "server {\n"
        f"    listen {number};\n    listen [::]:{number};\n"
        "    server_name _;\n    client_max_body_size 512M;\n    " + locations + "\n}\n"
    )


def nginx(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=30)


def main():
    try:
        fd = os.open(REQUEST, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = handle.read(4097)
        REQUEST.unlink(missing_ok=True)
        if len(raw) > 4096:
            raise ValueError("Port isteği çok büyük.")
        data = json.loads(raw)
        panel, m3u = port(data.get("panel")), port(data.get("m3u"))
        if not panel and not m3u:
            raise ValueError("En az bir port girin.")
        previous = CONF.read_text(encoding="utf-8") if CONF.exists() else None
        match = re.search(r"^# managed-ports:([0-9,]+)$", previous or "", re.M)
        old_ports = set(map(int, match.group(1).split(","))) if match else set()
        for number in {panel, m3u} - {None} - old_ports:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("0.0.0.0", number))
        numbers = sorted({panel, m3u} - {None})
        config = "# managed-ports:" + ",".join(map(str, numbers)) + "\n"
        for number in numbers:
            config += block(number, number == panel)
        atomic_write(CONF, config)
        try:
            check = nginx("/usr/sbin/nginx", "-t")
            if check.returncode:
                raise RuntimeError("Nginx yapılandırması geçersiz: " + check.stderr[-1200:])
            reload = nginx("/bin/systemctl", "reload", "nginx")
            if reload.returncode:
                raise RuntimeError("Nginx yeniden yüklenemedi: " + reload.stderr[-1200:])
        except Exception:
            if previous is None:
                CONF.unlink(missing_ok=True)
            else:
                atomic_write(CONF, previous)
            nginx("/bin/systemctl", "reload", "nginx")
            raise
        status("complete", "Portlar uygulandı. Önceki panel erişim adresi korunuyor.")
    except Exception as error:
        REQUEST.unlink(missing_ok=True)
        status("failed", "Portlar uygulanamadı: " + str(error)[:1400])


if __name__ == "__main__":
    main()
