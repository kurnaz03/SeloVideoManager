import email.message
import ipaddress
import json
import os
try:
    import fcntl
except ImportError:  # Windows development fallback; production is Debian.
    fcntl = None
import re
import signal
import socket
from collections import deque
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlsplit

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import login_required

from . import get_db
from .movies import VIDEO_EXTENSIONS, _media_root
from .tmdb import TMDBError, tmdb_request

bp = Blueprint("downloader", __name__, url_prefix="/downloader")
ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
QUALITIES = {"best", "1080", "720", "480"}


def youtube_format(quality):
    if quality == "best":
        return "bv+ba/b"
    if quality not in {"1080", "720", "480"}:
        raise ValueError("Video kalite seçimini kontrol edin.")
    return (f"bv[height={quality}][ext=mp4]+ba[ext=m4a]/"
            f"bv[height={quality}]+ba/b[height={quality}]")


def verify_youtube_quality(path, quality):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        streams = json.loads(result.stdout).get("streams", [])
        height = int(streams[0]["height"]) if streams else 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise ValueError("İndirilen videonun çözünürlüğü doğrulanamadı. FFprobe kurulumunu kontrol edin.") from None
    if height <= 0 or (quality != "best" and height != int(quality)):
        raise ValueError(f"Seçilen {quality}p kalite elde edilemedi (indirilen: {height}p). "
                         "Videonun bu kalitede mevcut olduğunu kontrol edin.")

SOURCE_TYPES = {"youtube", "direct", "hls", "ddownload", "archive", "torrent"}
TARGET_TYPES = {"movie", "series"}
_worker_thread = None
_worker_lock = threading.Lock()
_PROGRESS = re.compile(r"\[download\]\s+([0-9.]+)%")
_SPEED_ETA = re.compile(r"\bat\s+([0-9.]+\s*[KMGTP]?i?B/s)\s+ETA\s+([0-9:]+)", re.I)


