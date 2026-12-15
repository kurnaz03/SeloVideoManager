import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from secrets import token_urlsafe

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_from_directory, url_for
from flask_login import login_required

from . import get_db
from .movies import _media_root

bp = Blueprint("vod_channels", __name__, url_prefix="/vod-channels")

_worker_guard = threading.Lock()
_worker_started = False
_process_guard = threading.RLock()
_processes = {}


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
    with _process_guard:
        entry = _processes.pop(int(channel_id), None)
    if not entry:
        return
    process, log_handle = entry
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    try:
        log_handle.close()
    except Exception:
        pass


def _start_process(app, channel_id):
    with app.app_context():
        db = get_db()
        channel = db.execute(
            "SELECT id, name, access_token, is_enabled FROM vod_live_channel WHERE id=?",
            (channel_id,),
        ).fetchone()
        if not channel or not channel["is_enabled"]:
            return
        videos = _channel_videos(db, channel_id)
        if not videos:
            db.execute(
                "UPDATE vod_live_channel SET last_error=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                ("Kanalın profilinde yayına uygun video bulunamadı.", channel_id),
            )
            db.commit()
            return
        try:
            root, output_dir = _channel_output_dir(channel_id)
            output_dir.mkdir(parents=True, exist_ok=True)
            # Do not let a restarted channel append to an old playlist or reuse cached
            # segment URLs. Some players otherwise keep receiving stale audio/video
            # segments after a stop/start.
            for stale in output_dir.glob("segment_*.ts"):
                stale.unlink(missing_ok=True)
            for stale in output_dir.glob("index*.m3u8"):
                stale.unlink(missing_ok=True)
            playlist = output_dir / "input.ffconcat"
            playlist.write_text(_playlist_text(root, videos), encoding="utf-8")
            if len(playlist.read_text(encoding="utf-8").splitlines()) < 2:
                raise FileNotFoundError("Profil videolarından erişilebilir medya dosyası bulunamadı.")
            log_path = output_dir / "ffmpeg.log"
            log_handle = log_path.open("ab")
            command = [
                "ffmpeg", "-hide_banner", "-loglevel", "warning", "-re",
                "-stream_loop", "-1", "-f", "concat", "-safe", "0", "-i", str(playlist),
                "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", "-c", "copy",
                "-f", "hls", "-hls_time", "6", "-hls_list_size", "10",
                "-hls_start_number_source", "epoch",
                "-hls_flags", "delete_segments+independent_segments+omit_endlist+temp_file",
                "-hls_segment_type", "mpegts",
                "-hls_segment_filename", str(output_dir / "segment_%012d.ts"),
                str(output_dir / "index.m3u8"),
            ]
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log_handle,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
            with _process_guard:
                _processes[int(channel_id)] = (process, log_handle)
            db.execute(
                "UPDATE vod_live_channel SET last_error='', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (channel_id,),
            )
            db.commit()
        except Exception as exc:
            db.execute(
                "UPDATE vod_live_channel SET last_error=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (str(exc)[:800], channel_id),
            )
            db.commit()


def _monitor(app):
    while True:
        try:
            with app.app_context():
                db = get_db()
                enabled = {
                    int(row["id"])
                    for row in db.execute("SELECT id FROM vod_live_channel WHERE is_enabled=1")
                }
                with _process_guard:
                    tracked = list(_processes.items())
                for channel_id, (process, _handle) in tracked:
                    if process.poll() is not None or channel_id not in enabled:
                        _stop_process(channel_id)
                with _process_guard:
                    running = set(_processes)
                for channel_id in enabled - running:
                    _start_process(app, channel_id)
        except Exception:
            app.logger.exception("VOD kanal izleyicisi hata verdi")
        time.sleep(5)


def ensure_worker(app):
    global _worker_started
    with _worker_guard:
        if _worker_started:
            return
        thread = threading.Thread(target=_monitor, args=(app,), name="vod-channel-monitor", daemon=True)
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


