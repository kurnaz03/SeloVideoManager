"""Read the latest stable release, with a GitHub web fallback."""
import json
import re
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

API = "https://api.github.com/repos/kurnaz03/SeloVideoManager/releases/latest"
WEB = "https://github.com/kurnaz03/SeloVideoManager/releases/latest"
TAG = re.compile(r"v?(\d+\.\d+\.\d+)")


def latest_version():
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