def init_db(app):
    with app.app_context():
        db = get_db()
        db.execute(
            """CREATE TABLE IF NOT EXISTS download_job (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                quality TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending_confirmation',
                progress REAL NOT NULL DEFAULT 0,
                file_path TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                priority INTEGER NOT NULL DEFAULT 0,
                pause_requested INTEGER NOT NULL DEFAULT 0,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                process_pid INTEGER,
                worker_active INTEGER NOT NULL DEFAULT 0,
                speed TEXT NOT NULL DEFAULT '',
                eta_seconds INTEGER,
                downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                error_report TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(download_job)").fetchall()}
        for name, declaration in (
            ("source_type", "TEXT NOT NULL DEFAULT 'youtube'"),
            ("audio_url", "TEXT NOT NULL DEFAULT ''"),
            ("target_type", "TEXT NOT NULL DEFAULT 'movie'"),
            ("category_id", "INTEGER"),
            ("series_id", "INTEGER"),
            ("season_id", "INTEGER"),
            ("episode_number", "INTEGER"),
            ("episode_name", "TEXT NOT NULL DEFAULT ''"),
            ("tmdb_id", "INTEGER"),
            ("movie_title", "TEXT NOT NULL DEFAULT ''"),
            ("movie_overview", "TEXT NOT NULL DEFAULT ''"),
            ("movie_poster_path", "TEXT NOT NULL DEFAULT ''"),
            ("movie_release_year", "INTEGER"),
            ("priority", "INTEGER NOT NULL DEFAULT 0"),
            ("pause_requested", "INTEGER NOT NULL DEFAULT 0"),
            ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
            ("process_pid", "INTEGER"),
            ("worker_active", "INTEGER NOT NULL DEFAULT 0"),
            ("speed", "TEXT NOT NULL DEFAULT ''"),
            ("eta_seconds", "INTEGER"),
            ("downloaded_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("error_report", "TEXT NOT NULL DEFAULT ''"),
            ("worker_server_id", "INTEGER"),
            ("requested_server_id", "INTEGER"),
            ("torrent_seed_minutes", "INTEGER NOT NULL DEFAULT 0"),
            ("torrent_seeding", "INTEGER NOT NULL DEFAULT 0"),
            ("torrent_stop_requested", "INTEGER NOT NULL DEFAULT 0"),
            ("torrent_metadata", "BLOB"),
        ):
            if name not in columns:
                db.execute(f"ALTER TABLE download_job ADD COLUMN {name} {declaration}")
        db.execute("CREATE INDEX IF NOT EXISTS idx_download_job_status ON download_job(status, id)")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_job_worker ON download_job(worker_server_id, status, id)"
        )
        db.commit()


def _valid_youtube_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname in ALLOWED_HOSTS
        and parsed.username is None
        and parsed.password is None
    )


def _valid_direct_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        return False
    try:
        parsed = urlsplit(value.strip())
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and (parsed.port is None or 1 <= parsed.port <= 65535)
        )
    except ValueError:
        return False


def _validate_public_url(value):
    if not _valid_direct_url(value):
        raise ValueError("Geçerli bir HTTP veya HTTPS doğrudan video bağlantısı girin.")
    host = urlsplit(value).hostname
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(address.split("%", 1)[0]).is_global for address in addresses):
            raise ValueError("Güvenlik nedeniyle yerel veya özel ağ adreslerine indirme yapılamaz.")
    except (OSError, ValueError) as error:
        if isinstance(error, ValueError):
            raise
        raise ValueError("İndirme adresinin sunucu tarafından çözümlenemedi.") from error


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        _validate_public_url(new_url)
        return super().redirect_request(request, response, code, message, headers, new_url)


def _safe_component(value):
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(value or ""))
    value = value.strip(" .")[:120]
    return value or "Yeni"


def _target_directory(row):
    with current_app.app_context():
        db = get_db()
        target_type = row["target_type"] if row["target_type"] in TARGET_TYPES else "movie"
        root = _media_root()
        # Preserve paths for jobs created by older releases.
        if not row["category_id"]:
            return root / "YouTube Downloads"
        if target_type == "series" and row["series_id"] and row["season_id"]:
            target = db.execute(
                """SELECT c.name AS category_name, s.name AS series_name, se.name AS season_name
                   FROM series_category c
                   JOIN tv_series s ON s.category_id = c.id
                   JOIN series_season se ON se.series_id = s.id
                   WHERE c.id = ? AND s.id = ? AND se.id = ?""",
                (row["category_id"], row["series_id"], row["season_id"]),
            ).fetchone()
            if not target:
                raise ValueError("Seçilen dizi veya sezon artık mevcut değil.")
            return (
                root / "Diziler" / _safe_component(target["category_name"])
                / _safe_component(target["series_name"]) / _safe_component(target["season_name"])
            )
        table = "series_category" if target_type == "series" else "movie_category"
        category = db.execute(
            f"SELECT name FROM {table} WHERE id = ?", (row["category_id"],)
        ).fetchone()
        if not category:
            raise ValueError("Seçilen kategori artık mevcut değil.")
    section = "Diziler" if target_type == "series" else "Filmler"
    return root / section / _safe_component(category["name"])


def _unique_path(path):
    if not path.exists():
        return path
    for index in range(2, 10000):
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise OSError("Bu adda çok fazla dosya var.")


class DownloadCancelled(Exception):
    pass


def _eta_seconds(value):
    try:
        parts = [int(part) for part in value.split(":")]
    except (AttributeError, ValueError):
        return None
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return None


def _format_rate(value):
    rate = float(value or 0)
    for unit in ("B/s", "KiB/s", "MiB/s", "GiB/s", "TiB/s"):
        if rate < 1024 or unit == "TiB/s":
            return f"{rate:.1f} {unit}"
        rate /= 1024
    return ""


def _safe_report(lines):
    cleaned = []
    for line in lines:
        value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(line)).strip()
        value = re.sub(r"https?://\S+", "[URL gizlendi]", value)
        value = re.sub(
            r"(?i)\b(cookie|authorization|token|api[_-]?key)=\S+",
            r"\1=[gizlendi]", value,
        )
        if value:
            cleaned.append(value[:500])
    return "\n".join(cleaned[-30:])[:12000]


def _signal_process_group(pid, sig):
    if not pid:
        return
    if os.name != "posix" or not hasattr(os, "killpg"):
        raise OSError("Bu sistemde çalışan indirmeyi uzaktan durdurma desteklenmiyor.")
    os.killpg(int(pid), sig)


def _wait_job_control(app, job_id, process_pid=None):
    paused = False
    while True:
        with app.app_context():
            row = get_db().execute(
                "SELECT status, pause_requested, cancel_requested FROM download_job WHERE id = ?",
                (job_id,),
            ).fetchone()
        if not row or row["cancel_requested"] or row["status"] in {"cancelled", "cancelling"}:
            raise DownloadCancelled("İndirme iptal edildi.")
        if row["pause_requested"] or row["status"] == "paused":
            if process_pid and not paused:
                try:
                    _signal_process_group(process_pid, signal.SIGSTOP)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            paused = True
            time.sleep(0.3)
            continue
        if paused:
            if process_pid:
                try:
                    _signal_process_group(process_pid, signal.SIGCONT)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            _update(app, job_id, status="downloading")
        return


def _download_hls(app, row, target_dir, report_lines):
    """Remux authorized HLS video and optional separate audio with FFmpeg."""
    urls = [row["url"]]
    if row["audio_url"]:
        urls.append(row["audio_url"])
    from .hls_proxy import relay
    info = {}
    with relay(urls, _validate_public_url, _PublicRedirectHandler, info=info) as local_urls:
        return _download_hls_relayed(app, row, target_dir, report_lines, local_urls, info)


def _download_hls_relayed(app, row, target_dir, report_lines, urls, info=None):
    job_id = int(row["id"])
    destination = _unique_path(target_dir / f"HLS [job{job_id}].mp4")
    temporary = destination.with_name("." + destination.name + ".part.mp4")
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    for url in urls:
        command += ["-protocol_whitelist", "http,tcp,crypto", "-f", "hls", "-allowed_extensions", "ALL", "-i", url]
    command += ["-map", "0:v:0", "-map", "1:a:0" if len(urls) == 2 else "0:a:0?",
                "-c", "copy", "-movflags", "+faststart", "-progress", "pipe:1", str(temporary)]
    process = None
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace",
                                   start_new_session=True)
        _update(app, job_id, process_pid=process.pid)
        assert process.stdout is not None
        last_report = time.monotonic()
        last_bytes = 0
        metrics = {}
        for line in process.stdout:
            _wait_job_control(app, job_id, process.pid)
            key, _, value = line.strip().partition("=")
            if key in {"total_size", "out_time_us", "speed"}:
                metrics[key] = value
            elif key == "progress":
                now = time.monotonic()
                if now - last_report >= 1 or value == "end":
                    try:
                        size = temporary.stat().st_size
                    except OSError:
                        size = 0
                    reported = metrics.get("total_size", "")
                    if reported.isdigit():
                        size = max(size, int(reported))
                    rate = max(0, size - last_bytes) / max(now - last_report, 0.001)
                    duration = (info or {}).get("duration_seconds") or 0
                    try:
                        media_seconds = max(0, int(metrics.get("out_time_us", "0")) / 1_000_000)
                    except (ValueError, TypeError):
                        media_seconds = 0
                    percent = min(99.9, media_seconds * 100 / duration) if duration else 0
                    eta = None
                    try:
                        media_rate = float(metrics.get("speed", "").rstrip("x").strip())
                        if duration and media_rate > 0:
                            eta = max(0, int((duration - media_seconds) / media_rate))
                    except (ValueError, TypeError):
                        pass
                    _update(app, job_id, downloaded_bytes=size, speed=_format_rate(rate),
                            progress=percent, eta_seconds=eta)
                    last_report, last_bytes = now, size
            elif key not in {"frame", "fps", "bitrate", "out_time_ms", "out_time",
                             "dup_frames", "drop_frames"}:
                report_lines.append(line.rstrip())
        if process.wait() != 0 or not temporary.is_file() or not temporary.stat().st_size:
            raise RuntimeError("HLS akışı indirilemedi; bağlantıları ve FFmpeg günlüğünü kontrol edin.")
        _wait_job_control(app, job_id, process.pid)
        temporary.replace(destination)
        return destination
    finally:
        if process and process.poll() is None:
            try:
                _signal_process_group(process.pid, signal.SIGCONT)
                _signal_process_group(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except Exception:
                try:
                    _signal_process_group(process.pid, signal.SIGKILL)
                except Exception:
                    pass
        temporary.unlink(missing_ok=True)


def _download_direct(app, row, target_dir):
    url = row["url"]
    _validate_public_url(url)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PublicRedirectHandler(),
    )
    request_obj = urllib.request.Request(
        url,
        headers={"User-Agent": "SeloVideoManager/1.4.0"},
    )
    temporary = None
    try:
        with opener.open(request_obj, timeout=30) as response:
            content_type = response.headers.get_content_type().lower()
            disposition = response.headers.get("Content-Disposition", "")
            message = email.message.Message()
            message["content-disposition"] = disposition
            filename = message.get_filename() or Path(unquote(urlsplit(response.geturl()).path)).name
            filename = _safe_component(filename)
            extension = Path(filename).suffix.lower()
            type_extensions = {
                "video/mp4": ".mp4", "video/x-matroska": ".mkv",
                "video/webm": ".webm", "video/quicktime": ".mov",
                "video/x-msvideo": ".avi", "video/mp2t": ".ts",
                "video/mpeg": ".mpeg", "video/x-ms-wmv": ".wmv",
                "video/x-m4v": ".m4v",
            }
            if extension not in VIDEO_EXTENSIONS:
                extension = type_extensions.get(content_type, "")
            if extension not in VIDEO_EXTENSIONS:
                raise ValueError("Doğrudan bağlantı desteklenen bir video dosyası döndürmedi.")
            if not Path(filename).suffix or Path(filename).suffix.lower() not in VIDEO_EXTENSIONS:
                filename = f"{Path(filename).stem or 'video'}{extension}"
            destination = _unique_path(target_dir / filename)
            temporary = destination.with_name(f".{destination.name}.part-{row['id']}")
            try:
                total = int(response.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                total = 0
            downloaded = 0
            last_update = time.monotonic()
            last_bytes = 0
            with temporary.open("wb") as output:
                while True:
                    _wait_job_control(app, row["id"])
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_update >= 1:
                        elapsed = max(now - last_update, 0.001)
                        rate = (downloaded - last_bytes) / elapsed
                        _update(
                            app, row["id"],
                            progress=min(99.9, downloaded * 100 / total) if total else 0,
                            speed=_format_rate(rate),
                            eta_seconds=max(0, int((total - downloaded) / rate)) if total and rate > 0 else None,
                            downloaded_bytes=downloaded,
                        )
                        last_update = now
                        last_bytes = downloaded
            if downloaded == 0:
                raise ValueError("Sunucu boş bir dosya gönderdi.")
            if total > 0 and downloaded != total:
                raise ValueError("İndirme tamamlanmadı; sunucudan gelen dosya eksik.")
            temporary.replace(destination)
            return destination
    except DownloadCancelled:
        if temporary:
            temporary.unlink(missing_ok=True)
        raise
    except Exception:
        if temporary:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise

def _register_media_file(app, row, path):
    with app.app_context():
        root = _media_root().resolve()
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("İndirilen dosya medya klasörünün dışında.")
        relative_path = resolved.relative_to(root).as_posix()
        stat = resolved.stat()
        target_type = row["target_type"] if row["target_type"] in TARGET_TYPES else "movie"
        category_id = int(row["category_id"]) if target_type == "movie" and row["category_id"] else None
        db = get_db()
        existing = db.execute(
            "SELECT id FROM movie WHERE relative_path = ?", (relative_path,)
        ).fetchone()
        if existing:
            if target_type == "movie" and row["tmdb_id"]:
                db.execute(
                    """UPDATE movie SET title = ?, tmdb_id = ?, overview = ?, poster_path = ?,
                       release_year = ?, category_id = ?, file_size = ?, file_mtime_ns = ?,
                       container = ?, present = 1, scanned_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    (
                        row["movie_title"], row["tmdb_id"], row["movie_overview"],
                        row["movie_poster_path"], row["movie_release_year"], category_id,
                        stat.st_size, stat.st_mtime_ns, resolved.suffix.lower().lstrip("."),
                        existing["id"],
                    ),
                )
            elif target_type == "movie":
                db.execute(
                    """UPDATE movie SET category_id = ?, file_size = ?, file_mtime_ns = ?,
                       container = ?, present = 1, scanned_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    (category_id, stat.st_size, stat.st_mtime_ns, resolved.suffix.lower().lstrip("."), existing["id"]),
                )
            else:
                db.execute(
                    """UPDATE movie SET file_size = ?, file_mtime_ns = ?, container = ?,
                       present = 1, scanned_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    (stat.st_size, stat.st_mtime_ns, resolved.suffix.lower().lstrip("."), existing["id"]),
                )
        else:
            title = row["movie_title"] if target_type == "movie" else ""
            title = title or resolved.stem.replace("_", " ").replace(".", " ").replace("-", " ").strip()
            db.execute(
                """INSERT INTO movie
                   (title, relative_path, category_id, tmdb_id, overview, poster_path, release_year,
                    file_size, container, file_mtime_ns, present)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
                (
                    title or resolved.name, relative_path, category_id,
                    row["tmdb_id"] if target_type == "movie" else None,
                    row["movie_overview"] if target_type == "movie" else "",
                    row["movie_poster_path"] if target_type == "movie" else "",
                    row["movie_release_year"] if target_type == "movie" else None,
                    stat.st_size, resolved.suffix.lower().lstrip("."), stat.st_mtime_ns,
                ),
            )
        db.commit()


def _register_series_episode(app, row, path):
    if row["target_type"] != "series" or not row["series_id"] or not row["season_id"]:
        return
    with app.app_context():
        db = get_db()
        target = db.execute(
            """SELECT se.id, s.id AS series_id
               FROM series_season se
               JOIN tv_series s ON s.id = se.series_id
               WHERE s.id = ? AND s.category_id = ? AND se.id = ?""",
            (row["series_id"], row["category_id"], row["season_id"]),
        ).fetchone()
        if not target:
            raise ValueError("Seçilen dizi veya sezon artık mevcut değil.")

        root = _media_root().resolve()
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("İndirilen bölüm dosyası medya klasörünün dışında.")
        relative_path = resolved.relative_to(root).as_posix()
        stat = resolved.stat()
        technical = {}
        try:
            from .series import _probe_episode_file
            technical = _probe_episode_file(resolved)
        except Exception as error:
            app.logger.warning(
                "Could not read technical metadata for downloaded episode %s: %s",
                resolved, error,
            )

        existing = db.execute(
            "SELECT relative_path FROM series_episode WHERE season_id = ? AND episode_number = ?",
            (row["season_id"], row["episode_number"]),
        ).fetchone()
        if existing:
            if existing["relative_path"] == relative_path:
                return
            raise ValueError(f"Bölüm {row['episode_number']} seçilen sezonda zaten kayıtlı.")
        db.execute(
            """INSERT INTO series_episode
               (series_id, season_id, episode_number, name, relative_path, file_size,
                duration_seconds, width, height, video_bitrate, audio_bitrate,
                video_codec, audio_codec, container)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row["series_id"], row["season_id"], row["episode_number"],
                row["episode_name"] or f"Bölüm {row['episode_number']}",
                relative_path, stat.st_size, technical.get("duration_seconds"),
                technical.get("width"), technical.get("height"),
                technical.get("video_bitrate"), technical.get("audio_bitrate"),
                technical.get("video_codec") or "", technical.get("audio_codec") or "",
                resolved.suffix.lower().lstrip("."),
            ),
        )
        db.commit()


