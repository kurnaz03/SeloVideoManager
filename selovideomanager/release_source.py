"""Read the latest stable release, with a GitHub web fallback."""
import json
import re
import threading
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

API = "https://api.github.com/repos/kurnaz03/SeloVideoManager/releases/latest"
WEB = "https://github.com/kurnaz03/SeloVideoManager/releases/latest"
TAG = re.compile(r"v?(\d+\.\d+\.\d+)")


def _fetch_latest_version():
    try:
        request = Request(API, headers={"Accept": "application/vnd.github+json",
                                        "User-Agent": "SeloVideoManager-Updater"})
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
        match = TAG.fullmatch(str(payload.get("tag_name", "")))
        if not payload.get("draft") and not payload.get("prerelease") and match:
            return match.group(1)
    except (OSError, ValueError, TimeoutError):
        pass
    request = Request(WEB, headers={"User-Agent": "SeloVideoManager-Updater"})
    with urlopen(request, timeout=15) as response:
        location = urlsplit(response.geturl())
    match = re.fullmatch(r"/kurnaz03/SeloVideoManager/releases/tag/(v?\d+\.\d+\.\d+)",
                         location.path, flags=re.IGNORECASE)
    if location.scheme != "https" or location.hostname != "github.com" or not match:
        raise ValueError("GitHub kararlı sürüm adresi doğrulanamadı.")
    return TAG.fullmatch(match.group(1)).group(1)


# Cache checks per worker so open dashboards do not repeatedly contact GitHub.
_check_lock = threading.Lock()
_cached_version = None
_next_check = 0.0


def latest_version():
    global _cached_version, _next_check
    with _check_lock:
        now = time.monotonic()
        if now < _next_check:
            if _cached_version is None:
                raise ValueError("GitHub sürümü şu anda kontrol edilemiyor.")
            return _cached_version
        try:
            version = _fetch_latest_version()
        except (OSError, ValueError, TimeoutError) as error:
            _cached_version = None
            _next_check = time.monotonic() + 30
            raise ValueError("GitHub sürümü şu anda kontrol edilemiyor.") from error
        _cached_version = version
        _next_check = time.monotonic() + 60
        return version

