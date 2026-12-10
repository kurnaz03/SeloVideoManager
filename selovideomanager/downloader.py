import os
try:
    import fcntl
except ImportError:  # Windows development fallback; production is Debian.
    fcntl = None
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db
from .movies import _media_root

bp = Blueprint("downloader", __name__, url_prefix="/downloader")
ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
QUALITIES = {"best", "1080", "720", "480"}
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
        db.execute("CREATE INDEX IF NOT EXISTS idx_download_job_status ON download_job(status, id)")
        db.commit()


def _valid_youtube_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname in ALLOWED_HOSTS and parsed.username is None and parsed.password is None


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
    with app.app_context():
        target_dir = _media_root()
        database_dir = Path(app.config["DATABASE_PATH"]).resolve().parent
    target_dir = target_dir / "YouTube Downloads"
    target_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(target_dir / "%(title).180B [%(id)s].%(ext)s")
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
    cookie_file = None
    try:
        from .youtube_session import get_saved_cookie_text

        with app.app_context():
            cookies = get_saved_cookie_text()
        if cookies:
            import tempfile
            handle = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="selo-youtube-", suffix=".txt",
                dir=database_dir,
                delete=False,
            )
            cookie_file = Path(handle.name)
            try:
                os.chmod(cookie_file, 0o600)
            except OSError:
                pass
            with handle:
                handle.write(cookies)
            command[4:4] = ["--cookies", str(cookie_file)]

        _update(app, job_id, status="downloading", progress=0, error="")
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
        if code == 0 and result_path and Path(result_path).is_file():
            _update(app, job_id, status="completed", progress=100, file_path=result_path, error="")
        else:
            _update(app, job_id, status="failed", error="Video indirilemedi. URL, oturum ve yt-dlp güncelliğini kontrol edin.")
    except Exception:
        _update(app, job_id, status="failed", error="İndirme başlatılamadı. Sunucu günlüklerini kontrol edin.")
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
            lock_path = Path(app.config["DATABASE_PATH"]).resolve().parent / "youtube-download-worker.lock"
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
                        "UPDATE download_job SET status = 'failed', error = 'Panel yeniden başlatıldı; indirme tekrar kuyruğa alınabilir.', updated_at = CURRENT_TIMESTAMP WHERE status = 'downloading'"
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
                                "UPDATE download_job SET status = 'downloading', updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'queued'",
                                (row["id"],),
                            ).rowcount
                            db.commit()
                        if changed:
                            _run_job(app, row)
                    except Exception:
                        app.logger.exception("YouTube download worker encountered an error.")
                        time.sleep(3)

        _worker_thread = threading.Thread(target=worker, name="selo-youtube-downloader", daemon=True)
        _worker_thread.start()


@bp.get("/")
@login_required
def page():
    ensure_worker(current_app._get_current_object())
    return render_template("downloader.html")


@bp.post("/jobs")
@login_required
def create_job():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Geçersiz istek."), 400
    url = (data.get("url") or "").strip()
    quality = data.get("quality", "best")
    if not _valid_youtube_url(url) or not isinstance(quality, str) or quality not in QUALITIES:
        return jsonify(error="YouTube bağlantısını ve kalite seçimini kontrol edin."), 400
    db = get_db()
    count = db.execute(
        "SELECT COUNT(*) FROM download_job WHERE status IN ('queued', 'downloading')"
    ).fetchone()[0]
    if count >= 50:
        return jsonify(error="İndirme kuyruğu dolu. Önce mevcut indirmelerin tamamlanmasını bekleyin."), 429
    cursor = db.execute(
        "INSERT INTO download_job (url, quality) VALUES (?, ?)", (url, quality)
    )
    db.commit()
    ensure_worker(current_app._get_current_object())
    return jsonify(ok=True, id=cursor.lastrowid), 202


@bp.get("/jobs")
@login_required
def jobs():
    rows = get_db().execute(
        """SELECT id, url, quality, status, progress, file_path, error, created_at
           FROM download_job ORDER BY id DESC LIMIT 50"""
    ).fetchall()
    return jsonify(jobs=[{
        "id": row["id"], "url": row["url"], "quality": row["quality"],
        "status": row["status"], "progress": row["progress"],
        "file_name": Path(row["file_path"]).name if row["file_path"] else "",
        "error": row["error"], "created_at": row["created_at"],
    } for row in rows])