def _update(app, job_id, **values):
    allowed = {
        "status", "progress", "file_path", "error", "priority", "pause_requested",
        "cancel_requested", "process_pid", "worker_active", "speed", "eta_seconds",
        "downloaded_bytes", "error_report", "torrent_seeding", "torrent_stop_requested",
    }
    values = {key: value for key, value in values.items() if key in allowed}
    if not values:
        return
    assignments = ", ".join(f"{key} = ?" for key in values)
    with app.app_context():
        db = get_db()
        db.execute(
            f"UPDATE download_job SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (*values.values(), job_id),
        )
        db.commit()

def youtube_runtime_args(app):
    args = ["--remote-components", "ejs:github"]
    deno = Path(app.root_path).resolve().parent / ".local" / "bin" / "deno"
    if deno.is_file() and os.access(deno, os.X_OK):
        args += ["--js-runtimes", f"deno:{deno}"]
    from . import youtube_pot
    if youtube_pot.installed(youtube_pot.directory(app)) and youtube_pot.ping():
        # Ask yt-dlp to use the provider-supported mweb client as well.
        args += ["--extractor-args", "youtube:player_client=default,mweb",
                 "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"]
    return args


def youtube_format_diagnostic(app, url, cookie_file, log_text):
    """Read format metadata only. Never persist signed media URLs or tokens."""
    from . import youtube_pot
    args = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--skip-download",
            "--dump-single-json", "--ignore-no-formats-error", "--no-warnings"]
    args += youtube_runtime_args(app)
    if cookie_file:
        args += ["--cookies", str(cookie_file)]
    args.append(url)
    heights = []
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", errors="replace", timeout=45)
        if result.returncode == 0:
            data = json.loads(result.stdout)
            heights = sorted({int(f["height"]) for f in data.get("formats", [])
                              if isinstance(f.get("height"), (int, float))
                              and f["height"] > 0 and f.get("vcodec") not in (None, "none")},
                             reverse=True)[:12]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        pass
    parts = ["Seçilen YouTube formatı mevcut değil."]
    if heights:
        parts.append("Görünen video kaliteleri: " + ", ".join(f"{h}p" for h in heights) + ".")
    else:
        parts.append("YouTube kullanılabilir video formatı döndürmedi.")
    if "403" in log_text:
        parts.append("YouTube API isteği 403 döndürdü.")
    if not youtube_pot.ping():
        parts.append("Ayarlar > YouTube Oturumu bölümünde PO Token sağlayıcısının çalıştığını kontrol edin.")
    parts.append("Daha düşük kaliteyi seçebilir veya oturum çerezlerini kontrol edebilirsiniz.")
    return " ".join(parts)


