import json
from contextlib import contextmanager
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db

try:
    import fcntl
except ImportError:  # Windows development fallback; production is Debian.
    fcntl = None

bp = Blueprint("movies", __name__, url_prefix="/movies")
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".mpeg", ".mpg", ".wmv", ".m2ts"}
PAGE_SIZE = 50
_windows_scan_lock = threading.Lock()


def _media_root():
    row = get_db().execute("SELECT value FROM app_setting WHERE key = 'media_root'").fetchone()
    if row:
        return Path(row["value"]).resolve()
    return (Path(current_app.config["DATABASE_PATH"]).resolve().parent / "media").resolve()


def _data_dir(database_path):
    return Path(database_path).resolve().parent


def _status_path(database_path):
    return _data_dir(database_path) / "movie-scan-status.json"


def _lock_path(database_path):
    return _data_dir(database_path) / "movie-scan.lock"


def _read_scan_status(database_path):
    try:
        return json.loads(_status_path(database_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"stage": "idle", "scanned": 0, "discovered": 0, "errors": 0, "message": "Tarama henüz başlatılmadı."}


def _write_scan_status(database_path, status):
    target = _status_path(database_path)
    temporary = target.with_suffix(".tmp")
    status["updated_at"] = time.time()
    temporary.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, target)


def _lock_is_held(database_path):
    if fcntl is None:
        return _windows_scan_lock.locked()
    try:
        with _lock_path(database_path).open("a+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


SCAN_INTERVAL_SECONDS = 300

def _start_scan_if_due(media_root, database_path):
    """Start a background library sync at first view and at most every five minutes."""
    media_root = Path(media_root)
    try:
        if not media_root.is_dir():
            return _read_scan_status(database_path)
    except OSError:
        return _read_scan_status(database_path)

    status = _read_scan_status(database_path)
    if status.get("stage") == "scanning":
        if _lock_is_held(database_path):
            return status
        status.update(stage="failed", completed_at=time.time(),
                      message="Önceki otomatik eşitleme beklenmedik şekilde kesildi.")
        _write_scan_status(database_path, status)

    completed_at = float(status.get("completed_at") or 0)
    if status.get("stage") != "idle" and time.time() - completed_at < SCAN_INTERVAL_SECONDS:
        return status

    lock_handle = _lock_path(database_path).open("a+")
    if fcntl is None:
        if not _windows_scan_lock.acquire(blocking=False):
            lock_handle.close()
            return _read_scan_status(database_path)
    else:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_handle.close()
            return _read_scan_status(database_path)

    # Re-check after acquiring the cross-worker lock to avoid duplicate scans.
    status = _read_scan_status(database_path)
    completed_at = float(status.get("completed_at") or 0)
    due = status.get("stage") == "idle" or time.time() - completed_at >= SCAN_INTERVAL_SECONDS
    if not due:
        if fcntl is not None:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        else:
            _windows_scan_lock.release()
        lock_handle.close()
        return status

    status = {"stage": "scanning", "scanned": 0, "discovered": 0, "errors": 0,
              "message": "Medya klasörü otomatik eşitleniyor…", "started_at": time.time()}
    _write_scan_status(database_path, status)
    thread = threading.Thread(
        target=_scan_worker,
        args=(str(media_root), database_path, lock_handle, status),
        name="selovideomanager-movie-scan",
        daemon=True,
    )
    thread.start()
    return status


def _probe_file(path):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration,format_name:stream=codec_type,width,height",
            "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=25,
    )
    if result.returncode != 0:
        message = result.stderr.strip().splitlines()
        return None, None, None, message[-1][:300] if message else "Teknik bilgi okunamadı."
    try:
        payload = json.loads(result.stdout)
        video_streams = [stream for stream in payload.get("streams", []) if stream.get("codec_type") == "video"]
        stream = max(video_streams, key=lambda item: (item.get("width") or 0) * (item.get("height") or 0), default={})
        duration_value = payload.get("format", {}).get("duration")
        duration = float(duration_value) if duration_value is not None else None
        width = int(stream["width"]) if stream.get("width") else None
        height = int(stream["height"]) if stream.get("height") else None
        return duration, width, height, ""
    except (ValueError, TypeError, json.JSONDecodeError):
        return None, None, None, "Teknik bilgi çözümlenemedi."


