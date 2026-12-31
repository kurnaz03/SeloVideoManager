#!/usr/bin/env python3
"""Download and safely install the latest stable SeloVideoManager release."""

import fcntl
import json
import os
import platform
import hashlib
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.request import Request, urlopen

try:
    from .release_source import latest_version
except ImportError:
    from release_source import latest_version


OWNER_REPO = "kurnaz03/SeloVideoManager"
API_URL = f"https://api.github.com/repos/{OWNER_REPO}/releases/latest"
VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_CONTENT_BYTES = 250 * 1024 * 1024


def write_status(path, stage, message, version=None, progress=None, download=None):
    payload = {"stage": stage, "message": message, "updated_at": int(time.time())}
    if progress is not None:
        payload["progress"] = progress
    if download is not None:
        payload["download"] = download
    if version:
        payload["version"] = version
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def version_tuple(value):
    match = VERSION_RE.fullmatch(value.strip())
    if not match:
        raise ValueError("GitHub sürüm etiketi geçerli değil.")
    return tuple(int(item) for item in match.groups())


def fetch_release():
    version = latest_version()
    version_tuple(version)
    return "v" + version, version


def download_archive(tag, destination, status_path=None, version=None):
    url = f"https://github.com/{OWNER_REPO}/archive/refs/tags/{tag}.tar.gz"
    request = Request(url, headers={"User-Agent": "SeloVideoManager-Updater"})
    total = 0
    with urlopen(request, timeout=30) as response, destination.open("wb") as output:
        try:
            expected = int(response.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            expected = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise ValueError("Güncelleme paketi izin verilen boyutu aşıyor.")
            output.write(chunk)
            if status_path:
                ratio = min(1, total / expected) if expected > 0 else None
                write_status(status_path, "downloading", "GitHub sürümü indiriliyor.", version,
                             5 + int(ratio * 30) if ratio is not None else None,
                             {"received": total, "total": expected or None})
    if total == 0:
        raise ValueError("GitHub boş bir güncelleme paketi döndürdü.")


def extract_release(archive_path, destination, expected_version):
    allowed_root = f"SeloVideoManager-{expected_version}"
    total = 0
    files = {}
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            parts = PurePosixPath(member.name).parts
            if not parts or parts[0] != allowed_root or ".." in parts or member.name.startswith("/"):
                raise ValueError("Güncelleme arşivinde beklenmeyen dosya yolu var.")
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError("Güncelleme arşivinde güvenli olmayan dosya türü var.")
            relative = PurePosixPath(*parts[1:])
            if not relative.parts:
                continue
            rel = relative.as_posix()
            if not (rel.startswith("selovideomanager/") or rel in {"requirements.txt", "VERSION", "wsgi.py"}):
                continue
            total += member.size
            if member.size < 0 or total > MAX_CONTENT_BYTES:
                raise ValueError("Güncelleme içeriği izin verilen boyutu aşıyor.")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("Güncelleme dosyası okunamadı.")
            files[rel] = stream.read(MAX_CONTENT_BYTES + 1)

    required = {"requirements.txt", "VERSION", "wsgi.py"}
    if not required.issubset(files) or not any(name.startswith("selovideomanager/") for name in files):
        raise ValueError("GitHub paketi gerekli uygulama dosyalarını içermiyor.")
    declared_version = files["VERSION"].decode("utf-8").strip()
    if declared_version != expected_version:
        raise ValueError("Sürüm etiketi ile paketteki VERSION uyuşmuyor.")

    destination.mkdir(parents=True, exist_ok=True)
    for relative, content in files.items():
        if relative.endswith((".py", ".html", ".css", ".js")):
            decoded = content.decode("utf-8")
            if "\ufffd" in decoded:
                raise ValueError(f"UTF-8 metin hatalı: {relative}")
        target = destination.joinpath(*PurePosixPath(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def stop_gunicorn(master_pid, project_dir):
    try:
        proc = Path("/proc") / str(master_pid)
        command = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="ignore")
        cwd = Path(os.readlink(proc / "cwd")).resolve()
        if "gunicorn" in command and cwd == project_dir.resolve():
            os.kill(master_pid, signal.SIGKILL)
            return
    except (OSError, PermissionError, ValueError):
        pass
    # Rollback path: locate this app's Gunicorn master after a failed restart.
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="ignore")
            cwd = Path(os.readlink(entry / "cwd")).resolve()
            if "gunicorn" in command and cwd == project_dir.resolve():
                os.kill(int(entry.name), signal.SIGKILL)
        except (OSError, PermissionError, ValueError):
            continue


def wait_for_health(expected_version, timeout=90):
    deadline = time.monotonic() + timeout
    url = "http://127.0.0.1:5000/health"
    while time.monotonic() < deadline:
        try:
            request = Request(url, headers={"User-Agent": "SeloVideoManager-Updater"})
            with urlopen(request, timeout=2) as response:
                data = json.loads(response.read(4096).decode("utf-8"))
            if data.get("status") == "ok" and data.get("version") == expected_version:
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def atomic_write(path, content):
    temp = path.with_name(path.name + ".update-tmp")
    temp.write_bytes(content)
    os.replace(temp, path)



def install_deno(project_dir):
    """Install verified official Deno in the app-owned directory without unzip."""
    destination = project_dir / ".local" / "bin" / "deno"
    if destination.is_file() and os.access(destination, os.X_OK):
        try:
            current = subprocess.run(
                [str(destination), "--version"], stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, timeout=10,
            )
            match = re.search(r"^deno (\d+)\.(\d+)", current.stdout, re.M)
            if current.returncode == 0 and match and tuple(map(int, match.groups())) >= (2, 3):
                return destination
        except (OSError, subprocess.SubprocessError):
            pass

    machine = platform.machine().lower()
    target = {
        "x86_64": "x86_64-unknown-linux-gnu",
        "amd64": "x86_64-unknown-linux-gnu",
        "aarch64": "aarch64-unknown-linux-gnu",
        "arm64": "aarch64-unknown-linux-gnu",
    }.get(machine)
    if not target:
        raise RuntimeError(f"Bu sunucu mimarisinde Deno kurulumu desteklenmiyor: {machine}")

    archive_url = f"https://github.com/denoland/deno/releases/latest/download/deno-{target}.zip"
    checksum_url = archive_url + ".sha256sum"
    headers = {"User-Agent": "SeloVideoManager-Updater"}
    with urlopen(Request(checksum_url, headers=headers), timeout=30) as response:
        checksum_text = response.read(4096).decode("ascii", errors="replace")
    checksum_match = re.search(r"\b([0-9a-fA-F]{64})\b", checksum_text)
    if not checksum_match:
        raise RuntimeError("Deno SHA-256 doğrulama bilgisi alınamadı.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="selo-deno-") as temp_name:
        temp_dir = Path(temp_name)
        archive_path = temp_dir / "deno.zip"
        digest = hashlib.sha256()
        total = 0
        with urlopen(Request(archive_url, headers=headers), timeout=60) as response, archive_path.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 100 * 1024 * 1024:
                    raise RuntimeError("Deno paketi beklenen boyut sınırını aştı.")
                digest.update(chunk)
                output.write(chunk)
        if total == 0 or digest.hexdigest().lower() != checksum_match.group(1).lower():
            raise RuntimeError("Deno paketinin SHA-256 doğrulaması başarısız.")

        binary_tmp = temp_dir / "deno"
        try:
            with zipfile.ZipFile(archive_path) as bundle:
                info = bundle.getinfo("deno")
                if not info.file_size or info.file_size > 200 * 1024 * 1024:
                    raise RuntimeError("Deno çalıştırılabilir dosyasının boyutu geçersiz.")
                with bundle.open(info) as source, binary_tmp.open("wb") as output:
                    shutil.copyfileobj(source, output)
        except (KeyError, zipfile.BadZipFile) as error:
            raise RuntimeError("Deno arşivinde beklenen çalıştırılabilir dosya bulunamadı.") from error

        binary_tmp.chmod(0o750)
        result = subprocess.run(
            [str(binary_tmp), "--version"], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, timeout=20,
        )
        match = re.search(r"^deno (\d+)\.(\d+)", result.stdout, re.M)
        if result.returncode or not match or tuple(map(int, match.groups())) < (2, 3):
            raise RuntimeError("İndirilen Deno sürümü yt-dlp için uygun değil.")
        installed_tmp = destination.with_name("deno.install-tmp")
        shutil.copy2(binary_tmp, installed_tmp)
        installed_tmp.chmod(0o750)
        os.replace(installed_tmp, destination)
    return destination

def main():
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        raise SystemExit("Gunicorn master PID eksik.")
    master_pid = int(sys.argv[1])
    project_dir = Path(__file__).resolve().parent.parent
    data_dir = Path(os.environ["DATABASE_PATH"]).resolve().parent
    status_path = data_dir / "update-status.json"
    lock_path = data_dir / "update.lock"
    data_dir.mkdir(parents=True, exist_ok=True)

    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return

        temp_dir = Path(tempfile.mkdtemp(prefix=".update-", dir=project_dir))
        backup_dir = data_dir / "update-backup"
        replaced = False
        try:
            write_status(status_path, "downloading", "GitHub sürümü indiriliyor.", progress=5)
            tag, version = fetch_release()
            current_version = (project_dir / "VERSION").read_text(encoding="utf-8").strip()
            if version_tuple(version) <= version_tuple(current_version):
                write_status(status_path, "up-to-date", "Uygulama zaten güncel.", current_version)
                return

            archive_path = temp_dir / "release.tar.gz"
            staged = temp_dir / "release"
            write_status(status_path, "installing", f"v{version} hazırlanıyor.", version, 40)
            download_archive(tag, archive_path, status_path, version)
            extract_release(archive_path, staged, version)

            if backup_dir.exists():
                shutil.rmtree(backup_dir)
            backup_dir.mkdir(mode=0o700)
            shutil.copytree(project_dir / "selovideomanager", backup_dir / "selovideomanager")
            for name in ("requirements.txt", "VERSION", "wsgi.py"):
                shutil.copy2(project_dir / name, backup_dir / name)

            old_package = project_dir / "selovideomanager.old"
            if old_package.exists():
                shutil.rmtree(old_package)
            os.replace(project_dir / "selovideomanager", old_package)
            os.replace(staged / "selovideomanager", project_dir / "selovideomanager")
            replaced = True
            for name in ("requirements.txt", "VERSION", "wsgi.py"):
                atomic_write(project_dir / name, (staged / name).read_bytes())
            shutil.rmtree(old_package)

            write_status(status_path, "installing", "Python paketleri güncelleniyor.", version, 60)
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", str(project_dir / "requirements.txt")],
                cwd=project_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=300,
            )
            if result.returncode:
                raise RuntimeError("Python paketleri kurulamadı; önceki sürüm geri yükleniyor.")

            write_status(status_path, "installing", "Deno JavaScript çalışma zamanı kuruluyor.", version, 75)
            install_deno(project_dir)

            write_status(status_path, "restarting", "Servis yeni sürümle yeniden başlatılıyor.", version, 90)
            stop_gunicorn(master_pid, project_dir)
            if not wait_for_health(version):
                raise RuntimeError("Yeni sürüm sağlık kontrolünü geçemedi; önceki sürüm geri yükleniyor.")

            write_status(status_path, "complete", f"Güncelleme v{version} sürümüne tamamlandı.", version, 100)
            shutil.rmtree(backup_dir, ignore_errors=True)
        except Exception as error:
            if replaced and backup_dir.exists():
                try:
                    failed_package = project_dir / "selovideomanager.failed"
                    if failed_package.exists():
                        shutil.rmtree(failed_package)
                    if (project_dir / "selovideomanager").exists():
                        os.replace(project_dir / "selovideomanager", failed_package)
                    os.replace(backup_dir / "selovideomanager", project_dir / "selovideomanager")
                    for name in ("requirements.txt", "VERSION", "wsgi.py"):
                        atomic_write(project_dir / name, (backup_dir / name).read_bytes())
                    subprocess.run(
                        [sys.executable, "-m", "pip", "install", "-r", str(project_dir / "requirements.txt")],
                        cwd=project_dir,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=300,
                    )
                    stop_gunicorn(master_pid, project_dir)
                    if failed_package.exists():
                        shutil.rmtree(failed_package, ignore_errors=True)
                except Exception:
                    pass
            write_status(status_path, "failed", str(error), current_version if "current_version" in locals() else None)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
