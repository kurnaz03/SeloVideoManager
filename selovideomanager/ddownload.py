"""Ddownload API access and encrypted credentials."""
import base64
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from . import get_db

HOSTS = {"ddownload.com", "ddl.to", "ddl.ch"}
BASE = "https://api-v2.ddownload.com/api/"
_lock = threading.Lock()
_last = 0.0


def identify(url):
    try:
        p = urllib.parse.urlsplit(url)
        if (p.hostname or "").lower().removeprefix("www.") not in HOSTS:
            return None
        if p.scheme not in {"http", "https"} or p.username or p.password or p.port not in {None, 80, 443}:
            raise ValueError("Ddownload bağlantısı geçersiz.")
        match = re.fullmatch(r"/([A-Za-z0-9]{12})(?:/[^/]*)?/?", p.path)
        if not match:
            raise ValueError("Ddownload dosya paylaşım bağlantısını girin.")
        return match[1]
    except (TypeError, ValueError):
        raise ValueError("Ddownload dosya bağlantısı geçersiz.") from None


def _cipher():
    secret = current_app.config["SECRET_KEY"].encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"SeloVideoManager secrets v1\0" + secret).digest()))


def get_secret(name):
    row = get_db().execute("SELECT value FROM app_setting WHERE key = ?", (name,)).fetchone()
    if not row:
        return ""
    try:
        return _cipher().decrypt(row["value"].encode()).decode()
    except (InvalidToken, ValueError, UnicodeError):
        raise ValueError("Şifreli bilgi okunamadı. Hesabı yeniden bağlayın.") from None


def save_secret(name, value):
    db = get_db()
    if value:
        encrypted = _cipher().encrypt(value.encode()).decode()
        db.execute("""INSERT INTO app_setting (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP""", (name, encrypted))
    else:
        db.execute("DELETE FROM app_setting WHERE key = ?", (name,))
    db.commit()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(endpoint, params, post=False):
    global _last
    with _lock:
        time.sleep(max(0, .5 - (time.monotonic() - _last)))
        _last = time.monotonic()
    data = urllib.parse.urlencode(params).encode()
    url = BASE + endpoint + "?" + (urllib.parse.urlencode({"key": params["key"]}) if post else data.decode())
    req = urllib.request.Request(url, data=data if post else None,
                                 headers={"Accept": "application/json", "User-Agent": "SeloVideoManager"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as response:
            result = json.loads(response.read(1024 * 1024))
    except (OSError, ValueError, urllib.error.URLError):
        raise ValueError("Ddownload API bağlantısı başarısız. Anahtarı ve servis erişimini kontrol edin.") from None
    if not isinstance(result, dict) or result.get("status") != 200:
        status = result.get("status") if isinstance(result, dict) else None
        error = ValueError("Ddownload isteği reddedildi. Hesabı, dosyayı ve trafik sınırını kontrol edin.")
        error.status = status
        raise error
    return result.get("result")


def check_key(key):
    if not 8 <= len(key) <= 512 or any(c.isspace() for c in key):
        raise ValueError("Geçerli Ddownload API anahtarını girin.")
    info = call("account/info", {"key": key})
    if not isinstance(info, dict):
        raise ValueError("Ddownload hesap bilgisi okunamadı.")
    expiry = str(info.get("premium_expire") or "")
    try:
        date = datetime.fromtimestamp(int(expiry), timezone.utc) if expiry.isdigit() else datetime.fromisoformat(expiry.replace("Z", "+00:00"))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        premium = date > datetime.now(timezone.utc)
    except (ValueError, OverflowError, OSError):
        premium = False
    if not premium:
        raise ValueError("Ddownload Premium üyeliği etkin değil veya doğrulanamadı.")
    return expiry


def resolve(url):
    code = identify(url)
    if not code:
        raise ValueError("Ddownload bağlantısı geçersiz.")
    key = get_secret("ddownload_api_key")
    if not key:
        raise ValueError("Önce Ddownload Premium API anahtarını bağlayın.")
    files = call("file/info", {"key": key, "file_code": code})
    if isinstance(files, dict):
        files = files.get("files", [files])
    info = next((f for f in files or [] if isinstance(f, dict) and
                 (f.get("file_code") or f.get("filecode")) == code and f.get("status") == 200), None)
    if not info or not info.get("name"):
        raise ValueError("Ddownload dosyası bulunamadı.")
    try:
        link = call("file/direct_link", {"key": key, "file_code": code, "intent": "download"})
    except ValueError as error:
        if getattr(error, "status", None) != 404:
            raise
        # Some files must first be imported into the account before direct_link.
        cache = "ddownload_import_" + hashlib.sha256((key + ":" + code).encode()).hexdigest()
        own = get_secret(cache)
        if not re.fullmatch(r"[A-Za-z0-9]{12}", own):
            prepared = call("dlc/import", {"key": key, "codes": code, "fld_name": "SeloVideoManager-Downloads"}, post=True)
            items = prepared.get("items", []) if isinstance(prepared, dict) else []
            item = next((i for i in items if isinstance(i, dict) and i.get("file_code") == code and i.get("status") == 200), {})
            own = item.get("new_file_code") or ""
            if not re.fullmatch(r"[A-Za-z0-9]{12}", own):
                raise ValueError("Ddownload dosyası hesaba hazırlanamadı.") from None
            save_secret(cache, own)
        link = call("file/direct_link", {"key": key, "file_code": own, "intent": "download"})
    direct = link.get("url") if isinstance(link, dict) else None
    if not direct:
        raise ValueError("Ddownload indirme bağlantısı alınamadı.")
    return direct, str(info["name"]), int(info.get("size") or 0)


def account_action(action, key=""):
    if action == "connect":
        if not isinstance(key, str):
            raise ValueError("API anahtarı geçersiz.")
        expiry = check_key(key.strip())
        save_secret("ddownload_api_key", key.strip())
    elif action == "test":
        expiry = check_key(get_secret("ddownload_api_key"))
    elif action == "disconnect":
        save_secret("ddownload_api_key", "")
        db = get_db()
        db.execute("DELETE FROM app_setting WHERE key GLOB 'ddownload_import_*'")
        db.commit()
        return {"ok": True, "connected": False}
    else:
        raise ValueError("Geçersiz işlem.")
    return {"ok": True, "connected": True, "expires": expiry}