def _run_job(app, row):
    job_id = int(row["id"])
    quality = row["quality"]
    cookie_file = None
    destination = None
    report_lines = deque(maxlen=30)
    process = None
    try:
        with app.app_context():
            database_dir = Path(app.config["DATABASE_PATH"]).resolve().parent
            target_dir = _target_directory(row)
        target_dir.mkdir(parents=True, exist_ok=True)
        _wait_job_control(app, job_id)
        _update(
            app, job_id, progress=0, error_report="", speed="", eta_seconds=None,
            downloaded_bytes=0,
        )

        existing_files = [
            candidate for candidate in target_dir.iterdir()
            if candidate.is_file() and not candidate.name.startswith(".")
            and re.search(rf"\[job{job_id}\](?: \(\d+\))?\.[^.]+$", candidate.name)
            and candidate.stat().st_size > 0
            and ".part" not in candidate.name
            and not candidate.name.endswith(".ytdl")
        ]
        if row["source_type"] == "youtube":
            valid_files = []
            for candidate in existing_files:
                try:
                    verify_youtube_quality(candidate, quality)
                    valid_files.append(candidate)
                except ValueError:
                    pass
            existing_files = valid_files
        outputs = None
        if row["source_type"] in {"ddownload", "archive"}:
            from . import download_archive
            with app.app_context():
                outputs = download_archive.run(app, row, target_dir)
            destination = outputs[0][0]
        elif row["source_type"] == "torrent":
            from . import download_torrent
            outputs = download_torrent.run(app, row, target_dir)
            destination = outputs[0][0]
        elif len(existing_files) == 1:
            # A prior download may have completed before catalog registration failed.
            destination = existing_files[0]
        elif row["source_type"] == "hls":
            destination = _download_hls(app, row, target_dir, report_lines)
        elif row["source_type"] == "direct":
            destination = _download_direct(app, row, target_dir)
        else:
            quality_tag = "best" if quality == "best" else f"{quality}p"
            output_template = str(target_dir / f"%(title).180B [%(id)s] [{quality_tag}] [job{job_id}].%(ext)s")
            format_value = youtube_format(quality)
            command = [
                sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline",
                "--progress", "--format", format_value,
                "--format-sort", "res,fps,codec:avc:m4a", "--merge-output-format", "mp4",
                "--output", output_template, "--print", "after_move:filepath",
                row["url"],
            ]
            command[-1:-1] = youtube_runtime_args(app)
            from .youtube_session import get_saved_cookie_text

            with app.app_context():
                cookies = get_saved_cookie_text()
            if cookies:
                import tempfile
                handle = tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix="selo-youtube-", suffix=".txt",
                    dir=database_dir, delete=False,
                )
                cookie_file = Path(handle.name)
                try:
                    os.chmod(cookie_file, 0o600)
                except OSError:
                    pass
                with handle:
                    handle.write(cookies)
                command[4:4] = ["--cookies", str(cookie_file)]

            original_command = list(command)
            # Retry only extraction/format failures, never downgrade the selected resolution.
            # A fresh cookie file prevents yt-dlp from carrying changes between attempts.
            attempts = [("default,mweb", bool(cookie_file)),
                        ("web_creator,mweb,default", bool(cookie_file))]
            if cookie_file:
                attempts.append(("mweb,default", False))
            for attempt_index, (clients, use_cookies) in enumerate(attempts):
                command = list(original_command)
                client_arg_found = False
                for idx in range(len(command) - 1):
                    if command[idx] == "--extractor-args" and command[idx + 1].startswith("youtube:player_client="):
                        command[idx + 1] = "youtube:player_client=" + clients
                        client_arg_found = True
                if not client_arg_found:
                    command[-1:-1] = ["--extractor-args", "youtube:player_client=" + clients]
                if cookie_file:
                    cookie_index = command.index("--cookies")
                    if use_cookies:
                        cookie_file.write_text(cookies, encoding="utf-8")
                    else:
                        del command[cookie_index:cookie_index + 2]
                if attempt_index:
                    report_lines.append(f"YouTube alternatif istemci denemesi {attempt_index + 1}.")
                attempt_lines = deque(maxlen=30)
                result_path = ""
                last_progress_save = 0.0
                process = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    cwd=target_dir, start_new_session=True,
                )
                _update(app, job_id, process_pid=process.pid)
                assert process.stdout is not None
                for line in process.stdout:
                    _wait_job_control(app, job_id, process.pid)
                    report_lines.append(line.rstrip())
                    attempt_lines.append(line.rstrip())
                    match = _PROGRESS.search(line)
                    now = time.monotonic()
                    if match:
                        progress = min(99.9, max(0, float(match.group(1))))
                        values = {"progress": progress}
                        speed_eta = _SPEED_ETA.search(line)
                        if speed_eta:
                            values["speed"] = speed_eta.group(1).strip()
                            values["eta_seconds"] = _eta_seconds(speed_eta.group(2))
                        if now - last_progress_save >= 1 or speed_eta:
                            _update(app, job_id, **values)
                            last_progress_save = now
                    elif line.strip():
                        candidate = line.strip()
                        if candidate.startswith(str(target_dir) + os.sep):
                            result_path = candidate
                code = process.wait()
                _wait_job_control(app, job_id, process.pid)
                attempt_log = "\n".join(attempt_lines).lower()
                if code == 0 and result_path and Path(result_path).is_file():
                    break
                if not ("requested format is not available" in attempt_log or
                        ("403" in attempt_log and "api page" in attempt_log)):
                    break
            if code != 0 or not result_path or not Path(result_path).is_file():
                log_text = attempt_log
                if "provided youtube account cookies are no longer valid" in log_text or "sign in to confirm" in log_text:
                    raise ValueError(
                        "YouTube oturumu reddedildi. Ayarlar > YouTube Oturumu bölümünde yeniden giriş yapıp "
                        "Çerezleri şimdi aktar düğmesine bir kez basın."
                    )
                if "no supported javascript runtime" in log_text:
                    raise ValueError("Deno çalışma zamanı bulunamadı. Paneli güncelleyip tekrar deneyin.")
                if "requested format is not available" in log_text:
                    raise ValueError(youtube_format_diagnostic(app, row["url"], cookie_file, log_text))
                raise RuntimeError("YouTube videosu indirilemedi. Hata raporunu inceleyin.")
            destination = Path(result_path)

        if row["source_type"] == "youtube":
            verify_youtube_quality(destination, quality)

        if outputs:
            for path, number in outputs:
                item = dict(row)
                if number is not None:
                    item["episode_number"] = number
                    item["episode_name"] = ""
                _register_media_file(app, item, path)
                _register_series_episode(app, item, path)
            if row["source_type"] in {"ddownload", "archive"}:
                from . import download_archive
                with app.app_context():
                    download_archive.cleanup(job_id)
        else:
            _register_media_file(app, row, destination)
            _register_series_episode(app, row, destination)
        _update(
            app, job_id, status="completed", progress=100, file_path=str(destination),
            error="", process_pid=None, worker_active=0, speed="", eta_seconds=0,
        )
    except DownloadCancelled:
        if process and process.poll() is None:
            try:
                _signal_process_group(process.pid, signal.SIGCONT)
                _signal_process_group(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except Exception:
                try:
                    _signal_process_group(process.pid, signal.SIGKILL)
                except Exception:
                    pass
        if "target_dir" in locals():
            for path in target_dir.glob(f"* [job{job_id}].*"):
                if path.is_file() and (path.name.endswith(".part") or ".part-" in path.name or ".ytdl" in path.name):
                    path.unlink(missing_ok=True)
        report_lines.append("İndirme kullanıcı tarafından iptal edildi.")
        _update(
            app, job_id, status="cancelled", error="İndirme iptal edildi.",
            error_report=_safe_report(report_lines), process_pid=None, worker_active=0,
            pause_requested=0, cancel_requested=0, speed="", eta_seconds=None,
        )
    except Exception as error:
        app.logger.exception("Download job %s failed.", job_id)
        message = str(error) if isinstance(error, ValueError) else "İndirme başarısız oldu. Bağlantıyı ve sunucu günlüklerini kontrol edin."
        report_lines.append(f"Hata: {type(error).__name__}: {error}")
        _update(
            app, job_id, status="failed", error=message[:300],
            error_report=_safe_report(report_lines), process_pid=None, worker_active=0,
            pause_requested=0, cancel_requested=0, speed="", eta_seconds=None,
        )
    finally:
        if process and process.poll() is None:
            try:
                _signal_process_group(process.pid, signal.SIGCONT)
                _signal_process_group(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except Exception:
                pass
        _update(app, job_id, process_pid=None)
        if cookie_file:
            try:
                cookie_file.unlink(missing_ok=True)
            except OSError:
                pass


def _remote_download_allowed(source_type):
    if source_type not in {"youtube", "direct", "torrent"}:
        return False
    if source_type == "youtube":
        try:
            from . import youtube_pot
            if youtube_pot.installed(youtube_pot.directory(current_app)):
                return False
            from .youtube_session import get_saved_cookie_text
            if get_saved_cookie_text():
                return False
        except Exception:
            return False
    return True


def _available_download_servers(db):
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 45))
    return db.execute(
        """SELECT id, name, last_version FROM balance_server WHERE agent_enabled = 1
           AND agent_token_hash != '' AND last_status = 'online' AND last_seen_at >= ?
           ORDER BY name COLLATE NOCASE""", (cutoff,)
    ).fetchall()


