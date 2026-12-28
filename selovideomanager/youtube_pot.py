"""Manage the optional local bgutil PO Token provider as the panel user."""
try:
    import fcntl
except ImportError:
    fcntl = None
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

PROVIDER_VERSION = "2.0.2"
YTDLP_VERSION = "2026.12.12"
PLUGIN_PACKAGE = "bgutil-ytdlp-pot-provider"
_guard = threading.Lock()
_started = False


def directory(app):
    return Path(app.config["DATABASE_PATH"]).resolve().parent / "youtube-pot"


def _write(path, data):
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.replace(tmp, path)


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def package_versions():
    def version(name):
        try:
            return importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            return None
    return {"yt_dlp": version("yt-dlp"), "plugin": version(PLUGIN_PACKAGE)}


def ping():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:4416/ping", timeout=2) as response:
            data = json.loads(response.read(4096))
        return data.get("version") == PROVIDER_VERSION
    except (OSError, ValueError):
        return False


def installed(root):
    marker = _read(root / "installed.json")
    name = marker.get("directory", "")
    return bool(marker.get("version") == PROVIDER_VERSION and
                re.fullmatch(r"provider-[0-9a-f]{32}", name) and
                (root / name / "server/src/main.ts").is_file())


def status(root):
    state = _read(root / "status.json")
    if state.get("state") == "installing" and fcntl is not None:
        try:
            with (root / "install.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = {"state": "error", "message": "Kurulum kesildi. Tekrar deneyin."}
        except BlockingIOError:
            pass
    return dict(state, installed=installed(root), running=ping(),
                packages=package_versions())


def _deno(project):
    local = project / ".local/bin/deno"
    found = str(local) if local.is_file() and os.access(local, os.X_OK) else shutil.which("deno")
    if not found:
        raise RuntimeError("Deno bulunamadı. Panelin Deno kurulumunu kontrol edin.")
    return found


def _env(root):
    return dict(os.environ, DENO_DIR=str(root / "deno-cache"), DENO_NO_UPDATE_CHECK="1")


def check_packages():
    if package_versions() != {"yt_dlp": YTDLP_VERSION, "plugin": PROVIDER_VERSION}:
        raise RuntimeError("yt-dlp ve PO Token eklentisi eksik veya sürümü uyumsuz. Paneli güncelleyin.")


def install(root, project):
    if fcntl is None:
        raise RuntimeError("PO Token kurulumu Linux sunucu gerektirir.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    with (root / "install.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state = root / "status.json"
        _write(state, {"state": "installing", "message": "Sağlayıcı kuruluyor."})
        dest = root / ("provider-" + uuid.uuid4().hex)
        try:
            check_packages()
            deno = _deno(project)
            if not installed(root):
                subprocess.run(["git", "clone", "--depth", "1", "--single-branch", "--branch",
                    PROVIDER_VERSION, "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git", str(dest)],
                    check=True, timeout=180, env=_env(root))
                subprocess.run([deno, "install", "--allow-scripts=npm:canvas", "--frozen"],
                    cwd=dest / "server", check=True, timeout=600, env=_env(root))
                if not (dest / "server/node_modules").is_dir():
                    raise RuntimeError("Deno bağımlılıkları kurulamadı.")
                _write(root / "installed.json", {"version": PROVIDER_VERSION, "directory": dest.name})
            _write(state, {"state": "installed", "message": "Kurulum tamamlandı. Servis başlatılıyor."})
        except Exception as exc:
            message = str(exc) if isinstance(exc, RuntimeError) else "Kurulum başarısız. Sunucu günlüğünü kontrol edin."
            _write(state, {"state": "error", "message": message})
            if dest.exists() and not installed(root):
                shutil.rmtree(dest)
            raise


def launch_install(app):
    root = directory(app)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    project = Path(app.root_path).resolve().parent
    fd = os.open(root / "install.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as log:
        subprocess.Popen([sys.executable, "-m", "selovideomanager.youtube_pot", "install",
                          str(root), str(project)], cwd=project, stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)


def _monitor(app):
    root = directory(app)
    project = Path(app.root_path).resolve().parent
    child = None
    while True:
        try:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (root / "monitor.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(5)
                    continue
                try:
                    while True:
                        if installed(root) and not ping() and (child is None or child.poll() is not None):
                            marker = _read(root / "installed.json")
                            server = root / marker["directory"] / "server"
                            fd = os.open(root / "provider.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                            with os.fdopen(fd, "ab") as log:
                                child = subprocess.Popen([_deno(project), "run", "--allow-env", "--allow-net",
                                    "--allow-ffi=.", "--allow-read=.", "../src/main.ts",
                                    "--host", "127.0.0.1", "--port", "4416"], cwd=server / "node_modules",
                                    env=_env(root), stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL)
                        time.sleep(10)
                finally:
                    if child and child.poll() is None:
                        child.terminate()
        except (OSError, RuntimeError):
            app.logger.warning("PO Token provider could not start; see provider log.")
            time.sleep(15)


def ensure_worker(app):
    global _started
    if fcntl is None:
        return
    with _guard:
        if not _started:
            _started = True
            threading.Thread(target=_monitor, args=(app,), daemon=True, name="youtube-pot-monitor").start()


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "install":
        raise SystemExit(2)
    install(Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve())
