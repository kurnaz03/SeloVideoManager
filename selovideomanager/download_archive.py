"""Download and selectively import video files from ZIP/RAR archives."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import time
import urllib.request
import zipfile

from flask import current_app
from . import ddownload

ARCHIVES = {".zip", ".rar"}
MAX_FILE = 128 * 1024**3
MAX_TOTAL = 500 * 1024**3


def workspace(job_id):
    root = Path(current_app.config["DATABASE_PATH"]).resolve().parent / "download-archives"
    for path in (root, root / str(int(job_id))):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise ValueError("Arşiv çalışma klasörü güvenli değil.")
    return root / str(int(job_id))


def cleanup(job_id):
    path = workspace(job_id)
    shutil.rmtree(path, ignore_errors=True)
    ddownload.save_secret(f"archive_password_{int(job_id)}", "")
    ddownload.save_secret(f"download_parts_{int(job_id)}", "")


def member_path(name):
    p = PurePosixPath(name.replace("\\", "/"))
    if not name or "\0" in name or p.is_absolute() or any(x == ".." or ":" in x for x in p.parts):
        raise ValueError("Arşivde güvenli olmayan dosya yolu var.")
    return p


def open_archive(path, password):
    if path.suffix.lower() == ".zip":
        import pyzipper
        return pyzipper.AESZipFile(path)
    try:
        import rarfile
    except ImportError:
        raise ValueError("RAR desteği için Python bağımlılıklarını güncelleyin.") from None
    if not any(shutil.which(x) for x in ("unrar", "unar", "7zz", "7z")):
        raise ValueError("RAR açmak için ana sunucuda unar veya unrar kurulu olmalı.")
    archive = rarfile.RarFile(path)
    if password:
        archive.setpassword(password)
    return archive


def check_member_type(item):
    # RAR attributes from Windows are DOS attributes, not Unix file modes.
    # Only interpret Unix type bits when the archive declares Unix attributes.
    if getattr(item, "file_redir", None) is not None:
        raise ValueError("Arşivde bağlantı veya özel dosya var.")
    if callable(getattr(item, "is_symlink", None)) and item.is_symlink():
        raise ValueError("Arşivde bağlantı veya özel dosya var.")
    if hasattr(item, "create_system"):
        mode = (item.external_attr >> 16) if item.create_system == 3 else 0
    elif hasattr(item, "host_os"):
        import rarfile
        mode = item.mode if item.host_os == rarfile.RAR_OS_UNIX else 0
    else:
        raise ValueError("Arşiv dosya türü doğrulanamadı.")
    if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise ValueError("Arşivde bağlantı veya özel dosya var.")


def videos(archive, compressed_size):
    from .movies import VIDEO_EXTENSIONS
    entries = archive.infolist()
    if len(entries) > 10000:
        raise ValueError("Arşivde çok fazla dosya var.")
    found, total, names = [], 0, set()
    for item in entries:
        path = member_path(item.filename)
        check_member_type(item)
        if item.is_dir() if hasattr(item, "is_dir") else item.isdir():
            continue
        key = str(path).casefold()
        if key in names:
            raise ValueError("Arşivde yinelenen dosya adı var.")
        names.add(key)
        size = int(item.file_size)
        if size < 0 or size > MAX_FILE:
            raise ValueError("Arşiv dosyası boyut sınırını aşıyor.")
        total += size
        if path.suffix.lower() in ARCHIVES or re.search(r"(?i)\.(?:part\d+\.rar|r\d\d|z\d\d|zip\.\d+)$", str(path)):
            raise ValueError("İç içe veya parçalı arşiv desteklenmiyor. Tek parça RAR/ZIP kullanın.")
        if path.suffix.lower() in VIDEO_EXTENSIONS and not re.search(r"(?i)(?:^|[ /_.-])sample(?:[ /_.-]|$)", str(path)):
            found.append((item, path, size))
    if total > MAX_TOTAL or (total > 100 * 1024**2 and total > max(1, compressed_size) * 1000):
        raise ValueError("Arşiv açılım boyutu güvenlik sınırını aşıyor.")
    if not found or len(found) > 200:
        raise ValueError("Arşivde uygun video yok veya 200 video sınırı aşıldı.")
    return found


def episode_number(name, season):
    stem = name.stem
    match = re.search(r"(?i)(?:^|[ ._-])s(\d{1,3})[ ._-]*e(\d{1,4})(?!\d)", stem)
    if match:
        if int(match[1]) != season or re.match(r"(?i)[ ._-]*e\d", stem[match.end():]):
            raise ValueError("Arşivde sezon veya bölüm adı belirsiz.")
        return int(match[2])
    match = re.search(r"(?i)(?:^|[ ._-])(?:episode|e|bolum|bölüm)[ ._-]?(\d{1,4})(?!\d)", stem)
    if match and not re.match(r"(?i)[ ._-]*(?:e\d|-\d)", stem[match.end():]):
        return int(match[1])
    return None


def video_parts(entries):
    if len(entries) < 2:
        return None
    parts = []
    identity = None
    for item, path, size in entries:
        match = re.fullmatch(r"(?i)(.+?)[ ._-]+(?:part|pt|parca|parça)[ ._-]?(\d{1,3})", path.stem)
        if not match:
            return None
        key = (str(path.parent).casefold(), match[1].casefold(), path.suffix.lower())
        if identity is not None and key != identity:
            return None
        identity = key
        parts.append((int(match[2]), (item, path, size)))
    parts.sort(key=lambda x: x[0])
    if [n for n, _ in parts] != list(range(1, len(parts) + 1)):
        return None
    return [entry for _, entry in parts]


def join_parts(app, job, files, staged):
    from .downloader import _wait_job_control
    listing = staged / "concat.txt"
    listing.write_text("".join(f"file '{path.name}'\n" for path in files), encoding="utf-8")
    output = staged / "joined.mp4"
    command = ["ffmpeg", "-nostdin", "-v", "error", "-f", "concat", "-safe", "1",
               "-protocol_whitelist", "file", "-i", str(listing), "-map", "0:v:0",
               "-map", "0:a?", "-c", "copy", "-movflags", "+faststart", str(output)]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        while process.poll() is None:
            _wait_job_control(app, job)
            time.sleep(.25)
        if process.returncode or not output.is_file() or not output.stat().st_size:
            raise ValueError("Video parçaları birleştirilemedi. Parçaların kodeklerini kontrol edin.")
        return output
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def import_archive(app, row, source, target_dir):
    from .downloader import _wait_job_control
    from . import get_db
    job = row["id"]
    root = workspace(job)
    password = ddownload.get_secret(f"archive_password_{job}")
    staged = root / "extracted"
    if staged.exists():
        shutil.rmtree(staged)
    staged.mkdir(mode=0o700)
    published = []
    try:
        try:
            with open_archive(source, password) as archive:
                compressed_size = source.stat().st_size
                if source.name == "source.part0001.rar":
                    compressed_size = sum(p.stat().st_size for p in source.parent.glob("source.part[0-9][0-9][0-9][0-9].rar"))
                entries = videos(archive, compressed_size)
                season = None
                if row["target_type"] == "series":
                    with app.app_context():
                        season_row = get_db().execute("SELECT season_number FROM series_season WHERE id = ?", (row["season_id"],)).fetchone()
                    if not season_row:
                        raise ValueError("Sezon bulunamadı.")
                    season = season_row["season_number"]
                join = False
                if season is None and len(entries) != 1:
                    ordered = video_parts(entries)
                    if not ordered:
                        raise ValueError("Film arşivinde tek ana video veya sıralı part1/part2 parçaları olmalı.")
                    entries = ordered
                    join = True
                plan, seen = [], set()
                for item, path, size in entries:
                    number = episode_number(path, season) if season is not None else None
                    if season is not None:
                        number = number or (row["episode_number"] if len(entries) == 1 else None)
                        if not number or number < 1 or number in seen:
                            raise ValueError("Bölüm adlarında S01E02 veya E02 gibi benzersiz bölüm numaraları gerekli.")
                        seen.add(number)
                        name = f"S{season:02d}E{number:02d} [job{job}]{path.suffix.lower()}"
                    else:
                        from .downloader import _safe_component
                        title = _safe_component(row["movie_title"] or path.stem)
                        name = f"{title} [job{job}]{path.suffix.lower()}"
                    if number is not None:
                        from . import get_db
                        with app.app_context():
                            if get_db().execute("SELECT 1 FROM series_episode WHERE season_id = ? AND episode_number = ?",
                                                (row["season_id"], number)).fetchone():
                                raise ValueError(f"Bölüm {number} seçilen sezonda zaten kayıtlı.")
                    plan.append((item, size, number, name))
                if shutil.disk_usage(root).free < sum(x[1] for x in plan) + 64 * 1024**2:
                    raise ValueError("Arşivi açmak için yeterli disk alanı yok.")
                outputs = []
                for index, (item, size, number, name) in enumerate(plan):
                    local = staged / (f"video{index:04d}" + Path(item.filename).suffix.lower())
                    pwd = password.encode() if password and source.suffix.lower() == ".zip" else password or None
                    count = 0
                    with archive.open(item, pwd=pwd) as src, local.open("xb") as dst:
                        while True:
                            _wait_job_control(app, job)
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            count += len(chunk)
                            if count > size:
                                raise ValueError("Arşiv açılım boyutu beklenenden fazla.")
                            dst.write(chunk)
                    if count != size or not count:
                        raise ValueError("Arşiv videosu eksik veya boş.")
                    outputs.append((local, target_dir / name, number))
                if join:
                    combined = join_parts(app, job, [x[0] for x in outputs], staged)
                    destination = outputs[0][1].with_suffix(".mp4")
                    outputs = [(combined, destination, None)]
        except ValueError:
            raise
        except Exception as error:
            from .downloader import DownloadCancelled
            if isinstance(error, DownloadCancelled):
                raise
            raise ValueError("Arşiv açılamadı. Şifreyi, arşivi ve RAR aracını kontrol edin.") from None
        for local, destination, number in outputs:
            _wait_job_control(app, job)
            if shutil.disk_usage(destination.parent).free < local.stat().st_size + 64 * 1024**2:
                raise ValueError("Hedefte videoları kaydetmek için yeterli disk alanı yok.")
            # Exclusive creation avoids overwriting existing media.
            with local.open("rb") as src, destination.open("xb") as dst:
                published.append(destination)
                while chunk := src.read(1024 * 1024):
                    _wait_job_control(app, job)
                    dst.write(chunk)
        return [(destination, number) for _, destination, number in outputs]
    except Exception:
        for path in published:
            path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(staged, ignore_errors=True)


def download_source(app, row, url, name, expected, part_index=None, part_count=1, completed=0, part_identity=None):
    from .downloader import _wait_job_control, _update, _format_rate
    from . import download_transport
    private = row["source_type"] == "ddownload"
    download_transport.validate(url, https_only=private)
    root = workspace(row["id"])
    suffix = Path(name).suffix.lower()
    if not part_index and re.search(r"(?i)\.(?:part\d+\.rar|r\d\d|zip\.\d+)$", name):
        raise ValueError("Parçalı arşiv desteklenmiyor. Tek parça RAR/ZIP kullanın.")
    from .movies import VIDEO_EXTENSIONS
    if suffix not in ARCHIVES | set(VIDEO_EXTENSIONS):
        raise ValueError("Ddownload dosyası video veya RAR/ZIP değil.")
    if part_index and suffix != ".rar":
        raise ValueError("Parçalı arşiv RAR olmalı.")
    stem = f"source.part{part_index:04d}" if part_index else "source"
    destination = root / (stem + suffix)
    # Retry a previously completed download for the same source.
    marker = root / (stem + ".sha256")
    identity = hashlib.sha256((part_identity if part_index else row["url"]).encode()).hexdigest()
    if destination.is_file() and not destination.is_symlink() and marker.is_file() and marker.read_text() == identity:
        return destination
    if expected and (expected > MAX_FILE or shutil.disk_usage(root).free < expected + 64 * 1024**2):
        raise ValueError("Arşiv boyutu veya boş disk alanı yetersiz.")
    part = root / (stem + ".partial")
    count, started, last = 0, time.monotonic(), 0
    try:
        opener = download_transport.opener(https_only=private)
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "SeloVideoManager"}), timeout=30) as src, part.open("wb") as dst:
            if src.headers.get_content_type() in {"text/html", "application/json"}:
                raise ValueError("Ddownload video yerine hata sayfası döndürdü.")
            total = expected or int(src.headers.get("Content-Length") or 0)
            while True:
                _wait_job_control(app, row["id"])
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                count += len(chunk)
                if count > MAX_FILE or completed + count > MAX_TOTAL or shutil.disk_usage(root).free < len(chunk) + 64 * 1024**2:
                    raise ValueError("Arşiv boyutu veya boş disk sınırını aşıyor.")
                dst.write(chunk)
                now = time.monotonic()
                if now - last >= 1:
                    progress = 85 * ((part_index - 1 if part_index else 0) + (count / total if total else 0)) / part_count
                    _update(app, row["id"], progress=min(85, progress),
                            downloaded_bytes=completed + count, speed=_format_rate(count / max(.01, now - started)))
                    last = now
            if not count or (total and count != total):
                raise ValueError("Arşiv indirmesi eksik.")
        os.replace(part, destination)
        marker.write_text(identity)
        return destination
    except Exception as error:
        from .downloader import DownloadCancelled
        if isinstance(error, (ValueError, DownloadCancelled)):
            raise
        # Never include signed download URLs in logs or queue reports.
        raise ValueError("Arşiv indirilemedi. Hesabı ve bağlantıyı kontrol edin.") from None
    finally:
        part.unlink(missing_ok=True)


def run(app, row, target_dir):
    from .downloader import _safe_component, _unique_path
    with app.app_context():
        from .download_dlc import load_parts, groups
        parts = load_parts(row["id"])
        if parts:
            grouped = groups(parts)
            if (len(grouped) != 1 or grouped[0].get("error") or len(parts) < 2
                    or grouped[0]["parts"] != parts or parts[0]["url"] != row["url"]):
                raise ValueError("Arşiv parça listesi geçersiz. DLC dosyasını yeniden seçin.")
            from html import unescape
            from urllib.parse import unquote
            completed = 0
            for index, part in enumerate(parts, 1):
                root = workspace(row["id"])
                cached = root / f"source.part{index:04d}.rar"
                marker = root / f"source.part{index:04d}.sha256"
                identity = hashlib.sha256(part["url"].encode()).hexdigest()
                if (cached.is_file() and not cached.is_symlink() and cached.stat().st_size
                        and marker.is_file() and marker.read_text() == identity):
                    completed += cached.stat().st_size
                    if completed > MAX_TOTAL:
                        raise ValueError("Arşiv toplam boyut sınırını aşıyor.")
                    continue
                url, name, expected = ddownload.resolve(part["url"])
                if unescape(unquote(name)).casefold() != part["name"].casefold():
                    raise ValueError("Arşiv parçasının adı değişti. DLC dosyasını yeniden seçin.")
                local = download_source(app, row, url, name, expected, index, len(parts), completed, part["url"])
                completed += local.stat().st_size
                if completed > MAX_TOTAL:
                    raise ValueError("Arşiv toplam boyut sınırını aşıyor.")
            return import_archive(app, row, workspace(row["id"]) / "source.part0001.rar", target_dir)
        root = workspace(row["id"])
        marker = root / "source.sha256"
        identity = hashlib.sha256(row["url"].encode()).hexdigest()
        if marker.is_file() and marker.read_text() == identity:
            for suffix in ARCHIVES:
                cached = root / ("source" + suffix)
                if cached.is_file() and not cached.is_symlink() and cached.stat().st_size:
                    return import_archive(app, row, cached, target_dir)
        if row["source_type"] == "ddownload":
            url, name, expected = ddownload.resolve(row["url"])
        else:
            from urllib.parse import unquote, urlsplit
            url = row["url"]
            name = Path(unquote(urlsplit(url).path)).name
            expected = 0
        source = download_source(app, row, url, name, expected)
        if source.suffix.lower() in ARCHIVES:
            return import_archive(app, row, source, target_dir)
        destination = _unique_path(target_dir / f"{_safe_component(Path(name).stem)} [job{row['id']}]{source.suffix}")
        source.replace(destination)
        return [(destination, None)]