def _requested_worker(db, source_type, requested):
    if requested == -1:
        return None
    if requested is None:
        return _choose_worker_server(db, source_type)
    if not _remote_download_allowed(source_type):
        raise ValueError("Bu kaynak yalnız ana sunucuda indirilebilir.")
    if requested not in {row["id"] for row in _available_download_servers(db)}:
        raise ValueError("Seçilen denge sunucusu çevrimdışı veya ajanı hazır değil.")
    if source_type == "torrent":
        agent = db.execute("SELECT last_version FROM balance_server WHERE id=?", (requested,)).fetchone()
        if not agent or not str(agent["last_version"] or "").isdigit() or int(agent["last_version"]) < 26:
            raise ValueError("Torrent için denge ajanını sürüm 26 veya sonrasına güncelleyin.")
    return requested


def _choose_worker_server(db, source_type):
    # Saved YouTube cookies remain on the main server; remote agents never receive them.
    if source_type in {"hls", "ddownload", "archive"}:
        return None
    if source_type == "youtube":
        try:
            from . import youtube_pot
            if youtube_pot.installed(youtube_pot.directory(current_app)):
                # The local provider and saved cookies must stay on the panel host.
                return None
            from .youtube_session import get_saved_cookie_text
            if get_saved_cookie_text():
                return None
        except Exception:
            return None

    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 45))
    remote_rows = db.execute(
        """SELECT id, last_version FROM balance_server
           WHERE agent_enabled = 1 AND agent_token_hash != ''
             AND last_status = 'online' AND last_seen_at >= ?
           ORDER BY id""",
        (cutoff,),
    ).fetchall()
    candidates = [None] + [int(row["id"]) for row in remote_rows
                            if source_type != "torrent" or
                            (str(row["last_version"] or "").isdigit() and int(row["last_version"]) >= 26)]
    if len(candidates) == 1:
        return None

    counts = {candidate: 0 for candidate in candidates}
    for row in db.execute(
        """SELECT worker_server_id, COUNT(*) AS amount FROM download_job
           WHERE status IN ('queued', 'downloading', 'paused', 'cancelling')
           GROUP BY worker_server_id"""
    ).fetchall():
        candidate = row["worker_server_id"]
        if candidate in counts:
            counts[candidate] = row["amount"]

    cursor_row = db.execute(
        "SELECT value FROM app_setting WHERE key = 'balance_dispatch_cursor'"
    ).fetchone()
    try:
        cursor = int(cursor_row["value"]) % len(candidates) if cursor_row else 0
    except (TypeError, ValueError):
        cursor = 0
    rotated = candidates[cursor:] + candidates[:cursor]
    selected = min(rotated, key=lambda candidate: counts[candidate])
    next_cursor = (candidates.index(selected) + 1) % len(candidates)
    db.execute(
        """INSERT INTO app_setting (key, value, updated_at)
           VALUES ('balance_dispatch_cursor', ?, CURRENT_TIMESTAMP)
           ON CONFLICT(key) DO UPDATE SET
             value = excluded.value, updated_at = CURRENT_TIMESTAMP""",
        (str(next_cursor),),
    )
    return selected


def ensure_worker(app):
    global _worker_thread
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return

        def worker():
            lock_path = Path(app.config["DATABASE_PATH"]).resolve().parent / "download-worker.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+") as lock_file:
                if fcntl is not None:
                    while True:
                        try:
                            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            time.sleep(3)
                with app.app_context():
                    db = get_db()
                    db.execute(
                        """UPDATE download_job SET status = 'failed',
                           error = 'Panel yeniden başlatıldı; indirme tekrar kuyruğa alınabilir.',
                           error_report = 'İndirme işlemi panel yeniden başlatıldığı için kesildi.',
                           process_pid = NULL, worker_active = 0, pause_requested = 0, cancel_requested = 0,
                           updated_at = CURRENT_TIMESTAMP
                           WHERE status IN ('downloading', 'paused', 'cancelling')
                             AND worker_server_id IS NULL"""
                    )
                    db.commit()
                while True:
                    try:
                        with app.app_context():
                            db = get_db()
                            cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 45))
                            db.execute(
                                """UPDATE download_job SET status = 'failed', worker_active = 0,
                                   process_pid = NULL, error = 'Seçilen denge sunucusu çevrimdışı.',
                                   updated_at = CURRENT_TIMESTAMP
                                   WHERE requested_server_id > 0 AND status IN ('queued', 'downloading')
                                     AND worker_server_id NOT IN (
                                       SELECT id FROM balance_server WHERE agent_enabled = 1
                                       AND last_status = 'online' AND last_seen_at >= ?
                                     )""", (cutoff,)
                            )
                            db.commit()
                            stale_rows = db.execute(
                                """SELECT * FROM download_job
                                   WHERE worker_server_id IS NOT NULL
                                     AND status IN ('queued', 'downloading')
                                     AND worker_server_id NOT IN (
                                       SELECT id FROM balance_server WHERE agent_enabled = 1
                                         AND last_status = 'online' AND last_seen_at >= ?
                                     )""",
                                (cutoff,),
                            ).fetchall()
                            for stale_job in stale_rows:
                                if stale_job["status"] == "downloading":
                                    try:
                                        partial = _target_directory(stale_job) / f".selo-balance-{stale_job['id']}.part"
                                        partial.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                            db.execute(
                                """UPDATE download_job SET status = 'queued', worker_server_id = NULL,
                                   worker_active = 0, process_pid = NULL,
                                   error = 'Denge sunucusu bağlantısı koptu; ana sunucu işi devralıyor.',
                                   updated_at = CURRENT_TIMESTAMP
                                   WHERE worker_server_id IS NOT NULL
                                     AND status IN ('queued', 'downloading')
                                     AND worker_server_id NOT IN (
                                       SELECT id FROM balance_server WHERE agent_enabled = 1
                                         AND last_status = 'online' AND last_seen_at >= ?
                                     )""",
                                (cutoff,),
                            )
                            db.commit()
                            row = db.execute(
                                """SELECT * FROM download_job WHERE status = 'queued'
                                   AND worker_server_id IS NULL
                                   ORDER BY priority DESC, id LIMIT 1"""
                            ).fetchone()
                        if row is None:
                            time.sleep(2)
                            continue
                        with app.app_context():
                            db = get_db()
                            changed = db.execute(
                                """UPDATE download_job SET status = 'downloading', priority = 0, worker_active = 1,
                                   updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'queued'
                                     AND worker_server_id IS NULL""",
                                (row["id"],),
                            ).rowcount
                            db.commit()
                        if changed:
                            _run_job(app, row)
                    except Exception:
                        app.logger.exception("Downloader worker encountered an error.")
                        time.sleep(3)

        _worker_thread = threading.Thread(target=worker, name="selo-download-worker", daemon=True)
        _worker_thread.start()

@bp.get("/")
@login_required
def page():
    ensure_worker(current_app._get_current_object())
    db = get_db()
    movie_categories = db.execute(
        "SELECT id, name FROM movie_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    series_categories = db.execute(
        "SELECT id, name FROM series_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    return render_template(
        "downloader.html",
        movie_categories=movie_categories,
        series_categories=series_categories,
        download_servers=_available_download_servers(db),
    )


@bp.get("/movie-suggestions")
@login_required
def movie_suggestions():
    query = request.args.get("q", "").strip()[:100]
    if len(query) < 2:
        return jsonify(suggestions=[])
    try:
        payload = tmdb_request(
            "search/movie",
            {"query": query, "language": "tr-TR", "include_adult": "false"},
        )
    except TMDBError as error:
        return jsonify(error=str(error)), 400

    suggestions = []
    for item in payload.get("results", [])[:8]:
        release_date = item.get("release_date") or ""
        poster_path = item.get("poster_path") or ""
        suggestions.append({
            "tmdb_id": item.get("id"),
            "title": item.get("title") or item.get("original_title") or "",
            "original_title": item.get("original_title") or "",
            "release_year": release_date[:4] if len(release_date) >= 4 else "",
            "overview": item.get("overview") or "",
            "poster_path": poster_path,
            "poster_url": f"https://image.tmdb.org/t/p/w185{poster_path}" if poster_path else "",
        })
    return jsonify(suggestions=suggestions)


