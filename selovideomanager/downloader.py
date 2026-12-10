import email.message
import ipaddress
import os
try:
    import fcntl
except ImportError:  # Windows development fallback; production is Debian.
    fcntl = None
import re
import socket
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

bp = Blueprint("downloader", __name__, url_prefix="/downloader")
ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
QUALITIES = {"best", "1080", "720", "480"}
SOURCE_TYPES = {"youtube", "direct"}
TARGET_TYPES = {"movie", "series"}
_worker_thread = None
_worker_lock = threading.Lock()
_PROGRESS = re.compile(r"\[download\]\s+([0-9.]+)%")


def init_db(app):
    with app.app_context():
        db = get_db()
        db.execute(
            """CREATE TABLE IF NOT EXISTS download_job (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                quality TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                progress REAL NOT NULL DEFAULT 0,
                file_path TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(download_job)").fetchall()}
        for name, declaration in (
            ("source_type", "TEXT NOT NULL DEFAULT 'youtube'"),
            ("target_type", "TEXT NOT NULL DEFAULT 'movie'"),
            ("category_id", "INTEGER"),
        ):
            if name not in columns:
                db.execute(f"ALTER TABLE download_job ADD COLUMN {name} {declaration}")
        db.execute("CREATE INDEX IF NOT EXISTS idx_download_job_status ON download_job(status, id)")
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
        # Keep v1.3.0 jobs queued before the category selectors were added.
        if not row["category_id"]:
            return root / "YouTube Downloads"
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
            last_update = 0.0
            with temporary.open("wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if total > 0 and now - last_update >= 1:
                        _update(app, row["id"], progress=min(99.9, downloaded * 100 / total))
                        last_update = now
            if downloaded == 0:
                raise ValueError("Sunucu boş bir dosya gönderdi.")
            if total > 0 and downloaded != total:
                raise ValueError("İndirme tamamlanmadı; sunucudan gelen dosya eksik.")
            temporary.replace(destination)
            return destination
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
            if target_type == "movie":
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
            title = resolved.stem.replace("_", " ").replace(".", " ").replace("-", " ").strip()
            db.execute(
                """INSERT INTO movie
                   (title, relative_path, category_id, file_size, container, file_mtime_ns, present)
                   VALUES (?, ?, ?, ?, ?, ?, 1)""",
                (
                    title or resolved.name, relative_path, category_id, stat.st_size,
                    resolved.suffix.lower().lstrip("."), stat.st_mtime_ns,
                ),
            )
        db.commit()


def _update(app, job_id, **values):
    allowed = {"status", "progress", "file_path", "error"}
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


def _run_job(app, row):
    job_id = int(row["id"])
    quality = row["quality"]
    cookie_file = None
    destination = None
    try:
        with app.app_context():
            database_dir = Path(app.config["DATABASE_PATH"]).resolve().parent
            target_dir = _target_directory(row)
        target_dir.mkdir(parents=True, exist_ok=True)
        _update(app, job_id, status="downloading", progress=0, error="")

        if row["source_type"] == "direct":
            destination = _download_direct(app, row, target_dir)
        else:
            output_template = str(target_dir / f"%(title).180B [%(id)s] [job{job_id}].%(ext)s")
            format_value = {
                "best": "bv*+ba/b",
                "1080": "bv*[height<=1080]+ba/b[height<=1080]",
                "720": "bv*[height<=720]+ba/b[height<=720]",
                "480": "bv*[height<=480]+ba/b[height<=480]",
            }[quality]
            command = [
                sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline",
                "--progress", "--format", format_value, "--merge-output-format", "mp4",
                "--output", output_template, "--print", "after_move:filepath",
                row["url"],
            ]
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

            result_path = ""
            last_progress_save = 0.0
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                cwd=target_dir,
            )
            assert process.stdout is not None
            for line in process.stdout:
                match = _PROGRESS.search(line)
                if match:
                    progress = min(99.9, max(0, float(match.group(1))))
                    now = time.monotonic()
                    if now - last_progress_save >= 1:
                        _update(app, job_id, progress=progress)
                        last_progress_save = now
                elif line.strip() and not line.startswith("["):
                    candidate = line.strip()
                    if candidate.startswith(str(target_dir) + os.sep):
                        result_path = candidate
            code = process.wait()
            if code != 0 or not result_path or not Path(result_path).is_file():
                raise RuntimeError("YouTube videosu indirilemedi. URL, oturum ve yt-dlp güncelliğini kontrol edin.")
            destination = Path(result_path)

        _register_media_file(app, row, destination)
        _update(app, job_id, status="completed", progress=100, file_path=str(destination), error="")
    except Exception as error:
        app.logger.exception("Download job %s failed.", job_id)
        message = str(error) if isinstance(error, ValueError) else "İndirme başarısız oldu. Bağlantıyı ve sunucu günlüklerini kontrol edin."
        _update(app, job_id, status="failed", error=message[:300])
    finally:
        if cookie_file:
            try:
                cookie_file.unlink(missing_ok=True)
            except OSError:
                pass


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
                           updated_at = CURRENT_TIMESTAMP WHERE status = 'downloading'"""
                    )
                    db.commit()
                while True:
                    try:
                        with app.app_context():
                            db = get_db()
                            row = db.execute(
                                "SELECT * FROM download_job WHERE status = 'queued' ORDER BY id LIMIT 1"
                            ).fetchone()
                        if row is None:
                            time.sleep(2)
                            continue
                        with app.app_context():
                            db = get_db()
                            changed = db.execute(
                                """UPDATE download_job SET status = 'downloading',
                                   updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'queued'""",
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
    )