@bp.get("")
@login_required
def index():
    db = get_db()
    channels = db.execute(
        """SELECT ch.*, p.name AS profile_name, c.name AS category_name,
                  (SELECT COUNT(*) FROM vod_live_channel_item i
                   WHERE i.channel_id=ch.id) AS video_count
           FROM vod_live_channel ch JOIN transcode_profile p ON p.id=ch.profile_id
           LEFT JOIN live_channel_category c ON c.id=ch.live_category_id
           ORDER BY ch.name COLLATE NOCASE"""
    ).fetchall()
    items = []
    for row in channels:
        item = dict(row)
        item["stream_url"] = url_for(
            "vod_channels.hls_file", access_token=item["access_token"],
            filename="index.m3u8", _external=True,
        )
        with _process_guard:
            process_entry = _processes.get(item["id"])
        item["is_running"] = bool(process_entry and process_entry[0].poll() is None)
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
        if not category:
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
                    "INSERT INTO vod_live_channel(name, profile_id, live_category_id, access_token) VALUES(?,?,?,?)",
                    (name, profile_id, live_category_id, token_urlsafe(24)),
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
        if not category:
            flash("Bir VOD Channels kategorisi seçin.", "error")
        elif not name:
            flash("Kanal adı zorunludur.", "error")
        elif not playlist_ids:
            flash("Kanala en az bir profil videosu ekleyin.", "error")
        else:
            try:
                db.execute(
                    "UPDATE vod_live_channel SET name=?, live_category_id=?, last_error='', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (name, live_category_id, channel_id),
                )
                db.execute("DELETE FROM vod_live_channel_item WHERE channel_id=?", (channel_id,))
                db.executemany(
                    "INSERT INTO vod_live_channel_item(channel_id, movie_id, position) VALUES(?,?,?)",
                    [(channel_id, movie_id, pos) for pos, movie_id in enumerate(playlist_ids)],
                )
                db.commit()
                _stop_process(channel_id)
                flash("Kanal ve oynatma sırası kaydedildi.", "success")
                return redirect(url_for("vod_channels.index"))
            except Exception as exc:
                db.rollback()
                flash(f"Kanal kaydedilemedi: {exc}", "error")
    return render_template(
        "vod_channel_form.html", mode="edit", channel=dict(channel),
        profiles=_profile_map(db), categories=categories, profile=profile,
        videos=videos, playlist_ids=playlist_ids,
    )


@bp.post("/<int:channel_id>/start")
@login_required
def start(channel_id):
    db = get_db()
    channel = db.execute("SELECT id FROM vod_live_channel WHERE id=?", (channel_id,)).fetchone()
    if not channel:
        abort(404)
    count = db.execute("SELECT COUNT(*) FROM vod_live_channel_item WHERE channel_id=?", (channel_id,)).fetchone()[0]
    if not count:
        flash("Yayın için kanala en az bir video ekleyin.", "error")
    else:
        db.execute(
            "UPDATE vod_live_channel SET is_enabled=1, last_error='', updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (channel_id,),
        )
        db.commit()
        flash("Kanal yayını başlatılıyor.", "success")
    return redirect(url_for("vod_channels.index"))


@bp.post("/<int:channel_id>/stop")
@login_required
def stop(channel_id):
    db = get_db()
    db.execute(
        "UPDATE vod_live_channel SET is_enabled=0, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (channel_id,),
    )
    db.commit()
    _stop_process(channel_id)
    flash("Kanal yayını durduruldu.", "success")
    return redirect(url_for("vod_channels.index"))


@bp.post("/<int:channel_id>/delete")
@login_required
def delete(channel_id):
    db = get_db()
    db.execute("DELETE FROM vod_live_channel WHERE id=?", (channel_id,))
    db.commit()
    _stop_process(channel_id)
    try:
        _root, output_dir = _channel_output_dir(channel_id)
        shutil.rmtree(output_dir, ignore_errors=True)
    except Exception:
        current_app.logger.exception("VOD kanal HLS klasörü temizlenemedi")
    flash("Kanal silindi. Kaynak profil videoları korunuyor.", "success")
    return redirect(url_for("vod_channels.index"))


@bp.get("/stream/<access_token>/<path:filename>")
def hls_file(access_token, filename):
    channel = get_db().execute(
        "SELECT id, is_enabled FROM vod_live_channel WHERE access_token=?", (access_token,)
    ).fetchone()
    if not channel or not channel["is_enabled"]:
        abort(404)
    try:
        _root, output_dir = _channel_output_dir(channel["id"])
    except ValueError:
        abort(404)
    response = send_from_directory(output_dir, filename, conditional=True)
    if filename.endswith(".m3u8"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.mimetype = "application/vnd.apple.mpegurl"
    elif filename.endswith(".ts"):
        response.headers["Cache-Control"] = "public, max-age=30"
        response.mimetype = "video/mp2t"
    return response
