"""Import user-supplied DLC files through Ddownload's container API."""
import base64
import binascii
import html
from html.parser import HTMLParser
import json
import re
import urllib.request
from urllib.parse import unquote, urlsplit

from flask import current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature
from . import ddownload

MAX_BYTES = 2 * 1024 * 1024
MAX_FILES = 500
PART = re.compile(r"(.+)\.part(\d{1,4})\.rar", re.I)


def groups(files):
    result, multipart = [], {}
    for item in files:
        match = PART.fullmatch(item["name"])
        if not match:
            result.append({"title": item["name"], "parts": [item]})
            continue
        key = match[1].casefold()
        if key not in multipart:
            multipart[key] = {"title": match[1], "parts": []}
            result.append(multipart[key])
        multipart[key]["parts"].append(item)
    for group in result:
        parts = group["parts"]
        if PART.fullmatch(parts[0]["name"]):
            parts.sort(key=lambda x: int(PART.fullmatch(x["name"])[2]))
            numbers = [int(PART.fullmatch(x["name"])[2]) for x in parts]
            if len(parts) < 2 or numbers != list(range(1, len(parts) + 1)):
                group["error"] = "Bu RAR grubunda eksik veya yinelenen parçalar var."
    return result


def signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="selo-dlc-selection-v1")


def resolve(raw):
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("DLC dosyası boş veya 2 MB sınırını aşıyor.")
    try:
        content = re.sub(r"\s+", "", raw.decode("utf-8-sig"))
        if len(content) <= 88:
            raise ValueError()
        base64.b64decode(content[:-88], validate=True)
        base64.b64decode(content[-88:], validate=True)
    except (UnicodeError, ValueError, binascii.Error):
        raise ValueError("Geçerli bir DLC dosyası seçin.") from None
    key = ddownload.get_secret("ddownload_api_key")
    if not key:
        raise ValueError("Önce Ddownload Premium hesabını bağlayın.")
    payload = ddownload.call("dlc/container", {"key": key, "payload": content[:-88], "token": content[-88:]}, post=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("DLC yanıtı okunamadı.")
    if len(payload["items"]) > MAX_FILES:
        raise ValueError("DLC en fazla 500 dosya içerebilir.")
    files, seen = [], set()
    for item in payload["items"]:
        if not isinstance(item, dict):
            continue
        code = item.get("file_code")
        if item.get("status") != 200 or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9]{12}", code) or code in seen:
            continue
        seen.add(code)
        name = item.get("name")
        name = html.unescape(unquote(name))[:512] if isinstance(name, str) else code
        files.append({"url": f"https://ddownload.com/{code}", "name": name or code})
    if not files:
        raise ValueError("DLC içinde indirilebilir Ddownload dosyası bulunamadı.")
    return groups(files)


def public_container(url):
    """Read only ordinary public Ddownload anchors; never bypass access checks."""
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc.lower() != "hide.cx" or parsed.query or parsed.fragment
            or not re.fullmatch(r"/container/[0-9a-fA-F-]{36}/?", parsed.path)):
        raise ValueError("Geçerli bir https://hide.cx/container/ bağlantısı girin.")
    from . import download_transport

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), download_transport.HTTPS(), NoRedirect())
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "SeloVideoManager"}), timeout=20) as response:
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise ValueError()
    except (OSError, ValueError):
        raise ValueError("Hide.cx sayfası okunamadı. Varsa DLC dosyasını kullanın.") from None

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.codes = []

        def handle_starttag(self, tag, attrs):
            if tag.lower() != "a":
                return
            href = dict(attrs).get("href", "")
            try:
                code = ddownload.identify(href)
            except ValueError:
                return
            if code and code not in self.codes and len(self.codes) < MAX_FILES:
                self.codes.append(code)

    parser = Links()
    parser.feed(body.decode("utf-8", errors="replace"))
    if not parser.codes:
        raise ValueError("Sayfada açık Ddownload bağlantısı bulunamadı. Erişim doğrulaması gerekebilir; varsa DLC dosyasını kullanın.")
    key = ddownload.get_secret("ddownload_api_key")
    if not key:
        raise ValueError("Önce Ddownload Premium hesabını bağlayın.")
    files = []
    for offset in range(0, len(parser.codes), 100):
        codes = parser.codes[offset:offset + 100]
        info = ddownload.call("file/info", {"key": key, "file_code": ",".join(codes)})
        if isinstance(info, dict):
            info = info.get("files", [info])
        for item in info or []:
            if not isinstance(item, dict):
                continue
            code = item.get("file_code") or item.get("filecode")
            name = item.get("name")
            if code in codes and item.get("status") == 200 and isinstance(name, str):
                files.append({"url": f"https://ddownload.com/{code}", "name": html.unescape(unquote(name))[:512]})
    if not files:
        raise ValueError("İndirilebilir Ddownload dosyası bulunamadı.")
    return groups(files)


def selection(token):
    try:
        parts = signer().loads(token, max_age=1800)
        if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_FILES:
            raise ValueError()
        for item in parts:
            if not isinstance(item, dict) or not ddownload.identify(item["url"]) or not isinstance(item["name"], str):
                raise ValueError()
        regrouped = groups(parts)
        if len(regrouped) != 1 or regrouped[0].get("error") or regrouped[0]["parts"] != parts:
            raise ValueError()
        return parts
    except (BadSignature, KeyError, TypeError, ValueError):
        raise ValueError("DLC seçimi geçersiz veya süresi doldu. Dosyayı yeniden açın.") from None


def save_parts(job_id, parts):
    if len(parts) > 1:
        ddownload.save_secret(f"download_parts_{int(job_id)}", json.dumps(parts))


def load_parts(job_id):
    raw = ddownload.get_secret(f"download_parts_{int(job_id)}")
    return json.loads(raw) if raw else None