@bp.post("/jobs")
@login_required
def create_job():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Geçersiz istek."), 400
    raw_url = data.get("url", "")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    source_type = data.get("source_type", "youtube")
    target_type = data.get("target_type", "movie")
    quality = data.get("quality", "best")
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
    if source_type == "youtube" and not _valid_youtube_url(url):
        return jsonify(error="Geçerli bir YouTube video bağlantısı girin."), 400
    if source_type == "direct" and not _valid_direct_url(url):
        return jsonify(error="Geçerli bir HTTP veya HTTPS doğrudan video bağlantısı girin."), 400

    table = "series_category" if target_type == "series" else "movie_category"
    if not get_db().execute(f"SELECT 1 FROM {table} WHERE id = ?", (category_id,)).fetchone():
        return jsonify(error="Seçilen kategori bulunamadı."), 400

    db = get_db()
    count = db.execute(
        "SELECT COUNT(*) FROM download_job WHERE status IN ('queued', 'downloading')"
    ).fetchone()[0]
    if count >= 50:
        return jsonify(error="İndirme kuyruğu dolu. Önce mevcut indirmelerin tamamlanmasını bekleyin."), 429
    cursor = db.execute(
        """INSERT INTO download_job (url, quality, source_type, target_type, category_id)
           VALUES (?, ?, ?, ?, ?)""",
        (url, quality, source_type, target_type, category_id),
    )
    db.commit()
    ensure_worker(current_app._get_current_object())
    return jsonify(ok=True, id=cursor.lastrowid), 202


@bp.get("/jobs")
@login_required
def jobs():
    rows = get_db().execute(
        """SELECT j.id, j.url, j.quality, j.source_type, j.target_type, j.category_id,
                  j.status, j.progress, j.file_path, j.error, j.created_at,
                  CASE WHEN j.target_type = 'series'
                       THEN (SELECT name FROM series_category WHERE id = j.category_id)
                       ELSE (SELECT name FROM movie_category WHERE id = j.category_id)
                  END AS category_name
           FROM download_job j
           ORDER BY CASE j.status WHEN 'downloading' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
                    CASE WHEN j.status IN ('downloading', 'queued') THEN j.id END ASC,
                    j.id DESC
           LIMIT 50"""
    ).fetchall()
    return jsonify(jobs=[{
        "id": row["id"], "url": row["url"], "quality": row["quality"],
        "source_type": row["source_type"], "target_type": row["target_type"],
        "category_name": row["category_name"] or "",
        "status": row["status"], "progress": row["progress"],
        "file_name": Path(row["file_path"]).name if row["file_path"] else "",
        "error": row["error"], "created_at": row["created_at"],
    } for row in rows])
