import json
import os
import sqlite3
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import login_required
from werkzeug.utils import secure_filename

from . import csrf, get_db
from .movies import VIDEO_EXTENSIONS, _media_root, _probe_file

bp = Blueprint("transcodes", __name__, url_prefix="/transcodes")
PROFILES = {
    "1080p-balanced": {"label": "1080p Dengeli · yaklaşık 5 GB / 2 saat", "height": 1080, "video_kbps": 5300, "audio_kbps": 160},
    "720p-balanced": {"label": "720p Dengeli · yaklaşık 3 GB / 2 saat", "height": 720, "video_kbps": 3000, "audio_kbps": 128},
    "480p-balanced": {"label": "480p Dengeli · yaklaşık 1.5 GB / 2 saat", "height": 480, "video_kbps": 1450, "audio_kbps": 96},
}
_worker_lock = threading.Lock()
_worker_running = False


def init_db(app):
    database = Path(app.config["DATABASE_PATH"])
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS transcode_job (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                movie_id INTEGER NOT NULL,
                source_path TEXT NOT NULL,
                output_path TEXT NOT NULL DEFAULT '',
                preset TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                progress REAL NOT NULL DEFAULT 0,
                duration_seconds REAL,
                output_size INTEGER,
                worker_server_id INTEGER,
                pause_requested INTEGER NOT NULL DEFAULT 0,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                error_report TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                started_at TEXT NOT NULL DEFAULT '',
                completed_at TEXT NOT NULL DEFAULT ''
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_transcode_queue ON transcode_job(status, worker_server_id, id)"
        )


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _media_paths(relative_path):
    root = _media_root().resolve()
    source = (root / relative_path).resolve()
    if not source.is_relative_to(root):
        raise ValueError("Medya yolu kök klasörün dışına çıkamaz.")
    return root, source


def _choose_server(db):
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.execute(
        """SELECT s.id, s.gpu_status, s.gpu_name, s.active_jobs,
                  (SELECT COUNT(*) FROM download_job d
                   WHERE d.worker_server_id=s.id AND d.status IN ('queued','downloading','paused')) +
                  (SELECT COUNT(*) FROM transcode_job t
                   WHERE t.worker_server_id=s.id AND t.status IN ('queued','processing','paused')) AS work_count
           FROM balance_server s
           WHERE s.agent_enabled=1 AND s.agent_token_hash!=''
             AND CAST(s.last_version AS INTEGER)>=2
             AND s.last_seen_at>=?""",
        (cutoff,),
    ).fetchall()
    if not rows:
        return None
    ranked = sorted(
        rows,
        key=lambda row: (
            0 if row["gpu_status"] == "ready" and row["gpu_name"] else 1,
            row["work_count"] or 0,
            row["active_jobs"] or 0,
            row["id"],
        ),
    )
    return ranked[0]["id"]


def _job_dict(row):
    result = dict(row)
    result["profile_label"] = PROFILES.get(result.get("preset"), {}).get("label", result.get("preset", ""))
    return result