@bp.get("/series-options")
@login_required
def series_options():
    try:
        category_id = int(request.args.get("category_id", ""))
    except (TypeError, ValueError):
        return jsonify(error="Dizi kategorisini seçin."), 400
    db = get_db()
    if not db.execute("SELECT 1 FROM series_category WHERE id = ?", (category_id,)).fetchone():
        return jsonify(error="Dizi kategorisi bulunamadı."), 404

    raw_series_id = request.args.get("series_id")
    if raw_series_id is None:
        rows = db.execute(
            "SELECT id, name FROM tv_series WHERE category_id = ? ORDER BY name COLLATE NOCASE",
            (category_id,),
        ).fetchall()
        return jsonify(series=[{"id": row["id"], "name": row["name"]} for row in rows])

    try:
        series_id = int(raw_series_id)
    except (TypeError, ValueError):
        return jsonify(error="Dizi seçimi geçersiz."), 400
    if not db.execute(
        "SELECT 1 FROM tv_series WHERE id = ? AND category_id = ?", (series_id, category_id)
    ).fetchone():
        return jsonify(error="Seçilen dizi bu kategoriye ait değil."), 404
    rows = db.execute(
        """SELECT se.id, se.name, se.season_number,
                  COALESCE(MAX(ep.episode_number), 0) + 1 AS next_episode_number
           FROM series_season se
           LEFT JOIN series_episode ep ON ep.season_id = se.id
           WHERE se.series_id = ?
           GROUP BY se.id
           ORDER BY se.season_number""",
        (series_id,),
    ).fetchall()
    return jsonify(seasons=[{
        "id": row["id"], "name": row["name"], "season_number": row["season_number"],
        "next_episode_number": row["next_episode_number"],
    } for row in rows])


