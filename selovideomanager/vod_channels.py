import fcntl
import json
import hashlib
import hmac
import ipaddress
import tarfile
import os
import re
import shutil
import sys
import sqlite3
import subprocess
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from fractions import Fraction
from secrets import token_urlsafe

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_from_directory, url_for
from flask_login import login_required

from flask import Response, jsonify
from . import vod_hls, vod_health
from . import get_db, csrf
from .movies import _media_root

bp = Blueprint("vod_channels", __name__, url_prefix="/vod-channels")

_worker_guard = threading.Lock()
_worker_started = False
_monitor_thread = None
_monitor_state = {"error": "", "role": "starting"}
_processes = {}
_retry_after = {}
_started_at = {}
_copy_mode = {}
_builds = {}


def init_db(app):
    database = Path(app.config["DATABASE_PATH"])
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS live_channel_category (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS vod_live_channel (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                profile_id INTEGER NOT NULL REFERENCES transcode_profile(id) ON DELETE RESTRICT,
                live_category_id INTEGER REFERENCES live_channel_category(id) ON DELETE SET NULL,
                access_token TEXT NOT NULL UNIQUE,
                is_enabled INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS vod_live_channel_item (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL REFERENCES vod_live_channel(id) ON DELETE CASCADE,
                movie_id INTEGER NOT NULL REFERENCES movie(id) ON DELETE CASCADE,
                position INTEGER NOT NULL DEFAULT 0,
                UNIQUE(channel_id, movie_id)
            )"""
        )
        channel_columns = {row[1] for row in connection.execute("PRAGMA table_info(vod_live_channel)").fetchall()}
        if "stream_server_id" not in channel_columns:
            connection.execute("ALTER TABLE vod_live_channel ADD COLUMN stream_server_id INTEGER")
        if "origin_ready_revision" not in channel_columns:
            connection.execute("ALTER TABLE vod_live_channel ADD COLUMN origin_ready_revision INTEGER NOT NULL DEFAULT -1")
        if "origin_error" not in channel_columns:
            connection.execute("ALTER TABLE vod_live_channel ADD COLUMN origin_error TEXT NOT NULL DEFAULT ''")
        if "enabled_at" not in channel_columns:
            connection.execute("ALTER TABLE vod_live_channel ADD COLUMN enabled_at TEXT")
        if "stream_revision" not in channel_columns:
            connection.execute("ALTER TABLE vod_live_channel ADD COLUMN stream_revision INTEGER NOT NULL DEFAULT 0")
        connection.execute("CREATE TABLE IF NOT EXISTS vod_channel_cleanup (channel_id INTEGER PRIMARY KEY)")
        vod_health.init_db(connection)
        if "live_category_id" not in channel_columns:
            connection.execute(
                "ALTER TABLE vod_live_channel ADD COLUMN live_category_id INTEGER REFERENCES live_channel_category(id) ON DELETE SET NULL"
            )
        connection.execute(
            "INSERT OR IGNORE INTO live_channel_category(name) VALUES ('Genel')"
        )
        general_id = connection.execute(
            "SELECT id FROM live_channel_category WHERE name='Genel'"
        ).fetchone()[0]
        connection.execute(
            "UPDATE vod_live_channel SET live_category_id=? WHERE live_category_id IS NULL",
            (general_id,),
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_vod_live_item_order ON vod_live_channel_item(channel_id, position, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_vod_live_category ON vod_live_channel(live_category_id)"
        )


def _stream_servers(db):
    return db.execute(
        """SELECT id, name, ssh_host, last_version, last_seen_at FROM balance_server
           WHERE agent_enabled=1 AND agent_token_hash!='' AND ssh_host!=''
           ORDER BY name COLLATE NOCASE"""
    ).fetchall()


def _selected_stream_server(db, value):
    if str(value or "main") == "main":
        return None
    try:
        server_id = int(value)
    except (TypeError, ValueError):
        raise ValueError("Yayın sunucusu seçimi geçersiz.")
    if not any(row["id"] == server_id for row in _stream_servers(db)):
        raise ValueError("Seçilen balance sunucusunda etkin ajan bulunamadı.")
    return server_id


def _channel_output_dir(channel_id):
    root = _media_root().resolve()
    target = (root / "_vod_channels" / str(int(channel_id))).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Kanal çıktı yolu medya kök klasörünün dışına çıkamaz.")
    return root, target


def _selected_profile_videos(db, profile_id):
    return db.execute(
        """SELECT m.id, m.title, m.relative_path, m.duration_seconds, m.width, m.height,
                  m.file_size, m.container
           FROM transcode_profile p
           JOIN vod_channel_category c ON c.transcode_profile_id=p.id
           JOIN vod_channel_category_video v ON v.category_id=c.id
           JOIN movie m ON m.id=v.movie_id
           WHERE p.id=? AND m.present=1
           ORDER BY m.title COLLATE NOCASE, m.id""",
        (profile_id,),
    ).fetchall()


def _channel_videos(db, channel_id):
    return db.execute(
        """SELECT m.id, m.title, m.relative_path, m.duration_seconds, m.width, m.height,
                  m.file_size, m.container
           FROM vod_live_channel_item i
           JOIN vod_live_channel ch ON ch.id=i.channel_id
           JOIN vod_channel_category c ON c.transcode_profile_id=ch.profile_id
           JOIN vod_channel_category_video v ON v.category_id=c.id AND v.movie_id=i.movie_id
           JOIN movie m ON m.id=i.movie_id
           WHERE i.channel_id=? AND m.present=1
           ORDER BY i.position, i.id""",
        (channel_id,),
    ).fetchall()


def _playlist_text(root, videos):
    lines = ["ffconcat version 1.0"]
    for row in videos:
        source = (root / row["relative_path"]).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            continue
        safe_path = str(source).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{safe_path}'")
    return "\n".join(lines) + "\n"


def _stop_process(channel_id):
    # Only the elected monitor owns and reaps FFmpeg processes.
    entry = _processes.pop(int(channel_id), None)
    _started_at.pop(int(channel_id), None)
    _copy_mode.pop(int(channel_id), None)
    if not entry:
        return
    process, log_handle, _revision, _position = entry
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    log_handle.close()


def _set_error(db, channel_id, message):
    db.execute(
        "UPDATE vod_live_channel SET last_error=? WHERE id=?",
        (str(message)[:800], channel_id),
    )
    db.commit()


def _probe_source(source):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    streams = json.loads(result.stdout).get("streams", [])
    video = next((v for v in streams if v.get("codec_type") == "video"
                  and not v.get("disposition", {}).get("attached_pic")), None)
    if not video:
        raise ValueError("Kaynak dosyada oynatılabilir video akışı bulunamadı.")
    audio = next((v for v in streams if v.get("codec_type") == "audio"), {})
    if video.get("codec_name") not in {"h264", "hevc"}:
        raise ValueError("HLS için H.264 veya H.265 transcode çıktısı seçin. Kanal yeniden kodlama yapmaz.")
    if audio and audio.get("codec_name") != "aac":
        raise ValueError("HLS için AAC ses içeren transcode çıktısı seçin. Kanal yeniden kodlama yapmaz.")
    def duration(stream):
        try:
            return float(stream["duration"])
        except (KeyError, TypeError, ValueError):
            return None
    video_seconds, audio_seconds = duration(video), duration(audio)
    try:
        frames = int(video.get("nb_frames", ""))
    except (ValueError, TypeError):
        frames = None
    if (frames is not None and frames < 2) or (video_seconds is not None and video_seconds <= 0):
        raise ValueError("Video izi eksik. Videoyu Dönüştürme sayfasında yeniden hazırlayın.")
    if video_seconds is not None and audio_seconds is not None and audio_seconds > 10:
        if audio_seconds - video_seconds > 10 and video_seconds < audio_seconds * 0.9:
            raise ValueError("Video izi sesten önce bitiyor. Videoyu Dönüştürme sayfasında yeniden hazırlayın.")
    return video, audio


def _stream_signature(video, audio):
    return (video.get("codec_name"), audio.get("codec_name"),
            str(audio.get("sample_rate", "")), str(audio.get("channels", "")))


def _copy_hls_command(source, video, audio, stage, revision, position, output):
    # Package the already-transcoded streams. No filters, encoders or original backups.
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-xerror",
               "-loglevel", "info", "-progress", str(output / ("prepare_" + str(revision) + ".progress")),
               "-i", str(source), "-map", "0:" + str(video["index"])]
    if audio:
        command += ["-map", "0:" + str(audio["index"])]
    command += ["-sn", "-dn", "-c", "copy", "-bsf:v",
                "h264_mp4toannexb" if video["codec_name"] == "h264" else "hevc_mp4toannexb",
                "-f", "hls", "-hls_time", "6", "-hls_list_size", "0",
                "-hls_playlist_type", "event", "-hls_flags", "temp_file",
                "-hls_segment_filename", str(stage / ("segment_" + str(revision) + "_" + str(position) + "_%06d.ts")),
                str(stage / ("part_" + str(position) + ".m3u8"))]
    return command


def _launch_part(channel_id, build):
    position = build["position"]
    source = build["sources"][position]
    video, audio = build["streams"][position]
    stage = build["stage"]
    revision = build["revision"]
    command = _copy_hls_command(source, video, audio, stage, revision, position, build["output"])
    copy_video = True
    log_handle = (build["output"] / "ffmpeg.log").open("ab", buffering=0)
    try:
        runner = [sys.executable, "-m", "selovideomanager.vod_ffmpeg_runner", str(os.getpid()), *command]
        process = subprocess.Popen(runner, stdin=subprocess.DEVNULL, stdout=log_handle,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    except Exception:
        log_handle.close()
        raise
    _processes[channel_id] = (process, log_handle, revision, position)
    _started_at[channel_id] = time.monotonic()
    _copy_mode[channel_id] = copy_video


def _start_process(app, channel_id, position=0, reset=True):
    with app.app_context():
        db = get_db()
        channel = db.execute("SELECT id, profile_id, is_enabled, stream_revision FROM vod_live_channel WHERE id=?",
                             (channel_id,)).fetchone()
        if not channel or not channel["is_enabled"]:
            return
        try:
            root, output = _channel_output_dir(channel_id)
            revision = channel["stream_revision"]
            schedule = vod_hls.load_schedule(output, revision)
            if schedule:
                return
            sources, streams = [], []
            signature = None
            for video in _channel_videos(db, channel_id):
                source = (root / video["relative_path"]).resolve()
                if not source.is_relative_to(root) or not source.is_file():
                    raise FileNotFoundError("Profil videosu bulunamadı: " + video["title"])
                if source in sources:
                    continue
                try:
                    video_stream, audio_stream = _probe_source(source)
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    raise ValueError(video["title"] + ": " + str(exc)) from exc
                current_signature = _stream_signature(video_stream, audio_stream)
                if signature is not None and current_signature != signature:
                    raise ValueError("Liste videolarının video ve ses biçimleri aynı olmalı. "
                                     "Uyumsuz videoyu aynı transcode profiliyle hazırlayın: " + video["title"])
                signature = current_signature
                sources.append(source)
                streams.append((video_stream, audio_stream))
            if not sources:
                raise ValueError("Yayın için video bulunamadı.")
            output.mkdir(parents=True, exist_ok=True)
            stage = output / (".build_" + str(revision))
            if stage.exists():
                shutil.rmtree(stage)
            stage.mkdir()
            _builds[channel_id] = {"stage": stage, "output": output, "revision": revision,
                                   "sources": sources, "streams": streams, "position": 0, "segments": []}
            _launch_part(channel_id, _builds[channel_id])
            _set_error(db, channel_id, "")
        except Exception as exc:
            _builds.pop(channel_id, None)
            _set_error(db, channel_id, exc)
            _retry_after[channel_id] = time.monotonic() + 60


def _reconcile(app, db, channels):
    for channel_id, entry in list(_processes.items()):
        process, _handle, revision, position = entry
        if channel_id not in channels or revision != channels[channel_id]:
            _stop_process(channel_id)
            _builds.pop(channel_id, None)
            _retry_after.pop(channel_id, None)
            continue
        if process.poll() is None:
            continue
        result = process.returncode
        _stop_process(channel_id)
        build = _builds.get(channel_id)
        try:
            if result != 0 or not build:
                raise RuntimeError("HLS hazırlama başarısız. FFmpeg günlüğünü kontrol edin. Kod " + str(result))
            build["segments"].extend(vod_hls.read_part(build["stage"], revision, position))
            build["position"] += 1
            if build["position"] < len(build["sources"]):
                _launch_part(channel_id, build)
            else:
                vod_hls.write_schedule(build["stage"], build["output"], revision, build["segments"])
                _builds.pop(channel_id, None)
                _set_error(db, channel_id, "")
        except Exception as exc:
            _builds.pop(channel_id, None)
            _set_error(db, channel_id, exc)
            _retry_after[channel_id] = time.monotonic() + 60
    for channel_id in channels:
        if channel_id not in _processes and time.monotonic() >= _retry_after.get(channel_id, 0):
            _start_process(app, channel_id)


def _monitor_status_path(app):
    return Path(app.config["DATABASE_PATH"]).parent / ".vod-monitor-status.json"


def _write_monitor_status(app, error=""):
    path = _monitor_status_path(app)
    temporary = path.with_name(path.name + "." + str(os.getpid()) + ".tmp")
    try:
        temporary.write_text(json.dumps({
            "pid": os.getpid(), "updated": time.time(), "error": str(error)[:800],
            "channels": len(_processes),
            "processes": {
                str(channel_id): {
                    "pid": entry[0].pid, "mode": "copy" if _copy_mode.get(channel_id) else "unknown",
                    "age": max(0, int(time.monotonic() - _started_at.get(channel_id, time.monotonic()))),
                    "position": entry[3],
                }
                for channel_id, entry in _processes.items()
            },
        }), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        app.logger.exception("VOD izleyici durumu yazılamadı")


def _monitor(app, stop_event=None):
    # Only the lock holder supervises streams across Gunicorn workers.
    lock_path = Path(app.config["DATABASE_PATH"]).parent / ".vod-monitor.lock"
    while stop_event is None or not stop_event.is_set():
        try:
            with lock_path.open("a") as lease:
                owned = False
                while stop_event is None or not stop_event.is_set():
                    try:
                        if not owned:
                            try:
                                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                                owned = True
                                _monitor_state.update(role="owner", error="")
                            except BlockingIOError:
                                _monitor_state.update(role="standby", error="")
                                if stop_event:
                                    stop_event.wait(2)
                                else:
                                    time.sleep(2)
                                continue
                        with app.app_context():
                            db = get_db()
                            active = db.execute(
                                "SELECT id, stream_revision, stream_server_id FROM vod_live_channel WHERE is_enabled=1"
                            ).fetchall()
                            channels = {int(row["id"]): row["stream_revision"] for row in active}
                            _reconcile(app, db, channels)
                            vod_health.tick(db, active, _channel_output_dir, _origin_request, _builds)
                            for row in db.execute("SELECT channel_id FROM vod_channel_cleanup").fetchall():
                                channel_id = int(row["channel_id"])
                                if channel_id in _processes:
                                    continue
                                try:
                                    _root, output_dir = _channel_output_dir(channel_id)
                                    if output_dir.exists():
                                        shutil.rmtree(output_dir)
                                    db.execute("DELETE FROM vod_channel_cleanup WHERE channel_id=?", (channel_id,))
                                    db.commit()
                                except OSError:
                                    app.logger.exception("VOD kanal HLS klasörü temizlenemedi")
                        _monitor_state.update(role="owner", error="")
                        _write_monitor_status(app)
                    except Exception as exc:
                        _monitor_state["error"] = str(exc)
                        if owned:
                            _write_monitor_status(app, exc)
                        app.logger.exception("VOD kanal izleyicisi hata verdi")
                    if stop_event:
                        stop_event.wait(2)
                    else:
                        time.sleep(2)
                if owned:
                    for channel_id in list(_processes):
                        _stop_process(channel_id)
        except OSError as exc:
            _monitor_state.update(role="error", error=str(exc))
            app.logger.exception("VOD izleyici kilidi açılamadı")
            if stop_event:
                stop_event.wait(2)
            else:
                time.sleep(2)


def ensure_worker(app):
    global _worker_started, _monitor_thread
    with _worker_guard:
        if _worker_started:
            return
        thread = threading.Thread(target=_monitor, args=(app,), name="vod-channel-monitor", daemon=True)
        _monitor_thread = thread
        thread.start()
        _worker_started = True


def _profile_map(db):
    rows = db.execute(
        """SELECT p.id, p.name,
                  (SELECT COUNT(*) FROM vod_channel_category_video v
                   JOIN vod_channel_category c ON c.id=v.category_id
                   WHERE c.transcode_profile_id=p.id) AS video_count
           FROM transcode_profile p ORDER BY p.name COLLATE NOCASE"""
    ).fetchall()
    return [dict(row) for row in rows]


@bp.get("/categories")
@login_required
def categories():
    rows = get_db().execute(
        """SELECT c.id, c.name, c.created_at, COUNT(ch.id) AS channel_count
           FROM live_channel_category c
           LEFT JOIN vod_live_channel ch ON ch.live_category_id=c.id
           GROUP BY c.id ORDER BY c.name COLLATE NOCASE"""
    ).fetchall()
    return render_template("vod_channel_categories.html", categories=rows)


@bp.post("/categories")
@login_required
def create_category():
    db = get_db()
    name = request.form.get("name", "").strip()
    if not name or len(name) > 80:
        flash("Kategori adı 1–80 karakter olmalıdır.", "error")
    else:
        try:
            db.execute("INSERT INTO live_channel_category(name) VALUES(?)", (name,))
            db.commit()
            flash(f"“{name}” VOD Channels kategorisi oluşturuldu.", "success")
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Bu VOD Channels kategori adı zaten kullanılıyor.", "error")
    return redirect(url_for("vod_channels.categories"))


@bp.post("/categories/<int:category_id>/edit")
@login_required
def edit_category(category_id):
    db = get_db()
    name = request.form.get("name", "").strip()
    if not name or len(name) > 80:
        flash("Kategori adı 1–80 karakter olmalıdır.", "error")
    else:
        try:
            changed = db.execute(
                "UPDATE live_channel_category SET name=? WHERE id=?", (name, category_id)
            ).rowcount
            if not changed:
                raise ValueError("VOD Channels kategorisi bulunamadı.")
            db.commit()
            flash("VOD Channels kategorisi güncellendi.", "success")
        except ValueError as error:
            db.rollback()
            flash(str(error), "error")
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Bu VOD Channels kategori adı zaten kullanılıyor.", "error")
    return redirect(url_for("vod_channels.categories"))


@bp.post("/categories/<int:category_id>/delete")
@login_required
def delete_category(category_id):
    db = get_db()
    category = db.execute(
        "SELECT id, name FROM live_channel_category WHERE id=?", (category_id,)
    ).fetchone()
    if not category:
        flash("VOD Channels kategorisi bulunamadı.", "error")
    elif category["name"].casefold() == "genel":
        flash("Varsayılan Genel kategorisi silinemez.", "error")
    else:
        general = db.execute(
            "SELECT id FROM live_channel_category WHERE name='Genel'"
        ).fetchone()
        if not general:
            db.execute("INSERT INTO live_channel_category(name) VALUES('Genel')")
            general_id = db.execute(
                "SELECT id FROM live_channel_category WHERE name='Genel'"
            ).fetchone()[0]
        else:
            general_id = general["id"]
        db.execute(
            "UPDATE vod_live_channel SET live_category_id=? WHERE live_category_id=?",
            (general_id, category_id),
        )
        db.execute("DELETE FROM live_channel_category WHERE id=?", (category_id,))
        db.commit()
        flash(f"“{category['name']}” silindi; kanallar Genel kategorisine taşındı.", "success")
    return redirect(url_for("vod_channels.categories"))


def _playback_info(db, channel_id, output, revision):
    schedule = vod_hls.load_schedule(output, revision)
    if not schedule:
        return None
    try:
        position = vod_hls.playback_position(schedule)
        root = _media_root().resolve()
        videos, seen = [], set()
        for row in _channel_videos(db, channel_id):
            source = (root / row["relative_path"]).resolve()
            if source not in seen:
                seen.add(source)
                videos.append(row)
        index = position["position"]
        count = sum(1 for segment in schedule["segments"] if segment.get("boundary"))
        if not videos or count != len(videos) or index >= len(videos):
            return None
        return {
            "current": videos[index]["title"],
            "next": videos[(index + 1) % len(videos)]["title"],
            "elapsed": round(position["elapsed"]),
            "duration": round(position["duration"]),
        }
    except (OSError, ValueError, TypeError, KeyError):
        return None


@bp.get("/health-history")
@login_required
def health_history():
    db = get_db()
    channel_id = request.args.get("channel_id", type=int)
    state = request.args.get("state", "")
    period = request.args.get("period", "7")
    if state not in ("", "healthy", "error", "preparing", "recovery", "started", "stopped"):
        state = ""
    if period not in ("7", "30", "all"):
        period = "7"
    clauses, params = [], []
    if channel_id is not None:
        clauses.append("e.channel_id=?")
        params.append(channel_id)
    if state:
        clauses.append("e.state=?")
        params.append(state)
    if period != "all":
        clauses.append("e.created_at >= datetime('now', ?)")
        params.append("-" + period + " days")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    total = db.execute("SELECT COUNT(*) FROM vod_health_event e JOIN vod_live_channel ch ON ch.id=e.channel_id" + where, params).fetchone()[0]
    page_size = 50
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(pages, max(1, request.args.get("page", 1, type=int) or 1))
    events = db.execute(
        "SELECT e.*, ch.name AS channel_name FROM vod_health_event e "
        "JOIN vod_live_channel ch ON ch.id=e.channel_id" + where +
        " ORDER BY e.id DESC LIMIT ? OFFSET ?", params + [page_size, (page - 1) * page_size]
    ).fetchall()
    channels = db.execute("SELECT id,name FROM vod_live_channel ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("vod_health_history.html", events=events, channels=channels,
                           channel_id=channel_id, state=state, period=period,
                           page=page, pages=pages, total=total)


@bp.get("/api/health-alerts")
@login_required
def health_alerts():
    db = get_db()
    health = vod_health.summaries(db)
    names = {row["id"]: row["name"] for row in db.execute("SELECT id,name FROM vod_live_channel")}
    alerts = [{"id": cid, "name": names.get(cid, "Kanal"), "state": item["state"],
               "detail": item["detail"], "checked_at": item["checked_at"],
               "url": url_for("vod_channels.edit", channel_id=cid) + "#vod-health-section"}
              for cid, item in health.items() if item["state"] in ("error", "stale")]
    alerts.sort(key=lambda item: (item["state"] != "error", item["name"].casefold()))
    response = jsonify(total=len(alerts), alerts=alerts[:10])
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/table-status")
@login_required
def table_status():
    db = get_db()
    rows = db.execute(
        """SELECT ch.id, ch.stream_revision, ch.is_enabled,
                  (SELECT COUNT(*) FROM media_user_stream_session ss WHERE ss.media_type='live'
                   AND ss.media_id=ch.id AND datetime(ss.last_seen_at)>=datetime('now','-2 minutes')) AS clients
           FROM vod_live_channel ch"""
    ).fetchall()
    result = {}
    health = vod_health.summaries(db)
    for row in rows:
        playback = None
        if row["is_enabled"]:
            try:
                _root, output = _channel_output_dir(row["id"])
                playback = _playback_info(db, row["id"], output, row["stream_revision"])
            except (OSError, ValueError):
                pass
        result[row["id"]] = {"clients": row["clients"], "playback": playback,
                             "health": health.get(row["id"])}
    response = jsonify(channels=result)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/<int:channel_id>/playback")
@login_required
def channel_playback_status(channel_id):
    db = get_db()
    channel = db.execute(
        """SELECT id, is_enabled, stream_revision, stream_server_id, origin_ready_revision,
                  origin_error, last_error, enabled_at FROM vod_live_channel WHERE id=?""", (channel_id,),
    ).fetchone()
    if not channel:
        abort(404)
    playback, state, error = None, "stopped", ""
    if channel["is_enabled"]:
        error = channel["origin_error"] or channel["last_error"] or ""
        if error:
            state = "error"
        elif channel["stream_server_id"] and channel["origin_ready_revision"] != channel["stream_revision"]:
            state = "preparing"
        else:
            try:
                _root, output = _channel_output_dir(channel_id)
                playback = _playback_info(db, channel_id, output, channel["stream_revision"])
            except (OSError, ValueError):
                playback = None
            state = "live" if playback else "preparing"
    if channel["stream_server_id"]:
        server = db.execute(
            """SELECT name, agent_enabled,
                      CAST(strftime('%s','now') AS INTEGER) - CAST(strftime('%s',last_seen_at) AS INTEGER) AS age
               FROM balance_server WHERE id=?""", (channel["stream_server_id"],),
        ).fetchone()
        age = max(0, int(server["age"])) if server and server["age"] is not None else None
        server_status = {
            "kind": "balance", "name": server["name"] if server else "Sunucu bulunamadı",
            "online": bool(server and server["agent_enabled"] and age is not None and age <= 45),
            "last_seen_seconds": age,
            "segments_ready": bool(channel["is_enabled"] and
                                   channel["origin_ready_revision"] == channel["stream_revision"]),
        }
    else:
        server_status = {"kind": "main", "name": "Ana sunucu", "online": True,
                         "last_seen_seconds": None, "segments_ready": state == "live"}
    health = vod_health.status(db, channel_id)
    if not channel["is_enabled"]:
        health["current"] = None
    elif health["current"]:
        revision = db.execute("SELECT revision FROM vod_health_state WHERE channel_id=?", (channel_id,)).fetchone()
        if not revision or revision["revision"] != channel["stream_revision"]:
            health["current"] = None
    elapsed = db.execute(
        "SELECT MAX(0, CAST(strftime('%s','now') AS INTEGER)-CAST(strftime('%s',?) AS INTEGER))",
        (channel["enabled_at"],),
    ).fetchone()[0] if channel["is_enabled"] and channel["enabled_at"] else 0
    response = jsonify(state=state, playback=playback, error=error, server=server_status,
                       health=health, uptime_seconds=elapsed or 0)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/playback")
@login_required
def playback_status():
    db = get_db()
    channels = db.execute(
        "SELECT id, stream_revision FROM vod_live_channel WHERE is_enabled=1"
    ).fetchall()
    result = {}
    for channel in channels:
        try:
            _root, output = _channel_output_dir(channel["id"])
            result[channel["id"]] = _playback_info(db, channel["id"], output, channel["stream_revision"])
        except (OSError, ValueError):
            result[channel["id"]] = None
    response = jsonify(channels=result)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("")
@login_required
def index():
    db = get_db()
    channels = db.execute(
        """SELECT ch.*, p.name AS profile_name, p.settings_json AS profile_settings, c.name AS category_name,
                  bs.name AS stream_server_name,
                  (SELECT COUNT(*) FROM media_user_stream_session ss WHERE ss.media_type='live'
                   AND ss.media_id=ch.id AND datetime(ss.last_seen_at)>=datetime('now','-2 minutes')) AS client_count,
                  (SELECT COUNT(*) FROM vod_live_channel_item i
                   WHERE i.channel_id=ch.id) AS video_count
           FROM vod_live_channel ch JOIN transcode_profile p ON p.id=ch.profile_id
           LEFT JOIN live_channel_category c ON c.id=ch.live_category_id
           LEFT JOIN balance_server bs ON bs.id=ch.stream_server_id
           ORDER BY ch.name COLLATE NOCASE"""
    ).fetchall()
    items = []
    health = vod_health.summaries(db)
    for row in channels:
        item = dict(row)
        item["health"] = health.get(item["id"], {"state": "preparing", "detail": "", "checked_at": None})
        try:
            item["profile_info"] = json.loads(item.get("profile_settings") or "{}")
        except (TypeError, ValueError):
            item["profile_info"] = {}
        item["uptime_seconds"] = None
        if item["is_enabled"] and item.get("enabled_at"):
            try:
                from datetime import datetime, timezone
                started = datetime.strptime(item["enabled_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                item["uptime_seconds"] = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
            except ValueError:
                pass
        try:
            _root, output_dir = _channel_output_dir(item["id"])
            item["is_running"] = bool(item["is_enabled"] and
                (not item["stream_server_id"] or item["origin_ready_revision"] == item["stream_revision"]) and
                vod_hls.available_schedule(output_dir, item["stream_revision"]))
            if item.get("origin_error"):
                item["last_error"] = item["origin_error"]
            item["playback"] = _playback_info(db, item["id"], output_dir, item["stream_revision"]) if item["is_running"] else None
        except (OSError, ValueError):
            item["is_running"] = False
            item["playback"] = None
        items.append(item)
    return render_template("vod_channels.html", channels=items, profiles=_profile_map(db))


@bp.route("/new", methods=["GET", "POST"])
@login_required
def create():
    db = get_db()
    profiles = _profile_map(db)
    categories = db.execute(
        "SELECT id, name FROM live_channel_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    selected_profile = request.values.get("profile_id", "").strip()
    try:
        profile_id = int(selected_profile)
    except (TypeError, ValueError):
        profile_id = None
    profile = db.execute("SELECT id, name FROM transcode_profile WHERE id=?", (profile_id,)).fetchone() if profile_id else None
    videos = _selected_profile_videos(db, profile_id) if profile else []
    playlist_ids = []
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:100]
        try:
            live_category_id = int(request.form.get("live_category_id", ""))
        except (TypeError, ValueError):
            live_category_id = None
        category = db.execute(
            "SELECT id FROM live_channel_category WHERE id=?", (live_category_id,)
        ).fetchone() if live_category_id else None
        submitted_ids = []
        for raw_id in request.form.getlist("video_ids"):
            try:
                submitted_ids.append(int(raw_id))
            except ValueError:
                continue
        available_ids = {row["id"] for row in videos}
        playlist_ids = list(dict.fromkeys(movie_id for movie_id in submitted_ids if movie_id in available_ids))
        try:
            stream_server_id = _selected_stream_server(db, request.form.get("stream_server_id"))
        except ValueError as exc:
            flash(str(exc), "error")
            stream_server_id = None
        if request.form.get("stream_server_id", "main") != "main" and stream_server_id is None:
            pass
        elif not category:
            flash("Bir VOD Channels kategorisi seçin.", "error")
        elif not profile:
            flash("Önce transcode profili seçin.", "error")
        elif not name:
            flash("Kanal adı zorunludur.", "error")
        elif not playlist_ids:
            flash("Kanala en az bir profil videosu ekleyin.", "error")
        else:
            try:
                cursor = db.execute(
                    "INSERT INTO vod_live_channel(name, profile_id, live_category_id, access_token, stream_server_id) VALUES(?,?,?,?,?)",
                    (name, profile_id, live_category_id, token_urlsafe(24), stream_server_id),
                )
                channel_id = cursor.lastrowid
                db.executemany(
                    "INSERT INTO vod_live_channel_item(channel_id, movie_id, position) VALUES(?,?,?)",
                    [(channel_id, movie_id, pos) for pos, movie_id in enumerate(playlist_ids)],
                )
                db.commit()
                flash("7/24 kanalı oluşturuldu. Yayını başlatmak için kanal kartındaki Başlat düğmesine basın.", "success")
                return redirect(url_for("vod_channels.index"))
            except Exception as exc:
                db.rollback()
                flash(f"Kanal oluşturulamadı: {exc}", "error")
    return render_template(
        "vod_channel_form.html", mode="new", channel=None, profiles=profiles,
        categories=categories, profile=profile, videos=videos, playlist_ids=playlist_ids,
        stream_servers=_stream_servers(db),
    )


@bp.route("/<int:channel_id>/edit", methods=["GET", "POST"])
@login_required
def edit(channel_id):
    db = get_db()
    channel = db.execute(
        """SELECT ch.*, p.name AS profile_name FROM vod_live_channel ch
           JOIN transcode_profile p ON p.id=ch.profile_id WHERE ch.id=?""",
        (channel_id,),
    ).fetchone()
    if not channel:
        abort(404)
    profile = db.execute("SELECT id, name FROM transcode_profile WHERE id=?", (channel["profile_id"],)).fetchone()
    categories = db.execute(
        "SELECT id, name FROM live_channel_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    videos = _selected_profile_videos(db, channel["profile_id"])
    playlist_ids = [row["movie_id"] for row in db.execute(
        "SELECT movie_id FROM vod_live_channel_item WHERE channel_id=? ORDER BY position, id",
        (channel_id,),
    )]
    if request.method == "POST":
        if channel["is_enabled"]:
            flash("Listeyi güncellemeden önce kanal yayınını durdurun.", "error")
            return redirect(url_for("vod_channels.edit", channel_id=channel_id))
        name = request.form.get("name", "").strip()[:100]
        try:
            live_category_id = int(request.form.get("live_category_id", ""))
        except (TypeError, ValueError):
            live_category_id = None
        category = db.execute(
            "SELECT id FROM live_channel_category WHERE id=?", (live_category_id,)
        ).fetchone() if live_category_id else None
        available_ids = {row["id"] for row in videos}
        submitted_ids = []
        for raw_id in request.form.getlist("video_ids"):
            try:
                movie_id = int(raw_id)
            except ValueError:
                continue
            if movie_id in available_ids:
                submitted_ids.append(movie_id)
        playlist_ids = list(dict.fromkeys(submitted_ids))
        try:
            stream_server_id = _selected_stream_server(db, request.form.get("stream_server_id"))
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template("vod_channel_form.html", mode="edit", channel=dict(channel),
                                   profiles=_profile_map(db), categories=categories, profile=profile,
                                   videos=videos, playlist_ids=playlist_ids, stream_servers=_stream_servers(db)), 400
        if not category:
            flash("Bir VOD Channels kategorisi seçin.", "error")
        elif not name:
            flash("Kanal adı zorunludur.", "error")
        elif not playlist_ids:
            flash("Kanala en az bir profil videosu ekleyin.", "error")
        else:
            try:
                db.execute(
                    "UPDATE vod_live_channel SET name=?, live_category_id=?, stream_server_id=?, origin_ready_revision=-1, origin_error='', last_error='', stream_revision=stream_revision+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (name, live_category_id, stream_server_id, channel_id),
                )
                db.execute("DELETE FROM vod_live_channel_item WHERE channel_id=?", (channel_id,))
                db.executemany(
                    "INSERT INTO vod_live_channel_item(channel_id, movie_id, position) VALUES(?,?,?)",
                    [(channel_id, movie_id, pos) for pos, movie_id in enumerate(playlist_ids)],
                )
                db.commit()
                flash("Oynatma listesi güncellendi. Hazır olduğunda yayını başlatabilirsin.", "success")
                return redirect(url_for("vod_channels.edit", channel_id=channel_id))
            except Exception as exc:
                db.rollback()
                flash(f"Kanal kaydedilemedi: {exc}", "error")
    return render_template(
        "vod_channel_form.html", mode="edit", channel=dict(channel),
        profiles=_profile_map(db), categories=categories, profile=profile,
        videos=videos, playlist_ids=playlist_ids, stream_servers=_stream_servers(db),
    )


@bp.post("/<int:channel_id>/start")
@login_required
def start(channel_id):
    db = get_db()
    channel = db.execute("SELECT id, is_enabled FROM vod_live_channel WHERE id=?", (channel_id,)).fetchone()
    if not channel:
        abort(404)
    count = db.execute("SELECT COUNT(*) FROM vod_live_channel_item WHERE channel_id=?", (channel_id,)).fetchone()[0]
    if not count:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(ok=False, error="Yayın için kanala en az bir video ekleyin."), 400
        flash("Yayın için kanala en az bir video ekleyin.", "error")
    else:
        db.execute(
            "UPDATE vod_live_channel SET is_enabled=1, enabled_at=CASE WHEN is_enabled=0 THEN CURRENT_TIMESTAMP ELSE enabled_at END, origin_ready_revision=CASE WHEN is_enabled=0 THEN -1 ELSE origin_ready_revision END, origin_error='', last_error='', updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (channel_id,),
        )
        if not channel["is_enabled"]:
            db.execute("DELETE FROM vod_health_state WHERE channel_id=?", (channel_id,))
            vod_health._event(db, channel_id, "started", "Yayın başlatıldı.", Path("."))
        db.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(ok=True, enabled=True)
        flash("Kanal yayını başlatılıyor.", "success")
    return redirect(url_for("vod_channels.index"))


@bp.post("/<int:channel_id>/stop")
@login_required
def stop(channel_id):
    db = get_db()
    db.execute(
        "UPDATE vod_live_channel SET is_enabled=0, enabled_at=NULL, origin_ready_revision=-1, origin_error='', updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (channel_id,),
    )
    db.execute("DELETE FROM vod_health_state WHERE channel_id=?", (channel_id,))
    if db.execute("SELECT 1 FROM vod_live_channel WHERE id=?", (channel_id,)).fetchone():
        vod_health._event(db, channel_id, "stopped", "Yayın durduruldu.", Path("."))
    db.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(ok=True, enabled=False)
    flash("Kanal yayını durduruluyor.", "success")
    return redirect(url_for("vod_channels.index"))


@bp.post("/<int:channel_id>/delete")
@login_required
def delete(channel_id):
    db = get_db()
    db.execute("DELETE FROM vod_live_channel WHERE id=?", (channel_id,))
    db.execute("INSERT OR IGNORE INTO vod_channel_cleanup(channel_id) VALUES(?)", (channel_id,))
    db.commit()
    flash("Kanal silindi. Kaynak profil videoları korunuyor.", "success")
    return redirect(url_for("vod_channels.index"))


def _validate_source(source):
    try:
        _probe_source(source)
        checks = [
            ["-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "null", "-"],
            ["-i", str(source), "-t", "5", "-map", "0:v:0", "-map", "0:a:0?",
             "-threads", "2", "-f", "null", "-"],
        ]
        for args in checks:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", *args],
                capture_output=True, text=True, timeout=90,
            )
            if result.returncode or result.stderr.strip():
                return {"ok": False, "message": (result.stderr.strip() or "FFmpeg doğrulaması başarısız.")[-1800:]}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"ok": False, "message": str(exc)}
    return {"ok": True, "message": "Paket taraması ve ilk 5 saniyenin çözülmesi başarılı."}


def _check_http_segment(url, token):
    # Decode a bounded HTTP segment rather than waiting on an endless live playlist.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def fetch(address, limit):
        with opener.open(address, timeout=8) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("HTTP yanıtı boyut sınırını aştı (" + str(limit // (1024 * 1024)) + " MB).")
        return data

    try:
        playlist = fetch(url, 1024 * 1024).decode("utf-8")
        names = [line.strip() for line in playlist.splitlines()
                 if line.strip() and not line.startswith("#")]
        if not names:
            return {"ok": False, "message": "Oynatma listesinde segment yok."}
        errors = []
        for name in reversed(names[-3:]):
            address = urllib.parse.urljoin(url, name)
            if urllib.parse.urlsplit(address).netloc != "127.0.0.1:5000":
                continue
            data = fetch(address, 64 * 1024 * 1024)
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror",
                 "-f", "mpegts", "-i", "pipe:0", "-t", "1",
                 "-map", "0:v:0", "-map", "0:a:0?", "-threads", "2",
                 "-progress", "pipe:1", "-f", "null", "-"],
                input=data, capture_output=True, timeout=15,
            )
            progress = result.stdout.decode("utf-8", errors="replace")
            frames = [int(n) for n in re.findall(r"(?m)^frame=(\d+)", progress)]
            if result.returncode == 0 and frames and max(frames) > 0:
                return {"ok": True, "message": "HTTP segmentinden görüntü ve ses kontrol edildi. Video kareleri: " + str(max(frames))}
            errors.append(result.stderr.decode("utf-8", errors="replace")[-800:])
        detail = " ".join(errors).replace(token, "[gizli]")
        return {"ok": False, "message": detail or "HTTP segmentinden video karesi çözülemedi."}
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "message": ("HTTP segment kontrolü başarısız: " + str(exc)).replace(token, "[gizli]")}


@bp.route("/<int:channel_id>/diagnostics", methods=["GET", "POST"])
@login_required
def diagnostics(channel_id):
    channel = get_db().execute(
        "SELECT id, name, profile_id, is_enabled, last_error, stream_revision, access_token, stream_server_id, origin_ready_revision, origin_error FROM vod_live_channel WHERE id=?", (channel_id,)
    ).fetchone()
    if not channel:
        abort(404)
    root, output_dir = _channel_output_dir(channel_id)
    videos = list({row["id"]: dict(row) for row in _channel_videos(get_db(), channel_id)}.values())
    validation = None
    origin_status = None
    server = None
    if channel["stream_server_id"]:
        server = get_db().execute(
            "SELECT name, ssh_host, agent_token_hash, agent_enabled FROM balance_server WHERE id=?",
            (channel["stream_server_id"],),
        ).fetchone()
        origin_status = {
            "name": server["name"] if server else "Sunucu bulunamadı",
            "ready": channel["origin_ready_revision"] == channel["stream_revision"],
            "error": channel["origin_error"],
        }
    if request.method == "POST":
        if request.form.get("action") == "origin":
            if not server or not server["agent_enabled"]:
                validation = {"ok": False, "message": "Etkin balance sunucusu bulunamadı."}
            else:
                try:
                    with _origin_request(server["ssh_host"], server["agent_token_hash"],
                                         f"/vod/{channel_id}/{channel['stream_revision']}/health", timeout=5) as response:
                        if response.status != 200:
                            raise ValueError("Kaynak hazır değil.")
                    validation = {"ok": True, "message": "Panel balance sunucusuna ulaştı ve segment önbelleği hazır."}
                except (OSError, ValueError, urllib.error.URLError) as exc:
                    validation = {"ok": False, "message": "Panel balance sunucusuna erişemedi veya önbellek hazır değil. "
                                  "TCP 18987 erişimini ve ajan günlüğünü kontrol edin. " + str(exc)[:180]}
        elif request.form.get("action") == "playback":
            if not channel["is_enabled"]:
                validation = {"ok": False, "message": "Önce kanalı başlatın."}
            else:
                path = url_for("vod_channels.hls_file", access_token=channel["access_token"], filename="index.m3u8")
                url = "http://127.0.0.1:5000" + path
                validation = _check_http_segment(url, channel["access_token"])
        else:
            try:
                movie_id = int(request.form.get("movie_id", ""))
            except (ValueError, TypeError):
                abort(400)
            video = next((v for v in videos if v["id"] == movie_id), None)
            if not video:
                abort(404)
            source = (root / video["relative_path"]).resolve()
            if not source.is_relative_to(root) or not source.is_file():
                validation = {"ok": False, "message": "Kaynak dosya bulunamadı."}
            else:
                validation = _validate_source(source)
    streams, error, age, log_tail, progress = [], "", None, "", {}
    try:
        schedule = vod_hls.available_schedule(output_dir, channel["stream_revision"])
        if schedule:
            _playlist, filename = vod_hls.playlist_for_schedule(schedule)
            directory = vod_hls.available_segment_directory(output_dir, filename, channel["stream_revision"])
            if directory is None:
                raise ValueError("HLS segmenti bulunamadı.")
            segment = directory / filename
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name,width,height,pix_fmt",
                 "-of", "json", str(segment)],
                capture_output=True, text=True, timeout=15, check=True,
            )
            streams = json.loads(result.stdout).get("streams", [])
            age = 0
        else:
            error = "HLS segmentleri henüz hazırlanmadı."
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        error = "HLS segmenti incelenemedi: " + str(exc)
    try:
        with (output_dir / "ffmpeg.log").open("rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 8192))
            log_tail = log.read().decode("utf-8", errors="replace")
    except OSError:
        pass
    build_info = {}
    stage = output_dir / (".build_" + str(channel["stream_revision"]))
    try:
        if stage.is_dir():
            build_info["segments"] = sum(1 for _ in stage.glob("segment_*.ts"))
            playlists = sorted(stage.glob("part_*.m3u8"))
            build_info["playlists"] = len(playlists)
            if playlists:
                try:
                    vod_hls.read_part(stage, channel["stream_revision"], 0)
                except (OSError, ValueError) as exc:
                    build_info["error"] = str(exc)
    except OSError as exc:
        build_info["error"] = str(exc)
    try:
        progress_file = output_dir / ("prepare_" + str(channel["stream_revision"]) + ".progress")
        if not progress_file.is_file():
            progress_file = output_dir / "ffmpeg.progress"
        if progress_file.is_file():
            with progress_file.open("rb") as handle:
                handle.seek(max(0, progress_file.stat().st_size - 8192))
                progress_lines = handle.read().decode("utf-8", errors="replace").splitlines()
            for line in progress_lines:
                key, separator, value = line.partition("=")
                if separator and key in {"frame", "out_time", "speed", "progress"}:
                    progress[key] = value
    except OSError:
        pass
    monitor_status = {}
    try:
        monitor_status = json.loads(_monitor_status_path(current_app).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    monitor_age = max(0, int(time.time() - monitor_status.get("updated", 0))) if monitor_status else None
    process_info = monitor_status.get("processes", {}).get(str(channel_id), {})
    process_state = {}
    if process_info.get("pid"):
        try:
            proc = Path("/proc") / str(int(process_info["pid"]))
            for line in (proc / "status").read_text().splitlines():
                if line.startswith(("State:", "Threads:", "VmRSS:")):
                    key, _, value = line.partition(":")
                    process_state[key] = value.strip()
            process_state["wait"] = (proc / "wchan").read_text().strip()
            command = (proc / "cmdline").read_bytes().split(b"\0")
            process_state["program"] = Path(command[0].decode(errors="replace")).name if command else ""
        except (OSError, ValueError):
            pass
    progress_age = None
    try:
        if progress_file.is_file():
            progress_age = max(0, int(time.time() - progress_file.stat().st_mtime))
    except OSError:
        pass
    return render_template(
        "vod_channel_diagnostics.html", channel=channel, streams=streams,
        monitor_age=monitor_age, progress=progress, process_info=process_info,
        process_state=process_state, progress_age=progress_age, build_info=build_info, videos=videos, validation=validation,
        monitor_status=monitor_status, monitor_local=dict(_monitor_state),
        monitor_alive=bool(_monitor_thread and _monitor_thread.is_alive()),
        error=error, age=age, log_tail=log_tail, origin_status=origin_status,
        video_ok=any(s.get("codec_type") == "video" for s in streams),
        audio_ok=any(s.get("codec_type") == "audio" for s in streams),
    )


@bp.get("/<int:channel_id>/preview/<filename>")
@login_required
def preview_hls(channel_id, filename):
    channel = get_db().execute(
        "SELECT id, is_enabled, stream_revision FROM vod_live_channel WHERE id=?", (channel_id,)
    ).fetchone()
    if not channel or not channel["is_enabled"] or (filename != "index.m3u8" and not vod_hls.segment_file(filename)):
        abort(404)
    response = serve_channel_hls(channel, filename, segment_url=lambda name: url_for(
        "vod_channels.preview_hls", channel_id=channel_id, filename=name
    ))
    response.headers["Cache-Control"] = "private, no-store"
    return response


_ORIGIN_PORT = 18987


class _NoOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _origin_request(host, digest, path, timeout=15):
    host = str(host or "").strip()
    try:
        address = ipaddress.ip_address(host)
        host = f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host):
            raise ValueError("Yayın sunucusu adresi geçersiz.")
    stamp = str(int(time.time()))
    signature = hmac.new(bytes.fromhex(digest), (stamp + "\n" + path).encode(), hashlib.sha256).hexdigest()
    request = urllib.request.Request(f"http://{host}:{_ORIGIN_PORT}{path}",
                                     headers={"X-Selo-Time": stamp, "X-Selo-Signature": signature})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoOriginRedirect())
    return opener.open(request, timeout=timeout)


@bp.get("/api/agent/origins")
def agent_origins():
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    rows = get_db().execute(
        "SELECT id, stream_revision FROM vod_live_channel WHERE stream_server_id=? AND is_enabled=1",
        (server["id"],),
    ).fetchall()
    items = []
    for row in rows:
        _root, output = _channel_output_dir(row["id"])
        schedule = vod_hls.load_schedule(output, row["stream_revision"])
        items.append({"id": row["id"], "revision": row["stream_revision"],
                      "ready": bool(schedule), "count": len(schedule["segments"]) if schedule else 0})
    return jsonify(channels=items)


@bp.get("/api/agent/origins/<int:channel_id>/<int:revision>/archive")
def agent_origin_archive(channel_id, revision):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT id FROM vod_live_channel WHERE id=? AND stream_server_id=?
           AND stream_revision=? AND is_enabled=1""", (channel_id, server["id"], revision),
    ).fetchone()
    if not row:
        abort(404)
    _root, output = _channel_output_dir(channel_id)
    schedule = vod_hls.load_schedule(output, revision)
    if not schedule:
        return Response("Yayın hazırlanıyor.", status=503)
    directory = vod_hls.ready_dir(output, revision)
    try:
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        abort(400)
    if not 0 <= offset < len(schedule["segments"]):
        abort(400)
    files = []
    for segment in schedule["segments"][offset:offset + 4]:
        name = segment.get("file", "")
        if not re.fullmatch(r"segment_\d+_\d+_\d+\.ts", name) or not name.startswith(f"segment_{revision}_"):
            abort(404)
        path = directory / name
        if not path.is_file() or path.is_symlink():
            return Response("Segment eksik.", status=503)
        files.append((name, path, path.stat().st_size))

    def archive():
        for name, path, size in files:
            info = tarfile.TarInfo(name)
            info.size = size
            yield info.tobuf()
            with path.open("rb") as source:
                while chunk := source.read(188 * 1024):
                    yield chunk
            if size % 512:
                yield b"\0" * (512 - size % 512)
        yield b"\0" * 1024

    return Response(archive(), mimetype="application/x-tar", headers={"Cache-Control": "no-store"})


@bp.post("/api/agent/origins/<int:channel_id>/<int:revision>/ready")
@csrf.exempt
def agent_origin_ready(channel_id, revision):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    db = get_db()
    row = db.execute(
        """SELECT id FROM vod_live_channel WHERE id=? AND stream_server_id=?
           AND stream_revision=? AND is_enabled=1""", (channel_id, server["id"], revision),
    ).fetchone()
    if not row:
        abort(404)
    payload = request.get_json(silent=True) or {}
    error = str(payload.get("error") or "")[:300]
    if not error:
        try:
            with _origin_request(server["ssh_host"], server["agent_token_hash"],
                                 f"/vod/{channel_id}/{revision}/health", timeout=5) as response:
                if response.status != 200:
                    raise ValueError("Kaynak sunucu hazır değil.")
        except (OSError, ValueError, urllib.error.URLError) as exc:
            error = "Yayın sunucusuna erişilemiyor. Panelden TCP 18987 erişimini kontrol edin. " + str(exc)[:180]
    db.execute("UPDATE vod_live_channel SET origin_ready_revision=?, origin_error=? WHERE id=? AND stream_server_id=? AND stream_revision=?",
               (-1 if error else revision, error, channel_id, server["id"], revision))
    db.commit()
    return jsonify(ok=not error, error=error)


@bp.get("/stream/<access_token>/<path:filename>")
def hls_file(access_token, filename):
    channel = get_db().execute(
        "SELECT id, is_enabled, stream_revision FROM vod_live_channel WHERE access_token=?", (access_token,)
    ).fetchone()
    if not channel or not channel["is_enabled"]:
        abort(404)
    return serve_channel_hls(channel, filename)


def serve_channel_hls(channel, filename, segment_url=None):
    if not channel["is_enabled"]:
        abort(404)
    try:
        _root, output = _channel_output_dir(channel["id"])
    except ValueError:
        abort(404)
    origin = get_db().execute(
        """SELECT ch.stream_server_id, ch.origin_ready_revision, ch.origin_error,
                  bs.ssh_host, bs.agent_token_hash, bs.agent_enabled
           FROM vod_live_channel ch LEFT JOIN balance_server bs ON bs.id=ch.stream_server_id
           WHERE ch.id=?""", (channel["id"],),
    ).fetchone()
    if origin and origin["stream_server_id"]:
        if not origin["agent_enabled"] or origin["origin_ready_revision"] != channel["stream_revision"]:
            return Response("Yayın sunucusu hazırlanıyor.", status=503, headers={"Retry-After": "15"})
    if filename == "index.m3u8":
        schedule = vod_hls.available_schedule(output, channel["stream_revision"])
        if not schedule:
            return Response("Yayın hazırlanıyor.", status=503, headers={"Retry-After": "10"})
        playlist, _segment = vod_hls.playlist_for_schedule(schedule)
        if segment_url:
            playlist = "\n".join(
                segment_url(line) if vod_hls.segment_file(line) else line
                for line in playlist.splitlines()
            ) + "\n"
        return Response(playlist, mimetype="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    directory = vod_hls.available_segment_directory(output, filename, channel["stream_revision"])
    if directory is None:
        abort(404)
    name = vod_hls.segment_file(filename)
    schedule = vod_hls.available_schedule(output, channel["stream_revision"])
    ticks = vod_hls.segment_timestamp_offset(schedule, filename) if schedule else 0
    if origin and origin["stream_server_id"]:
        if not name or not name.startswith(f"segment_{channel['stream_revision']}_"):
            abort(404)
        try:
            upstream = _origin_request(origin["ssh_host"], origin["agent_token_hash"],
                                       f"/vod/{channel['id']}/{channel['stream_revision']}/{name}")
        except (OSError, ValueError, urllib.error.URLError):
            return Response("Yayın sunucusuna erişilemiyor.", status=503, headers={"Retry-After": "5"})

        def relay():
            try:
                pending = b""
                while chunk := upstream.read(188 * 1024):
                    pending += chunk
                    size = len(pending) // 188 * 188
                    if size:
                        data, pending = pending[:size], pending[size:]
                        yield vod_hls.shift_ts_timestamps(data, ticks) if ticks else data
                if pending:
                    yield pending
            finally:
                upstream.close()

        response = Response(relay(), mimetype="video/mp2t")
        if upstream.headers.get("Content-Length"):
            response.headers["Content-Length"] = upstream.headers["Content-Length"]
        response.headers["Cache-Control"] = "public, max-age=30"
        return response
    if ticks:
        path = directory / name
        response = Response(vod_hls.shifted_segment(path, ticks), mimetype="video/mp2t")
        response.content_length = path.stat().st_size
    else:
        response = send_from_directory(directory, name, conditional=True)
        response.mimetype = "video/mp2t"
    response.headers["Cache-Control"] = "public, max-age=30"
    return response