def _load_jobs(db, limit=40):
    return [
        _job_dict(row)
        for row in db.execute(
            """SELECT t.*, m.title AS media_title, s.name AS worker_name
               FROM transcode_job t
               LEFT JOIN movie m ON m.id=t.movie_id
               LEFT JOIN balance_server s ON s.id=t.worker_server_id
               ORDER BY t.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    ]


def _ffmpeg_encoder():
    if shutil.which("nvidia-smi") and shutil.which("ffmpeg"):
        try:
            subprocess.run(
                ["nvidia-smi", "-L"], stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=5, check=True,
            )
            encoders = subprocess.run(
                ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                text=True, timeout=10, check=True,
            ).stdout
            if "h264_nvenc" in encoders:
                return "h264_nvenc"
        except (OSError, subprocess.SubprocessError):
            pass
    return "libx264"


def _ffmpeg_command(source, output, preset):
    profile = PROFILES[preset]
    encoder = _ffmpeg_encoder()
    height = profile["height"]
    scale = f"scale=w='min(1920,iw)':h='min({height},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-i", str(source), "-map", "0:v:0", "-map", "0:a?",
        "-vf", scale, "-c:v", encoder,
    ]
    if encoder == "h264_nvenc":
        command += ["-preset", "p5", "-rc", "vbr", "-b:v", f"{profile['video_kbps']}k",
                    "-maxrate", f"{int(profile['video_kbps'] * 1.15)}k",
                    "-bufsize", f"{profile['video_kbps'] * 2}k"]
    else:
        command += ["-preset", "veryfast", "-b:v", f"{profile['video_kbps']}k",
                    "-maxrate", f"{int(profile['video_kbps'] * 1.15)}k",
                    "-bufsize", f"{profile['video_kbps'] * 2}k"]
    command += [
        "-c:a", "aac", "-b:a", f"{profile['audio_kbps']}k",
        "-sn", "-movflags", "+faststart", "-progress", "pipe:1", "-nostats",
        "-f", "mp4", str(output),
    ]
    return command


def _update_progress(db, job_id, progress):
    db.execute(
        """UPDATE transcode_job SET progress=?, updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND status='processing'""",
        (max(0.0, min(99.0, float(progress))), job_id),
    )
    db.commit()


def _finalize_output(app, job_id, staged_output, worker_server_id=None):
    with app.app_context():
        db = get_db()
        job = db.execute(
            """SELECT * FROM transcode_job WHERE id=? AND status='processing'
               AND (worker_server_id IS ? OR worker_server_id=?)""",
            (job_id, worker_server_id, worker_server_id),
        ).fetchone()
        if not job:
            raise RuntimeError("Dönüştürme işi artık etkin değil.")
        root, source = _media_paths(job["source_path"])
        target = (root / job["output_path"]).resolve()
        if not target.is_relative_to(root):
            raise ValueError("Çıktı yolu medya kök klasörünün dışına çıkamaz.")
        if not source.is_file() or not staged_output.is_file():
            raise FileNotFoundError("Kaynak veya dönüştürülmüş dosya bulunamadı.")
        target.parent.mkdir(parents=True, exist_ok=True)
        backup_dir = root / "_transcoded" / "originals"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{job_id}_{secure_filename(source.name)}.original"
        if backup.exists():
            backup = backup_dir / f"{job_id}_{int(time.time())}_{secure_filename(source.name)}.original"
        technical = {"duration_seconds": None, "width": None, "height": None}
        try:
            probed = _probe_file(staged_output)
            technical = {
                "duration_seconds": probed[0],
                "width": probed[1],
                "height": probed[2],
            }
        except Exception:
            pass
        source.replace(backup)
        try:
            staged_output.replace(target)
            stat = target.stat()
            relative = target.relative_to(root).as_posix()
            try:
                db.execute(
                    """UPDATE movie SET relative_path=?, file_size=?, file_mtime_ns=?,
                       duration_seconds=?, width=?, height=?, container='mp4',
                       present=1, metadata_error='', scanned_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (relative, stat.st_size, stat.st_mtime_ns,
                     technical["duration_seconds"], technical["width"], technical["height"], job["movie_id"]),
                )
                db.execute(
                    """UPDATE series_episode SET relative_path=?, file_size=?,
                       duration_seconds=?, width=?, container='mp4'
                       WHERE relative_path=?""",
                    (relative, stat.st_size, technical["duration_seconds"], technical["width"], job["source_path"]),
                )
                db.execute(
                    """UPDATE transcode_job SET status='completed', progress=100,
                       output_size=?, error='', error_report='', completed_at=CURRENT_TIMESTAMP,
                       updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND status='processing'""",
                    (stat.st_size, job_id),
                )
                db.commit()
            except Exception:
                db.rollback()
                target.unlink(missing_ok=True)
                backup.replace(source)
                raise
        except Exception:
            if backup.exists() and not source.exists():
                backup.replace(source)
            raise


@bp.get("")
@login_required
def index():
    db = get_db()
    media = db.execute(
        """SELECT m.id, m.title, m.relative_path, m.width, m.height, m.duration_seconds,
                  ts.name AS series_name, ss.season_number, ep.episode_number
           FROM movie m
           LEFT JOIN series_episode ep ON ep.relative_path=m.relative_path
           LEFT JOIN tv_series ts ON ts.id=ep.series_id
           LEFT JOIN series_season ss ON ss.id=ep.season_id
           WHERE m.present=1 ORDER BY COALESCE(ts.name, m.title) COLLATE NOCASE LIMIT 1500"""
    ).fetchall()
    jobs = _load_jobs(db)
    return render_template("transcodes.html", media=media, jobs=jobs, profiles=PROFILES)


@bp.post("/jobs")
@login_required
def create_job():
    db = get_db()
    try:
        movie_id = int(request.form.get("movie_id", ""))
    except (TypeError, ValueError):
        flash("Dönüştürülecek video seçin.", "error")
        return redirect(url_for("transcodes.index"))
    preset = request.form.get("preset", "")
    if preset not in PROFILES:
        flash("Dönüştürme profili geçersiz.", "error")
        return redirect(url_for("transcodes.index"))
    movie = db.execute(
        "SELECT id, title, relative_path, duration_seconds FROM movie WHERE id=? AND present=1",
        (movie_id,),
    ).fetchone()
    if not movie:
        flash("Video kütüphanede bulunamadı.", "error")
        return redirect(url_for("transcodes.index"))
    try:
        root, source = _media_paths(movie["relative_path"])
        if not source.is_file() or source.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("Kaynak video açılamıyor veya biçimi desteklenmiyor.")
        available = shutil.disk_usage(root).free
        if available < 1024 * 1024 * 1024:
            raise ValueError("Dönüştürme çıktısı için ana sunucuda en az 1 GiB boş alan gerekli.")
    except (OSError, ValueError) as error:
        flash(str(error), "error")
        return redirect(url_for("transcodes.index"))

    server_id = _choose_server(db)
    cursor = db.execute(
        """INSERT INTO transcode_job
           (movie_id, source_path, preset, status, duration_seconds, worker_server_id)
           VALUES (?, ?, ?, 'queued', ?, ?)""",
        (movie["id"], movie["relative_path"], preset, movie["duration_seconds"], server_id),
    )
    job_id = cursor.lastrowid
    output_name = f"{job_id}_{secure_filename(Path(movie['relative_path']).stem)}_{preset}.mp4"
    output_path = (Path("_transcoded") / output_name).as_posix()
    db.execute("UPDATE transcode_job SET output_path=? WHERE id=?", (output_path, job_id))
    db.commit()
    if server_id:
        flash("Dönüştürme işi çevrimiçi denge sunucusuna atandı.", "success")
    else:
        flash("Dönüştürme işi ana sunucu kuyruğuna eklendi.", "success")
        ensure_worker(current_app._get_current_object())
    return redirect(url_for("transcodes.index"))


@bp.post("/jobs/<int:job_id>/cancel")
@login_required
def cancel_job(job_id):
    db = get_db()
    row = db.execute("SELECT status FROM transcode_job WHERE id=?", (job_id,)).fetchone()
    if not row:
        flash("Dönüştürme işi bulunamadı.", "error")
    elif row["status"] == "queued":
        db.execute(
            """UPDATE transcode_job SET status='cancelled', cancel_requested=1,
               error='Kullanıcı tarafından iptal edildi.', updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND status='queued'""",
            (job_id,),
        )
        db.commit()
        flash("Dönüştürme işi iptal edildi.", "info")
    elif row["status"] == "processing":
        db.execute(
            "UPDATE transcode_job SET cancel_requested=1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (job_id,),
        )
        db.commit()
        flash("İptal isteği gönderildi.", "info")
    return redirect(url_for("transcodes.index"))


@bp.get("/api/agent/transcodes/claim")
@csrf.exempt
def agent_claim():
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    db = get_db()
    row = db.execute(
        """SELECT * FROM transcode_job
           WHERE status='queued' AND worker_server_id=?
           ORDER BY id LIMIT 1""",
        (server["id"],),
    ).fetchone()
    if not row:
        return jsonify(job=None)
    changed = db.execute(
        """UPDATE transcode_job SET status='processing', attempts=attempts+1,
           started_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND status='queued' AND worker_server_id=?""",
        (row["id"], server["id"]),
    ).rowcount
    db.commit()
    if not changed:
        return jsonify(job=None)
    result = dict(row)
    result["status"] = "processing"
    return jsonify(job=result)


@bp.get("/api/agent/transcodes/<int:job_id>/input")
@csrf.exempt
def agent_input(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT source_path FROM transcode_job
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(error="Dönüştürme işi bu ajana ait değil."), 404
    try:
        _root, source = _media_paths(row["source_path"])
        if not source.is_file():
            return jsonify(error="Kaynak video bulunamadı."), 404
        return send_file(source, conditional=True, as_attachment=False)
    except (OSError, ValueError) as error:
        return jsonify(error=str(error)[:300]), 400


@bp.get("/api/agent/transcodes/<int:job_id>/control")
@csrf.exempt
def agent_control(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT status, cancel_requested, pause_requested FROM transcode_job
           WHERE id=? AND worker_server_id=?""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(active=False, status="reassigned")
    return jsonify(
        active=row["status"] == "processing",
        status=row["status"],
        cancel_requested=bool(row["cancel_requested"]),
        pause_requested=bool(row["pause_requested"]),
    )


@bp.post("/api/agent/transcodes/<int:job_id>/progress")
@csrf.exempt
def agent_progress(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    payload = request.get_json(silent=True) or {}
    try:
        progress = max(0.0, min(99.0, float(payload.get("progress", 0))))
    except (TypeError, ValueError):
        return jsonify(error="İlerleme değeri geçersiz."), 400
    db = get_db()
    changed = db.execute(
        """UPDATE transcode_job SET progress=?, updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (progress, job_id, server["id"]),
    ).rowcount
    db.commit()
    return (jsonify(ok=True) if changed else (jsonify(error="İş etkin değil."), 409))


@bp.post("/api/agent/transcodes/<int:job_id>/chunks")
@csrf.exempt
def agent_chunk(job_id):
    from .balance import _agent_from_request
    from .balance import MAX_CHUNK_BYTES
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT output_path FROM transcode_job
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(error="İş bu ajana ait değil."), 409
    if request.content_length is None or request.content_length > MAX_CHUNK_BYTES:
        return jsonify(error="Dosya parçası boyutu geçersiz."), 413
    try:
        offset = int(request.headers.get("X-Chunk-Offset", ""))
        total = int(request.headers.get("X-Chunk-Total", ""))
    except (TypeError, ValueError):
        return jsonify(error="Dosya aktarım bilgisi eksik."), 400
    if offset < 0 or total <= 0 or total > 100 * 1024**3 or offset >= total:
        return jsonify(error="Dosya aktarım bilgisi geçersiz."), 400
    data = request.get_data(cache=False)
    if not data or len(data) > MAX_CHUNK_BYTES or offset + len(data) > total:
        return jsonify(error="Dosya parçası geçersiz."), 400
    root, _source = _media_paths(row["output_path"])
    target_dir = (root / row["output_path"]).parent
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f".selo-transcode-{job_id}.part"
    if offset == 0:
        mode = "wb"
    else:
        try:
            if target.stat().st_size != offset:
                return jsonify(error="Dosya parçası sırası tutmuyor."), 409
        except OSError:
            return jsonify(error="Önceki dosya parçası bulunamadı."), 409
        mode = "ab"
    with target.open(mode) as output:
        output.write(data)
        output.flush()
    return jsonify(ok=True, received=offset + len(data), total=total)


@bp.post("/api/agent/transcodes/<int:job_id>/finish")
@csrf.exempt
def agent_finish(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    payload = request.get_json(silent=True) or {}
    try:
        size = int(payload.get("size", 0))
    except (TypeError, ValueError):
        return jsonify(error="Dosya boyutu geçersiz."), 400
    row = get_db().execute(
        """SELECT output_path FROM transcode_job
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).fetchone()
    if not row or size <= 0:
        return jsonify(error="İş veya dosya boyutu geçersiz."), 409
    root, _source = _media_paths(row["output_path"])
    staged = (root / row["output_path"]).parent / f".selo-transcode-{job_id}.part"
    if not staged.is_file() or staged.stat().st_size != size:
        return jsonify(error="Aktarılan dosyanın boyutu uyuşmuyor."), 409
    try:
        _finalize_output(current_app._get_current_object(), job_id, staged, server["id"])
    except Exception as error:
        current_app.logger.exception("Transcode job %s finalization failed.", job_id)
        return jsonify(error=str(error)[:400]), 500
    return jsonify(ok=True, status="completed")




@bp.post("/api/agent/transcodes/<int:job_id>/cancelled")
@csrf.exempt
def agent_cancelled(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    db = get_db()
    changed = db.execute(
        """UPDATE transcode_job SET status='cancelled', cancel_requested=1,
           error='Kullanıcı tarafından iptal edildi.', updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).rowcount
    db.commit()
    return jsonify(ok=True) if changed else (jsonify(error="İş etkin değil."), 409)

@bp.post("/api/agent/transcodes/<int:job_id>/fail")
@csrf.exempt
def agent_fail(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    payload = request.get_json(silent=True) or {}
    error = str(payload.get("error") or "Dönüştürme ajanında hata oluştu.")[:1000]
    db = get_db()
    changed = db.execute(
        """UPDATE transcode_job SET status='queued', worker_server_id=NULL, progress=0,
           error='Denge sunucusunda hata; ana sunucuda yeniden deneniyor.',
           error_report=?, updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (error, job_id, server["id"]),
    ).rowcount
    db.commit()
    return jsonify(ok=True, status="queued_on_main") if changed else (jsonify(error="İş etkin değil."), 409)


def _local_process(app, row):
    job_id = row["id"]
    db = get_db()
    root, source = _media_paths(row["source_path"])
    output = root / row["output_path"]
    output.parent.mkdir(parents=True, exist_ok=True)
    staged = output.parent / f".selo-transcode-{job_id}.work.mp4"
    process = None
    try:
        process = subprocess.Popen(
            _ffmpeg_command(source, staged, row["preset"]),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        progress_value = None
        last_update = 0.0
        for line in iter(process.stdout.readline, ""):
            if line.startswith("out_time_ms=") and row["duration_seconds"]:
                try:
                    progress_value = float(line.split("=", 1)[1]) / 1_000_000 / row["duration_seconds"] * 100
                except ValueError:
                    pass
            if progress_value is not None and time.monotonic() - last_update > 3:
                _update_progress(db, job_id, progress_value)
                last_update = time.monotonic()
            control = db.execute(
                "SELECT cancel_requested FROM transcode_job WHERE id=?", (job_id,)
            ).fetchone()
            if control and control["cancel_requested"]:
                process.terminate()
                process.wait(timeout=10)
                db.execute(
                    """UPDATE transcode_job SET status='cancelled', error='Kullanıcı tarafından iptal edildi.',
                       updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (job_id,),
                )
                db.commit()
                staged.unlink(missing_ok=True)
                return
        exit_code = process.wait()
        if exit_code or not staged.is_file():
            raise RuntimeError("FFmpeg yerel dönüştürme işlemini tamamlayamadı.")
        _finalize_output(app, job_id, staged, None)
    except Exception as error:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        staged.unlink(missing_ok=True)
        db.execute(
            """UPDATE transcode_job SET status='failed', error=?, error_report=?,
               completed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (str(error)[:500], str(error)[:1000], job_id),
        )
        db.commit()


def _worker_loop(app):
    global _worker_running
    try:
        while True:
            with app.app_context():
                db = get_db()
                row = db.execute(
                    """SELECT * FROM transcode_job WHERE status='queued'
                       AND worker_server_id IS NULL ORDER BY id LIMIT 1"""
                ).fetchone()
                if not row:
                    return
                changed = db.execute(
                    """UPDATE transcode_job SET status='processing', attempts=attempts+1,
                       started_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND status='queued' AND worker_server_id IS NULL""",
                    (row["id"],),
                ).rowcount
                db.commit()
                if not changed:
                    continue
                _local_process(app, row)
    finally:
        with _worker_lock:
            _worker_running = False


def ensure_worker(app):
    global _worker_running
    with _worker_lock:
        if _worker_running:
            return
        _worker_running = True
        threading.Thread(target=_worker_loop, args=(app,), daemon=True, name="selo-transcode-worker").start()


