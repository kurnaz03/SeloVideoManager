#!/usr/bin/env python3
"""Root-owned, fixed-purpose HTTPS installer for SeloVideoManager."""

import fcntl
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path


APP_USER = "selovideomanager"
DATA_DIR = Path("/var/lib/selovideomanager")
REQUEST_FILE = DATA_DIR / "https-request.json"
STATUS_FILE = DATA_DIR / "https-status.json"
LOCK_FILE = Path("/run/lock/selovideomanager-https.lock")
SITE_FILE = Path("/etc/nginx/sites-available/selovideomanager")
ACME_FILE = Path("/etc/nginx/sites-available/selovideomanager-acme")
ACME_LINK = Path("/etc/nginx/sites-enabled/selovideomanager-acme")
WEBROOT = Path("/var/www/selovideomanager-acme")
APP_ENV = Path("/opt/selovideomanager/.env")
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$",
    re.IGNORECASE,
)


def write_status(stage, message, domain):
    payload = {
        "stage": stage,
        "message": message,
        "domain": domain,
        "updated_at": int(time.time()),
    }
    fd, temp_name = tempfile.mkstemp(prefix=".https-status-", dir=DATA_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, STATUS_FILE)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def load_request():
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(REQUEST_FILE, flags)
    try:
        info = os.fstat(fd)
        expected_uid = pwd.getpwnam(APP_USER).pw_uid
        if not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid or info.st_size > 4096:
            raise ValueError("HTTPS isteği güvenli değil.")
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
            request = json.load(handle)
    finally:
        os.close(fd)
        REQUEST_FILE.unlink(missing_ok=True)
    if not isinstance(request, dict) or set(request) != {"domain", "requested_at"}:
        raise ValueError("HTTPS isteği beklenen biçimde değil.")
    domain = request["domain"]
    if not isinstance(domain, str) or not DOMAIN_RE.fullmatch(domain):
        raise ValueError("Alan adı geçerli değil.")
    return domain.lower()


def run(command, timeout=30):
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )


def nginx_config(domain):
    cert_dir = f"/etc/letsencrypt/live/{domain}"
    return f'''server {{
    listen 80;
    listen [::]:80;
    server_name {domain};
    location ^~ /.well-known/acme-challenge/ {{
        root {WEBROOT};
        default_type "text/plain";
        try_files $uri =404;
    }}
    location / {{ return 301 https://{domain}$request_uri; }}
}}

server {{
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name {domain};
    ssl_certificate {cert_dir}/fullchain.pem;
    ssl_certificate_key {cert_dir}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 512M;
    proxy_read_timeout 3600;
    proxy_connect_timeout 60;
    proxy_send_timeout 3600;
    location / {{
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }}
}}

server {{
    listen 8091 default_server;
    listen [::]:8091 default_server;
    server_name _;
    return 301 https://{domain}$request_uri;
}}
'''