def _scan_worker(media_root, database_path, lock_handle, status):
    connection = None
    scanned = 0
    discovered = 0
    errors = 0
    try:
        media_root = Path(media_root).resolve(strict=True)
        if not media_root.is_dir():
            raise NotADirectoryError("Medya yolu bir klasör değil.")
        ffprobe_available = shutil.which("ffprobe") is not None
        connection = sqlite3.connect(database_path, timeout=30)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("CREATE TEMP TABLE IF NOT EXISTS scanned_movie_paths (relative_path TEXT PRIMARY KEY)")
        connection.execute("DELETE FROM scanned_movie_paths")
        status.update(stage="scanning", message="Medya klasörü otomatik eşitleniyor…", scanned=0, discovered=0, errors=0)
        _write_scan_status(database_path, status)

        def walk_error(_error):
            nonlocal errors
            errors += 1

        for folder, directories, filenames in os.walk(media_root, followlinks=False, onerror=walk_error):
            directories[:] = [name for name in directories if not (Path(folder) / name).is_symlink()]
            for filename in filenames:
                path = Path(folder) / filename
                if path.suffix.lower() not in VIDEO_EXTENSIONS or path.is_symlink():
                    continue
                try:
                    resolved = path.resolve(strict=True)
                    if not resolved.is_relative_to(media_root) or not resolved.is_file():
                        continue
                    file_stat = resolved.stat()
                    relative_path = resolved.relative_to(media_root).as_posix()
                except OSError:
                    errors += 1
                    continue

                connection.execute(
                    "INSERT OR IGNORE INTO scanned_movie_paths (relative_path) VALUES (?)",
                    (relative_path,),
                )
                existing = connection.execute(
                    "SELECT id, file_size, file_mtime_ns, present, metadata_error FROM movie WHERE relative_path = ?",
                    (relative_path,),
                ).fetchone()
                unchanged = (
                    existing
                    and existing["file_size"] == file_stat.st_size
                    and existing["file_mtime_ns"] == file_stat.st_mtime_ns
                    and existing["present"] == 1
                    and (not existing["metadata_error"] or not ffprobe_available)
                )
                if unchanged:
                    scanned += 1
                    continue

                duration = width = height = None
                metadata_error = ""
                if ffprobe_available:
                    try:
                        duration, width, height, metadata_error = _probe_file(resolved)
                        if metadata_error:
                            errors += 1
                    except (OSError, subprocess.TimeoutExpired) as error:
                        metadata_error = "ffprobe zaman aşımına uğradı." if isinstance(error, subprocess.TimeoutExpired) else "ffprobe çalıştırılamadı."
                        errors += 1
                else:
                    metadata_error = "ffprobe kurulu değil; dosya adı ve boyutu kaydedildi."

                title = resolved.stem.replace("_", " ").replace(".", " ").replace("-", " ").strip()
                scanned_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                values = (
                    file_stat.st_size, duration, width, height,
                    resolved.suffix.lower().lstrip("."), file_stat.st_mtime_ns,
                    metadata_error, scanned_at,
                )
                if existing:
                    connection.execute(
                        """UPDATE movie SET file_size = ?, duration_seconds = ?, width = ?, height = ?,
                           container = ?, file_mtime_ns = ?, present = 1, metadata_error = ?, scanned_at = ?
                           WHERE id = ?""",
                        (*values, existing["id"]),
                    )
                else:
                    connection.execute(
                        """INSERT INTO movie
                           (title, relative_path, file_size, duration_seconds, width, height,
                            container, file_mtime_ns, present, metadata_error, scanned_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                        (title or filename, relative_path, *values),
                    )
                    discovered += 1
                scanned += 1
                if scanned % 25 == 0:
                    connection.commit()
                if scanned % 10 == 0:
                    status.update(scanned=scanned, discovered=discovered, errors=errors,
                                  message=f"{scanned} video dosyası eşitlendi…")
                    _write_scan_status(database_path, status)

        # Only reconcile missing files after a successful walk, so the current
        # library remains intact while a large folder is being scanned.
        connection.execute(
            """UPDATE movie SET present = CASE
                   WHEN EXISTS (SELECT 1 FROM scanned_movie_paths p WHERE p.relative_path = movie.relative_path)
                   THEN 1 ELSE 0 END"""
        )
        connection.commit()
        completed_at = time.time()
        status.update(stage="complete", scanned=scanned, discovered=discovered, errors=errors,
                      completed_at=completed_at,
                      message=f"Eşitleme tamamlandı. {scanned} video listede; {discovered} yeni kayıt eklendi.")
        if not ffprobe_available:
            status["message"] += " ffprobe kurulu olmadığı için süre ve çözünürlük alınamadı."
        _write_scan_status(database_path, status)
    except Exception as error:
        if connection:
            connection.rollback()
        completed_at = time.time()
        status.update(stage="failed", scanned=scanned, discovered=discovered, errors=errors + 1,
                      completed_at=completed_at,
                      message=f"Otomatik eşitleme tamamlanamadı: {str(error)[:250]}")
        _write_scan_status(database_path, status)
    finally:
        if connection:
            connection.close()
        if fcntl is not None:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        else:
            _windows_scan_lock.release()
        lock_handle.close()


def _human_size(value):
    size = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TiB"


def _human_duration(value):
    if value is None or value < 0:
        return "—"
    seconds = int(value)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


@bp.get("")
@login_required
def index():
    database_path = current_app.config["DATABASE_PATH"]
    status = _start_scan_if_due(_media_root(), database_path)

    db = get_db()
    categories = db.execute("SELECT id, name FROM movie_category ORDER BY name COLLATE NOCASE").fetchall()
    query = request.args.get("q", "").strip()[:120]
    category_value = request.args.get("category", "").strip()
    state_filter = request.args.get("state", "present")
    if state_filter not in {"present", "missing", "all"}:
        state_filter = "present"
    clauses = ["NOT EXISTS (SELECT 1 FROM series_episode ep WHERE ep.relative_path = m.relative_path)"]
    params = []
    if state_filter == "present":
        clauses.append("m.present = 1")
    elif state_filter == "missing":
        clauses.append("m.present = 0")
    if query:
        clauses.append("(m.title LIKE ? OR m.relative_path LIKE ?)")
        params.extend((f"%{query}%", f"%{query}%"))
    try:
        category_id = int(category_value) if category_value else None
    except ValueError:
        category_id = None
    if category_id:
        clauses.append("m.category_id = ?")
        params.append(category_id)
    where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
    count = db.execute("SELECT COUNT(*) FROM movie m" + where_sql, params).fetchone()[0]
    total_bytes = db.execute("""SELECT COALESCE(SUM(m.file_size), 0) FROM movie m\n                              WHERE m.present = 1\n                                AND NOT EXISTS (SELECT 1 FROM series_episode ep WHERE ep.relative_path = m.relative_path)""").fetchone()[0]
    page_count = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(request.args.get("page", 1, type=int), 1), page_count)
    movies = db.execute(
        """SELECT m.*, c.name AS category_name FROM movie m
           LEFT JOIN movie_category c ON c.id = m.category_id"""
        + where_sql + " ORDER BY m.title COLLATE NOCASE, m.relative_path LIMIT ? OFFSET ?",
        [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE],
    ).fetchall()
    rows = []
    for movie in movies:
        item = dict(movie)
        item["size_label"] = _human_size(item["file_size"])
        item["duration_label"] = _human_duration(item["duration_seconds"])
        item["resolution_label"] = f"{item['width']} × {item['height']}" if item["width"] and item["height"] else "—"
        rows.append(item)
    return render_template(
        "movies.html", movies=rows, categories=categories, query=query,
        category_value=category_value, state_filter=state_filter,
        count=count, total_bytes_label=_human_size(total_bytes), page=page,
        page_count=page_count, scan_status=status, media_root=str(_media_root()),
    )


@bp.get("/scan/status")
@login_required
def scan_status():
    database_path = current_app.config["DATABASE_PATH"]
    status = _start_scan_if_due(_media_root(), database_path)
    status["active"] = status.get("stage") == "scanning"
    return jsonify(status=status)


@bp.post("/categories")
@login_required
def create_category():
    name = request.form.get("name", "").strip()
    if not name or len(name) > 80:
        flash("Kategori adı 1–80 karakter olmalıdır.", "error")
    else:
        try:
            get_db().execute("INSERT INTO movie_category (name) VALUES (?)", (name,))
            get_db().commit()
            flash("Film kategorisi oluşturuldu.", "success")
        except sqlite3.IntegrityError:
            get_db().rollback()
            flash("Bu kategori zaten mevcut.", "error")
    return redirect(url_for("movies.categories"))

@bp.post("/categories/<int:category_id>/edit")
@login_required
def edit_category(category_id):
    db = get_db()
    category = db.execute("SELECT id FROM movie_category WHERE id = ?", (category_id,)).fetchone()
    name = request.form.get("name", "").strip()
    if not category:
        flash("Film kategorisi bulunamadı.", "error")
    elif not name or len(name) > 80:
        flash("Kategori adı 1–80 karakter olmalıdır.", "error")
    else:
        try:
            db.execute("UPDATE movie_category SET name = ? WHERE id = ?", (name, category_id))
            db.commit()
            flash("Film kategorisi güncellendi.", "success")
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Bu kategori adı zaten kullanılıyor.", "error")
    return redirect(url_for("movies.categories"))


@bp.post("/categories/<int:category_id>/delete")
@login_required
def delete_category(category_id):
    db = get_db()
    category = db.execute("SELECT name FROM movie_category WHERE id = ?", (category_id,)).fetchone()
    if not category:
        flash("Film kategorisi bulunamadı.", "error")
    else:
        db.execute("UPDATE movie SET category_id = NULL WHERE category_id = ?", (category_id,))
        affected_movies = db.execute("SELECT changes()").fetchone()[0]
        db.execute("DELETE FROM movie_category WHERE id = ?", (category_id,))
        db.commit()
        flash(
            f"“{category['name']}” kategorisi silindi. {affected_movies} filmin kaydı korundu ve Kategorisiz olarak bırakıldı.",
            "success",
        )
    return redirect(url_for("movies.categories"))


@bp.get("/categories")
@login_required
def categories():
    rows = get_db().execute(
        """SELECT c.id, c.name, c.created_at, COUNT(m.id) AS movie_count
           FROM movie_category c
           LEFT JOIN movie m ON m.category_id = c.id
           GROUP BY c.id
           ORDER BY c.name COLLATE NOCASE"""
    ).fetchall()
    return render_template("movie_categories.html", categories=rows)


@contextmanager
def _movie_delete_lock(database_path):
    """Serialize deletion with the background library scanner."""
    with _lock_path(database_path).open("a+") as handle:
        if fcntl is None:
            if not _windows_scan_lock.acquire(blocking=False):
                raise ValueError("Medya eşitlemesi sürüyor. Tamamlanınca tekrar deneyin.")
            try:
                yield
            finally:
                _windows_scan_lock.release()
        else:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Medya eşitlemesi sürüyor. Tamamlanınca tekrar deneyin.") from None
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@bp.post("/<int:movie_id>/delete")
@login_required
def delete_movie(movie_id):
    from .movie_library_storage import delete_movie_media

    try:
        with _movie_delete_lock(current_app.config["DATABASE_PATH"]):
            removed = delete_movie_media(get_db(), _media_root(), movie_id)
        flash("Film ve sunucudaki video dosyası silindi." if removed else
              "Dosya zaten yoktu, film kaydı kaldırıldı.", "success")
    except (ValueError, OSError, sqlite3.Error) as error:
        flash(f"Film silinemedi: {error}", "error")
    return redirect(url_for("movies.index", q=request.form.get("return_q", ""),
                             category=request.form.get("return_category", ""),
                             state=request.form.get("return_state", "present"),
                             page=request.form.get("return_page", "1")))


@bp.post("/<int:movie_id>/edit")
@login_required
def edit(movie_id):
    db = get_db()
    movie = db.execute("SELECT id FROM movie WHERE id = ?", (movie_id,)).fetchone()
    title = request.form.get("title", "").strip()
    year_value = request.form.get("release_year", "").strip()
    category_value = request.form.get("category_id", "").strip()
    errors = []
    if not movie:
        flash("Film kaydı bulunamadı.", "error")
        return redirect(url_for("movies.index"))
    if not title or len(title) > 250:
        errors.append("Film adı 1–250 karakter olmalıdır.")
    year = None
    if year_value:
        try:
            year = int(year_value)
            if year < 1888 or year > 2200:
                raise ValueError
        except ValueError:
            errors.append("Yıl 1888 ile 2200 arasında olmalıdır.")
    category_id = None
    if category_value:
        try:
            category_id = int(category_value)
        except ValueError:
            errors.append("Geçersiz kategori seçildi.")
        else:
            if not db.execute("SELECT 1 FROM movie_category WHERE id = ?", (category_id,)).fetchone():
                errors.append("Seçilen kategori bulunamadı.")
    if errors:
        for error in errors:
            flash(error, "error")
    else:
        db.execute(
            "UPDATE movie SET title = ?, release_year = ?, category_id = ? WHERE id = ?",
            (title, year, category_id, movie_id),
        )
        db.commit()
        flash("Film bilgileri kaydedildi.", "success")
    return redirect(url_for("movies.index", q=request.form.get("return_q", ""),
                             category=request.form.get("return_category", ""),
                             state=request.form.get("return_state", "present"),
                             page=request.form.get("return_page", "1")))