@bp.post("/jobs")
@login_required
def create_job():
    torrent_upload = None
    if request.mimetype == "multipart/form-data":
        if not request.content_length or request.content_length > 9 * 1024 * 1024:
            return jsonify(error="Torrent yüklemesi 8 MB sınırını aşıyor."), 413
        try:
            data = json.loads(request.form.get("payload", ""))
        except (ValueError, TypeError):
            return jsonify(error="Geçersiz istek."), 400
        torrent_upload = request.files.get("torrent_file")
        if not torrent_upload or not isinstance(data, dict) or data.get("source_type") != "torrent":
            return jsonify(error="Geçerli bir torrent dosyası seçin."), 400
    else:
        data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Geçersiz istek."), 400
    playlist_item = None
    if data.get("playlist_item_id") is not None:
        from .m3u_playlist import selected_item
        try:
            playlist_item = selected_item(int(data["playlist_item_id"]))
        except (ValueError, TypeError):
            return jsonify(error="M3U içeriği geçersiz."), 400
        if not playlist_item:
            return jsonify(error="M3U içeriği değişti. Listeden yeniden seçin."), 409
        data = dict(data)
        data["url"] = playlist_item["url"]
        data["source_type"] = "hls" if urlsplit(playlist_item["url"]).path.lower().endswith(".m3u8") else "direct"
        data["audio_url"] = ""
    raw_url = data.get("url", "")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    source_type = data.get("source_type", "youtube")
    if not isinstance(source_type, str):
        return jsonify(error="İndirme kaynağı geçersiz."), 400
    target_type = data.get("target_type", "movie")
    quality = data.get("quality", "best")
    from . import ddownload
    dlc_parts = None
    if data.get("dlc_selection"):
        from . import download_dlc
        try:
            dlc_parts = download_dlc.selection(data["dlc_selection"])
        except ValueError as error:
            return jsonify(error=str(error)), 400
        url = dlc_parts[0]["url"]
        source_type = "ddownload"
    try:
        dd_code = ddownload.identify(url) if source_type in {"direct", "ddownload"} else None
        url_suffix = Path(urlsplit(url).path).suffix.lower() if source_type == "direct" else ""
    except ValueError as error:
        return jsonify(error=str(error)), 400
    if source_type == "direct" and dd_code:
        source_type = "ddownload"
    elif source_type == "direct" and url_suffix in {".zip", ".rar"}:
        source_type = "archive"
    password = data.get("archive_password", "")
    if not isinstance(password, str) or len(password) > 256 or any(ord(c) in (0, 10, 13) for c in password):
        return jsonify(error="Arşiv şifresi geçersiz."), 400
    try:
        category_id = int(data.get("category_id"))
    except (TypeError, ValueError):
        return jsonify(error="Önce hedef kategoriyi seçin."), 400

    if (
        not isinstance(source_type, str) or source_type not in SOURCE_TYPES
        or not isinstance(target_type, str) or target_type not in TARGET_TYPES
    ):
        return jsonify(error="İndirme kaynağını ve hedef türünü kontrol edin."), 400
    if not isinstance(quality, str) or quality not in QUALITIES:
        return jsonify(error="Video kalite seçimini kontrol edin."), 400
    seed_minutes = 0
    torrent_metadata = None
    if source_type == "torrent":
        from . import download_torrent
        try:
            if torrent_upload:
                torrent_metadata = download_torrent.read_upload(torrent_upload)
                from werkzeug.utils import secure_filename
                url = "torrent-upload:" + (secure_filename(torrent_upload.filename or "") or "upload.torrent")[:180]
            else:
                download_torrent.validate(url)
            seed_minutes = int(data.get("torrent_seed_minutes", 0))
            if not 0 <= seed_minutes <= 1440:
                raise ValueError("Paylaşım süresi 0 ile 1440 dakika arasında olmalıdır.")
        except (TypeError, ValueError) as error:
            return jsonify(error=str(error)), 400
    if source_type == "youtube" and not _valid_youtube_url(url):
        return jsonify(error="Geçerli bir YouTube video bağlantısı girin."), 400
    if source_type in {"direct", "archive"} and not _valid_direct_url(url):
        return jsonify(error="Geçerli bir HTTP veya HTTPS doğrudan video bağlantısı girin."), 400
    if source_type == "ddownload" and not dd_code:
        return jsonify(error="Ddownload dosya paylaşım bağlantısını girin."), 400
    if source_type == "archive" and Path(urlsplit(url).path).suffix.lower() not in {".zip", ".rar"}:
        return jsonify(error="RAR veya ZIP bağlantısı girin."), 400

    audio_url = data.get("audio_url", "")
    audio_url = audio_url.strip() if isinstance(audio_url, str) else ""
    if source_type == "hls":
        try:
            _validate_public_url(url)
            if audio_url:
                _validate_public_url(audio_url)
        except ValueError as error:
            return jsonify(error=str(error)), 400
    else:
        audio_url = ""

    table = "series_category" if target_type == "series" else "movie_category"
    db = get_db()
    if not db.execute(f"SELECT 1 FROM {table} WHERE id = ?", (category_id,)).fetchone():
        return jsonify(error="Seçilen kategori bulunamadı."), 400

    series_id = season_id = episode_number = tmdb_id = movie_release_year = None
    episode_name = movie_title = movie_overview = movie_poster_path = ""
    if target_type == "movie":
        manual_title = data.get("movie_title", "")
        manual_title = manual_title.strip() if isinstance(manual_title, str) else ""
        if len(manual_title) > 250:
            return jsonify(error="Film adı en fazla 250 karakter olabilir."), 400
        if playlist_item and not data.get("tmdb_id"):
            movie_title = manual_title or playlist_item["name"][:250]
        elif data.get("tmdb_id"):
            try:
                tmdb_id = int(data["tmdb_id"])
                if tmdb_id <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return jsonify(error="TMDB film numarası geçersiz."), 400
            try:
                details = tmdb_request(f"movie/{tmdb_id}", {"language": "tr-TR"})
            except TMDBError as error:
                if not manual_title:
                    return jsonify(error=str(error)), 400
                details = {}
            movie_title = (details.get("title") or details.get("original_title") or manual_title).strip()
            if not details.get("id") or not (details.get("title") or details.get("original_title")):
                tmdb_id = None
            release_date = details.get("release_date") or ""
            if len(release_date) >= 4 and release_date[:4].isdigit():
                movie_release_year = int(release_date[:4])
            movie_overview = (details.get("overview") or "")[:4000]
            movie_poster_path = (details.get("poster_path") or "")[:255]
        else:
            movie_title = manual_title
        if not movie_title:
            return jsonify(error="Film adını yazın."), 400
    if target_type == "series":
        manual_series = data.get("manual_series")
        if isinstance(manual_series, dict):
            name = manual_series.get("name", "")
            name = name.strip() if isinstance(name, str) else ""
            try:
                season_number = int(manual_series.get("season_number"))
            except (TypeError, ValueError):
                return jsonify(error="Geçerli bir sezon numarası girin."), 400
            if not name or len(name) > 250 or not 0 <= season_number <= 999:
                return jsonify(error="Dizi adı ve 0–999 arasında sezon numarası girin."), 400
            # The legacy schema requires a unique non-null TMDB ID.
            # Negative IDs identify local records and are never sent to TMDB.
            db.execute("BEGIN IMMEDIATE")
            show = db.execute(
                "SELECT id FROM tv_series WHERE category_id = ? AND name = ? COLLATE NOCASE",
                (category_id, name),
            ).fetchone()
            if show:
                series_id = show["id"]
            else:
                local_id = db.execute(
                    "SELECT MIN(COALESCE(MIN(tmdb_id), 0), 0) - 1 FROM tv_series"
                ).fetchone()[0]
                series_id = db.execute(
                    "INSERT INTO tv_series (category_id, tmdb_id, name) VALUES (?, ?, ?)",
                    (category_id, local_id, name),
                ).lastrowid
            db.execute(
                """INSERT OR IGNORE INTO series_season (series_id, season_number, name)
                   VALUES (?, ?, ?)""",
                (series_id, season_number, f"Sezon {season_number}"),
            )
            season_id = db.execute(
                "SELECT id FROM series_season WHERE series_id = ? AND season_number = ?",
                (series_id, season_number),
            ).fetchone()["id"]
        else:
            try:
                series_id = int(data.get("series_id"))
                season_id = int(data.get("season_id"))
            except (TypeError, ValueError):
                return jsonify(error="Dizi ve sezon seçin veya elle ekleyin."), 400
        try:
            episode_number = int(data.get("episode_number"))
        except (TypeError, ValueError):
            return jsonify(error="Bölüm numarasını girin."), 400
        episode_name = data.get("episode_name", "")
        episode_name = episode_name.strip() if isinstance(episode_name, str) else ""
        if episode_number < 1 or episode_number > 10000:
            return jsonify(error="Bölüm numarası 1 ile 10000 arasında olmalıdır."), 400
        if not episode_name:
            episode_name = f"Bölüm {episode_number:02d}"
        if len(episode_name) > 250:
            return jsonify(error="Bölüm adı en fazla 250 karakter olabilir."), 400
        if not db.execute(
            """SELECT 1 FROM tv_series s JOIN series_season se ON se.series_id = s.id
               WHERE s.id = ? AND s.category_id = ? AND se.id = ?""",
            (series_id, category_id, season_id),
        ).fetchone():
            return jsonify(error="Seçilen dizi veya sezon bu kategoriye ait değil."), 400
        duplicate = db.execute(
            "SELECT 1 FROM series_episode WHERE season_id = ? AND episode_number = ?",
            (season_id, episode_number),
        ).fetchone()
        queued_duplicate = db.execute(
            """SELECT 1 FROM download_job
               WHERE season_id = ? AND episode_number = ? AND status IN ('pending_confirmation', 'queued', 'downloading', 'paused', 'cancelling')""",
            (season_id, episode_number),
        ).fetchone()
        if duplicate or queued_duplicate:
            return jsonify(error="Bu bölüm numarası bu sezonda zaten kayıtlı veya kuyrukta."), 409

    count = db.execute(
        "SELECT COUNT(*) FROM download_job WHERE status IN ('pending_confirmation', 'queued', 'downloading', 'paused', 'cancelling')"
    ).fetchone()[0]
    if count >= 50:
        return jsonify(error="İndirme kuyruğu dolu. Önce mevcut indirmelerin tamamlanmasını bekleyin."), 429
    selection = data.get("requested_server_id")
    try:
        requested = None if selection in (None, "", "auto") else -1 if selection == "main" else int(selection)
        if requested is not None and requested != -1 and requested <= 0:
            raise ValueError("Geçersiz sunucu seçimi.")
        worker_server_id = _requested_worker(db, source_type, requested)
    except (TypeError, ValueError) as error:
        return jsonify(error=str(error) or "Geçersiz sunucu seçimi."), 400
    cursor = db.execute(
        """INSERT INTO download_job
           (url, quality, source_type, target_type, category_id, series_id, season_id,
            episode_number, episode_name, tmdb_id, movie_title, movie_overview,
            movie_poster_path, movie_release_year, status, worker_server_id, audio_url, requested_server_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (url, quality, source_type, target_type, category_id, series_id, season_id,
         episode_number, episode_name, tmdb_id, movie_title, movie_overview,
         movie_poster_path, movie_release_year, "pending_confirmation", worker_server_id, audio_url, requested),
    )
    if source_type == "torrent":
        db.execute("UPDATE download_job SET torrent_seed_minutes=?, torrent_metadata=? WHERE id=?",
                   (seed_minutes, torrent_metadata, cursor.lastrowid))
    db.commit()
    if dlc_parts:
        from . import download_dlc
        download_dlc.save_parts(cursor.lastrowid, dlc_parts)
    if password and source_type in {"ddownload", "archive"}:
        ddownload.save_secret(f"archive_password_{cursor.lastrowid}", password)
    ensure_worker(current_app._get_current_object())
    return jsonify(ok=True, id=cursor.lastrowid), 202


@bp.post("/dlc-preview")
@login_required
def dlc_preview():
    from . import download_dlc
    upload = request.files.get("dlc_file")
    container_url = (request.form.get("container_url") or "").strip()
    has_file = bool(upload and upload.filename)
    if request.form.get("dlc_consent") != "1":
        return jsonify(error="Bağlantıların ilgili servislere gönderilmesi için onay gerekli."), 400
    if has_file == bool(container_url):
        return jsonify(error="Bir .dlc dosyası veya Hide.cx bağlantısı girin."), 400
    if has_file and not upload.filename.lower().endswith(".dlc"):
        return jsonify(error="Bir .dlc dosyası seçin."), 400
    try:
        groups = (download_dlc.resolve(upload.read(download_dlc.MAX_BYTES + 1)) if has_file
                  else download_dlc.public_container(container_url))
        signer = download_dlc.signer()
        return jsonify(groups=[{
            "title": group["title"], "url": group["parts"][0]["url"],
            "count": len(group["parts"]), "error": group.get("error", ""),
            "selection": signer.dumps(group["parts"]) if not group.get("error") else "",
        } for group in groups])
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.route("/ddownload-account", methods=["POST"])
@login_required
def ddownload_account():
    from . import ddownload
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(ddownload.account_action(data.get("action"), data.get("key", "")))
    except ValueError as error:
        return jsonify(error=str(error)), 400


@bp.post("/jobs/<int:job_id>/archive-password")
@login_required
def archive_password(job_id):
    from . import ddownload
    row = get_db().execute("SELECT status, source_type FROM download_job WHERE id = ?", (job_id,)).fetchone()
    if not row or row["source_type"] not in {"ddownload", "archive"} or row["status"] not in {"failed", "pending_confirmation", "cancelled"}:
        return jsonify(error="Bu kayıt için arşiv şifresi değiştirilemez."), 409
    data = request.get_json(silent=True) or {}
    value = data.get("password", "")
    if not isinstance(value, str) or len(value) > 256 or any(ord(c) in (0, 10, 13) for c in value):
        return jsonify(error="Arşiv şifresi geçersiz."), 400
    ddownload.save_secret(f"archive_password_{job_id}", value)
    return jsonify(ok=True)


@bp.post("/jobs/clear")
@login_required
def clear_jobs():
    db = get_db()
    # Claim and deletion both use conditional writes, so a worker cannot start a deleted job.
    rows = db.execute(
        """DELETE FROM download_job
           WHERE worker_active = 0 AND status IN
             ('pending_confirmation', 'queued', 'completed', 'failed', 'cancelled')
           RETURNING id, source_type"""
    ).fetchall()
    db.commit()
    from . import download_archive
    for row in rows:
        if row["source_type"] in {"ddownload", "archive"}:
            download_archive.cleanup(row["id"])
    return jsonify(ok=True, deleted=len(rows))


@bp.post("/jobs/<int:job_id>/action")
@login_required
def job_action(job_id):
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    db = get_db()
    job = db.execute(
        "SELECT id, status, process_pid, worker_active, source_type, torrent_seeding, requested_server_id FROM download_job WHERE id = ?",
        (job_id,),
    ).fetchone()
    if not job:
        return jsonify(error="Kuyruk kaydı bulunamadı."), 404
    status = job["status"]

    if action == "stop_seeding":
        if job["source_type"] != "torrent" or not job["torrent_seeding"]:
            return jsonify(error="Bu kayıt şu anda paylaşılmıyor."), 409
        db.execute("UPDATE download_job SET torrent_stop_requested=1 WHERE id=?", (job_id,))
        db.commit()
        return jsonify(ok=True)

    if action == "start":
        if status == "paused":
            resumed_status = "downloading" if job["worker_active"] else "queued"
            db.execute(
                """UPDATE download_job SET status = ?, pause_requested = 0,
                   priority = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (resumed_status, job_id),
            )
            resume_pid = job["process_pid"]
        elif status in {"pending_confirmation", "queued", "failed", "cancelled"}:
            try:
                worker_server_id = _requested_worker(db, job["source_type"], job["requested_server_id"])
            except ValueError as error:
                return jsonify(error=str(error)), 409
            db.execute(
                """UPDATE download_job SET status = 'queued', progress = 0, error = '',
                   error_report = '', pause_requested = 0, cancel_requested = 0,
                   process_pid = NULL, worker_active = 0, speed = '', eta_seconds = NULL, downloaded_bytes = 0,
                   worker_server_id = ?, priority = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (worker_server_id, job_id),
            )
            resume_pid = None
        else:
            return jsonify(error="Bu kayıt şu anda yeniden başlatılamaz."), 409
        db.commit()
        if resume_pid:
            try:
                _signal_process_group(resume_pid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        ensure_worker(current_app._get_current_object())
        return jsonify(ok=True, status="queued")

    if action == "pause":
        if status not in {"queued", "downloading"}:
            return jsonify(error="Yalnızca sıradaki veya indirilen iş durdurulabilir."), 409
        db.execute(
            """UPDATE download_job SET status = 'paused', pause_requested = 1,
               updated_at = CURRENT_TIMESTAMP WHERE id = ?""", (job_id,),
        )
        db.commit()
        if job["process_pid"]:
            try:
                _signal_process_group(job["process_pid"], signal.SIGSTOP)
            except (ProcessLookupError, PermissionError, OSError) as error:
                current_app.logger.info("Download process pause will be applied by its worker: %s", error)
        return jsonify(ok=True, status="paused")

    if action == "cancel":
        if status in {"pending_confirmation", "queued"}:
            db.execute(
                """UPDATE download_job SET status = 'cancelled', cancel_requested = 0, worker_active = 0,
                   error = 'İndirme iptal edildi.', error_report = 'İndirme kuyruktayken kullanıcı tarafından iptal edildi.', updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (job_id,),
            )
            db.commit()
            return jsonify(ok=True, status="cancelled")
        if status not in {"downloading", "paused"}:
            return jsonify(error="Bu kayıt iptal edilebilir durumda değil."), 409
        db.execute(
            """UPDATE download_job SET status = 'cancelling', cancel_requested = 1,
               pause_requested = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?""", (job_id,),
        )
        db.commit()
        if job["process_pid"]:
            try:
                _signal_process_group(job["process_pid"], signal.SIGCONT)
                _signal_process_group(job["process_pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as error:
                current_app.logger.warning("Could not stop download process %s: %s", job["process_pid"], error)
        return jsonify(ok=True, status="cancelling")

    if action == "delete":
        if status in {"downloading", "paused", "cancelling"}:
            return jsonify(error="Önce indirmeyi durdurun veya iptal edin."), 409
        db.execute("DELETE FROM download_job WHERE id = ?", (job_id,))
        db.commit()
        if job["source_type"] in {"ddownload", "archive"}:
            from . import download_archive
            download_archive.cleanup(job_id)
        return jsonify(ok=True)

    return jsonify(error="Geçersiz kuyruk işlemi."), 400


@bp.get("/jobs/<int:job_id>/report")
@login_required
def job_report(job_id):
    row = get_db().execute(
        "SELECT status, error, error_report FROM download_job WHERE id = ?", (job_id,)
    ).fetchone()
    if not row:
        return jsonify(error="Kuyruk kaydı bulunamadı."), 404
    return jsonify(status=row["status"], error=row["error"], report=row["error_report"] or "Hata raporu bulunamadı.")

@bp.get("/jobs")
@login_required
def jobs():
    rows = get_db().execute(
        """SELECT j.id, j.url, j.quality, j.source_type, j.target_type, j.category_id,
                  j.series_id, j.season_id, j.episode_number, j.episode_name,
                  j.tmdb_id, j.movie_title, j.movie_release_year,
                  j.status, j.progress, j.file_path, j.error, j.created_at,
                  j.speed, j.eta_seconds, j.downloaded_bytes, j.worker_server_id, j.torrent_seeding,
                  (SELECT name FROM balance_server WHERE id = j.worker_server_id) AS worker_server_name,
                  CASE WHEN j.target_type = 'series'
                       THEN (SELECT name FROM series_category WHERE id = j.category_id)
                       ELSE (SELECT name FROM movie_category WHERE id = j.category_id)
                  END AS category_name,
                  (SELECT name FROM tv_series WHERE id = j.series_id) AS series_name,
                  (SELECT name FROM series_season WHERE id = j.season_id) AS season_name
           FROM download_job j
           ORDER BY CASE j.status WHEN 'downloading' THEN 0 WHEN 'paused' THEN 1
                                 WHEN 'cancelling' THEN 2 WHEN 'queued' THEN 3
                                 WHEN 'pending_confirmation' THEN 4 ELSE 5 END,
                    CASE WHEN j.status IN ('downloading', 'paused', 'cancelling', 'queued')
                         THEN j.priority END DESC,
                    CASE WHEN j.status IN ('downloading', 'paused', 'cancelling', 'queued')
                         THEN j.id END ASC,
                    j.id DESC
           LIMIT 50"""
    ).fetchall()
    active = next((row for row in rows if row["status"] in {"downloading", "paused", "cancelling"}), None)
    return jsonify(
        jobs=[{
            "id": row["id"], "url": row["url"], "quality": row["quality"],
            "source_type": row["source_type"], "target_type": row["target_type"],
            "torrent_seeding": bool(row["torrent_seeding"]),
            "category_name": row["category_name"] or "",
            "series_name": row["series_name"] or "", "season_name": row["season_name"] or "",
            "episode_number": row["episode_number"], "episode_name": row["episode_name"] or "",
            "movie_title": row["movie_title"] or "", "movie_release_year": row["movie_release_year"],
            "status": row["status"], "progress": row["progress"],
            "speed": row["speed"] or "", "eta_seconds": row["eta_seconds"],
            "downloaded_bytes": row["downloaded_bytes"] or 0,
            "worker_server_id": row["worker_server_id"],
            "worker_server_name": row["worker_server_name"] or "",
            "file_name": Path(row["file_path"]).name if row["file_path"] else "",
            "error": row["error"], "created_at": row["created_at"],
        } for row in rows],
        active_job=active["id"] if active else None,
    )





from .m3u_playlist import bp as m3u_catalog_bp

bp.register_blueprint(m3u_catalog_bp)