def atomic_root_write(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def set_secure_cookie(enabled):
    owner = pwd.getpwnam(APP_USER)
    text = APP_ENV.read_text(encoding="utf-8") if APP_ENV.exists() else ""
    rows = [line for line in text.splitlines() if not line.startswith("SESSION_COOKIE_SECURE=")]
    if enabled:
        rows.append("SESSION_COOKIE_SECURE=true")
    fd, temp_name = tempfile.mkstemp(prefix=".env-https-", dir=APP_ENV.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chown(temp_name, owner.pw_uid, owner.pw_gid)
        os.chmod(temp_name, 0o640)
        os.replace(temp_name, APP_ENV)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def apply(domain):
    if not SITE_FILE.is_file() or not APP_ENV.is_file():
        raise RuntimeError("SeloVideoManager kurulum dosyaları bulunamadı.")
    if not shutil.which("certbot"):
        raise RuntimeError("Certbot kurulu değil. HTTPS yardımcı kurulum komutunu yeniden çalıştırın.")

    WEBROOT.mkdir(parents=True, exist_ok=True)
    WEBROOT.chmod(0o755)
    previous_site = SITE_FILE.read_text(encoding="utf-8")
    previous_env = APP_ENV.read_text(encoding="utf-8")
    write_status("validating", "Alan adı ve Nginx yapılandırması kontrol ediliyor.", domain)

    acme_config = f'''server {{
    listen 80;
    listen [::]:80;
    server_name {domain};
    location ^~ /.well-known/acme-challenge/ {{
        root {WEBROOT};
        default_type "text/plain";
        try_files $uri =404;
    }}
    location / {{ return 404; }}
}}
'''
    atomic_root_write(ACME_FILE, acme_config)
    ACME_LINK.parent.mkdir(parents=True, exist_ok=True)
    if ACME_LINK.exists() or ACME_LINK.is_symlink():
        ACME_LINK.unlink()
    ACME_LINK.symlink_to(ACME_FILE)
    result = run(["nginx", "-t"])
    if result.returncode:
        ACME_LINK.unlink(missing_ok=True)
        raise RuntimeError("Geçici Nginx doğrulaması başarısız oldu.")
    if run(["systemctl", "reload", "nginx"]).returncode:
        ACME_LINK.unlink(missing_ok=True)
        raise RuntimeError("Nginx ACME doğrulaması için yeniden yüklenemedi.")

    write_status("issuing", "Let's Encrypt sertifikası isteniyor. DNS ve 80 numaralı port erişilebilir olmalı.", domain)
    result = run([
        "certbot", "certonly", "--non-interactive", "--agree-tos",
        "--register-unsafely-without-email", "--webroot", "-w", str(WEBROOT), "-d", domain,
    ], timeout=240)
    cert_dir = Path("/etc/letsencrypt/live") / domain
    if result.returncode or not (cert_dir / "fullchain.pem").is_file() or not (cert_dir / "privkey.pem").is_file():
        ACME_LINK.unlink(missing_ok=True)
        run(["nginx", "-t"])
        run(["systemctl", "reload", "nginx"])
        raise RuntimeError("Sertifika alınamadı. DNS A/AAAA kayıtlarını ve 80 portunu kontrol edin.")

    backup = Path("/root/selovideomanager-nginx-before-https.conf")
    atomic_root_write(backup, previous_site)
    write_status("configuring", "HTTPS Nginx yapılandırması uygulanıyor.", domain)
    try:
        atomic_root_write(SITE_FILE, nginx_config(domain))
        ACME_LINK.unlink(missing_ok=True)
        result = run(["nginx", "-t"])
        if result.returncode:
            raise RuntimeError("HTTPS Nginx yapılandırması doğrulanamadı.")
        set_secure_cookie(True)
        if run(["systemctl", "reload", "nginx"]).returncode:
            raise RuntimeError("Nginx HTTPS yapılandırması yüklenemedi.")
        write_status("restarting", "HTTPS etkinleştirildi; panel güvenli oturum çerezi için yeniden başlıyor.", domain)
        time.sleep(3)
        if run(["systemctl", "restart", "selovideomanager"], timeout=60).returncode:
            raise RuntimeError("Panel servisi yeniden başlatılamadı.")
    except Exception:
        atomic_root_write(SITE_FILE, previous_site)
        ACME_LINK.unlink(missing_ok=True)
        set_secure_cookie("SESSION_COOKIE_SECURE=true" in previous_env.splitlines())
        run(["nginx", "-t"])
        run(["systemctl", "reload", "nginx"])
        raise

    write_status("complete", f"HTTPS etkin: https://{domain}", domain)


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        domain = ""
        try:
            domain = load_request()
            apply(domain)
        except Exception as error:
            message = str(error) or "HTTPS kurulumu başarısız oldu."
            write_status("failed", message, domain)
            raise


if __name__ == "__main__":
    main()
