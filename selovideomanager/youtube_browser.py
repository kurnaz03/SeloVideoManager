"""Start and inspect the private, loopback-only YouTube browser."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import urllib.request
from urllib.parse import urlsplit

PORT = 9223
UNIT = "selovideomanager-youtube-browser.service"
HOSTS = frozenset({"www.youtube.com", "youtube.com", "m.youtube.com",
                   "accounts.google.com", "consent.google.com", "consent.youtube.com"})
CHROMIUM = Path("/usr/bin/chromium")
XVFB_RUN = Path("/usr/bin/xvfb-run")
XAUTH = Path("/usr/bin/xauth")


class BrowserError(RuntimeError):
    pass


def _request(path, method="GET"):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method)
    with opener.open(req, timeout=2) as response:
        return json.loads(response.read(1024 * 1024))


def allowed_page(page):
    if not isinstance(page, dict) or page.get("type") != "page":
        return False
    url = page.get("url", "")
    if url == "about:blank":
        return True
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname in HOSTS
                and parsed.port in (None, 443) and not parsed.username and not parsed.password)
    except (TypeError, ValueError):
        return False


def pages():
    result = _request("/json/list")
    if not isinstance(result, list):
        raise BrowserError("Tarayıcı yanıtı geçersiz.")
    # A previous cookie transfer may have left an about:blank tab open.
    return sorted((page for page in result if allowed_page(page)),
                  key=lambda page: page.get("url") == "about:blank")


def _unit_state():
    if os.name != "posix":
        return "unavailable"
    try:
        result = subprocess.run(["/usr/bin/systemctl", "show", UNIT,
                                 "--property=ActiveState", "--value"],
                                capture_output=True, text=True, timeout=3, check=False)
        return result.stdout.strip() if result.returncode == 0 else "unavailable"
    except (OSError, subprocess.SubprocessError):
        return "unavailable"


def _private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise BrowserError("Tarayıcı profil dizininin sahibi veya türü geçersiz.")
    if info.st_mode & 0o077:
        path.chmod(0o700)
    return path


def _private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise BrowserError("Tarayıcı dosyasının sahibi veya türü geçersiz.")
        os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
    return fd


def _running(data_dir):
    if os.name != "posix":
        return False
    import fcntl
    try:
        fd = os.open(data_dir / ".youtube-browser-launch.lock", os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def status(data_dir):
    try:
        targets = pages()
    except (OSError, ValueError, BrowserError):
        targets = None
    if targets and targets[0].get("url") != "about:blank":
        return {"ready": True, "state": "ready", "message": "Sunucu tarayıcısı hazır."}
    if targets is not None:
        return {"ready": False, "state": "page_missing", "message": "YouTube sekmesi açılmayı bekliyor."}
    if _running(data_dir) or _unit_state() in {"active", "activating"}:
        return {"ready": False, "state": "starting", "message": "Tarayıcı bağlantısı bekleniyor."}
    return {"ready": False, "state": "stopped", "message": "Sunucu tarayıcısı başlatılmayı bekliyor."}


def _launch(data_dir):
    if os.name != "posix" or os.geteuid() == 0:
        raise BrowserError("Tarayıcı panelin yetkisiz servis hesabıyla çalıştırılmalıdır.")
    if not os.access(CHROMIUM, os.X_OK):
        raise BrowserError("Chromium kurulu değil. Kurulum komutunu sunucuda çalıştırın.")
    import fcntl
    lock = log = None
    try:
        lock = _private_file(data_dir / ".youtube-browser-launch.lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        profile = _private_directory(data_dir / "youtube-browser")
        log = _private_file(data_dir / "youtube-browser-start.log")
        os.ftruncate(log, 0)
        args = [str(CHROMIUM), f"--user-data-dir={profile}",
                "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={PORT}",
                "--no-first-run", "--no-default-browser-check", "--disable-dev-shm-usage",
                "--disable-session-crashed-bubble", "--window-size=1280,900", "https://www.youtube.com/"]
        if os.access(XVFB_RUN, os.X_OK) and os.access(XAUTH, os.X_OK):
            args = [str(XVFB_RUN), "-a", "-s", "-screen 0 1280x900x24", *args]
        else:
            args.insert(1, "--headless=new")
        env = os.environ.copy()
        env["HOME"] = str(profile)
        # The supervisor retains the lock even when Chromium closes extra file descriptors.
        command = [sys.executable, str(Path(__file__).resolve()), "--supervise", *args]
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         cwd=profile, env=env, start_new_session=True, pass_fds=(lock,))
    except OSError as error:
        raise BrowserError("Tarayıcı başlatılamadı. Profil izinlerini ve başlangıç günlüğünü kontrol edin.") from error
    finally:
        if log is not None:
            os.close(log)
        if lock is not None:
            os.close(lock)


def start(data_dir):
    try:
        targets = pages()
    except (OSError, ValueError, BrowserError):
        targets = None
    if targets is not None:
        if targets and targets[0].get("url") != "about:blank":
            return {"ready": True, "state": "ready", "message": "Sunucu tarayıcısı hazır."}
        try:
            _request("/json/new?https://www.youtube.com/", method="PUT")
        except (OSError, ValueError, BrowserError) as error:
            raise BrowserError("YouTube sekmesi açılamadı. Tarayıcı bağlantısını kontrol edin.") from error
    elif not _running(data_dir) and _unit_state() not in {"active", "activating", "deactivating"}:
        _launch(data_dir)
    return {"ready": False, "state": "starting", "message": "YouTube tarayıcısı başlatılıyor."}


if __name__ == "__main__" and len(sys.argv) > 2 and sys.argv[1] == "--supervise":
    sys.exit(subprocess.call(sys.argv[2:], close_fds=True))
