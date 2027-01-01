"""Radio Live setup: reusable video loops, categories and bouquet assignments."""
import base64
import hashlib
import json
import math
import re
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path

from flask import Blueprint, current_app, flash, redirect, render_template, request, send_file, send_from_directory, url_for, abort, jsonify, Response
from flask_login import login_required

from . import get_db, csrf
from . import radio_health, radio_schedule
from .radio_engine import stream_root
from .radio_stream_worker import parse_url, image_codec

bp = Blueprint("radio_live", __name__, url_prefix="/radio-live")
MAX_BYTES = 100 * 1024 * 1024
RADIO_ID_BASE = 1_000_000_000
EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024


def init_db(app):
    with app.app_context():
        db = get_db()
        db.executescript("""
        CREATE TABLE IF NOT EXISTS radio_loop_template (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            filename TEXT NOT NULL UNIQUE,
            duration REAL NOT NULL,
            width INTEGER NOT NULL,
            height INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS radio_live_category (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            default_template_id INTEGER REFERENCES radio_loop_template(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS radio_live_channel (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            category_id INTEGER NOT NULL REFERENCES radio_live_category(id) ON DELETE RESTRICT,
            template_id INTEGER NOT NULL REFERENCES radio_loop_template(id) ON DELETE RESTRICT,
            audio_url TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'stopped',
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS bouquet_radio_category (
            bouquet_id INTEGER NOT NULL REFERENCES bouquet(id) ON DELETE CASCADE,
            category_id INTEGER NOT NULL REFERENCES radio_live_category(id) ON DELETE CASCADE,
            PRIMARY KEY (bouquet_id, category_id)
        );
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(radio_live_channel)")}
        if "stream_server_id" not in columns:
            db.execute("ALTER TABLE radio_live_channel ADD COLUMN stream_server_id INTEGER REFERENCES balance_server(id)")
        if "agent_seen_at" not in columns:
            db.execute("ALTER TABLE radio_live_channel ADD COLUMN agent_seen_at TEXT")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(radio_live_channel)")}
        if "stream_server_id" not in columns:
            db.execute("ALTER TABLE radio_live_channel ADD COLUMN stream_server_id INTEGER REFERENCES balance_server(id)")
        if "agent_seen_at" not in columns:
            db.execute("ALTER TABLE radio_live_channel ADD COLUMN agent_seen_at TEXT")
        radio_health.init_db(db)
        radio_schedule.init_db(db)
        db.commit()


def _root():
    root = Path(current_app.config["DATABASE_PATH"]).parent / "radio-loops"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _name():
    name = request.form.get("name", "").strip()
    if not name or len(name) > 100:
        raise ValueError("Ad 1–100 karakter olmalıdır.")
    return name


def _category_values(db):
    name = _name()
    template_id = request.form.get("template_id", type=int)
    if template_id is not None and not db.execute(
        "SELECT 1 FROM radio_loop_template WHERE id=?", (template_id,)
    ).fetchone():
        raise ValueError("Şablon bulunamadı.")
    try:
        bouquet_ids = sorted({int(x) for x in request.form.getlist("bouquet_ids")})
    except ValueError as exc:
        raise ValueError("Bouquet seçimi geçersiz.") from exc
    for bid in bouquet_ids:
        if not db.execute("SELECT 1 FROM bouquet WHERE id=?", (bid,)).fetchone():
            raise ValueError("Seçilen Bouquet bulunamadı.")
    return name, template_id, bouquet_ids


@bp.get("")
@login_required
def index():
    db = get_db()
    templates = db.execute("SELECT * FROM radio_loop_template ORDER BY name COLLATE NOCASE").fetchall()
    categories = db.execute("SELECT * FROM radio_live_category ORDER BY name COLLATE NOCASE").fetchall()
    bouquets = db.execute("SELECT id,name FROM bouquet ORDER BY name COLLATE NOCASE").fetchall()
    links = {}
    for row in db.execute("SELECT category_id,bouquet_id FROM bouquet_radio_category"):
        links.setdefault(row["category_id"], set()).add(row["bouquet_id"])
    return render_template("radio_live.html", templates=templates, categories=categories,
                           bouquets=bouquets, links=links)


@bp.post("/categories")
@login_required
def create_category():
    db = get_db()
    try:
        name, tid, bids = _category_values(db)
        cur = db.execute("INSERT INTO radio_live_category(name,default_template_id) VALUES(?,?)", (name, tid))
        db.executemany("INSERT INTO bouquet_radio_category(bouquet_id,category_id) VALUES(?,?)",
                       [(bid, cur.lastrowid) for bid in bids])
        db.commit()
        flash("Radyo kategorisi oluşturuldu.", "success")
    except (ValueError, sqlite3.IntegrityError) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Bu kategori adı zaten var.", "error")
    return redirect(url_for("radio_live.index"))


@bp.post("/categories/<int:category_id>/edit")
@login_required
def edit_category(category_id):
    db = get_db()
    if not db.execute("SELECT 1 FROM radio_live_category WHERE id=?", (category_id,)).fetchone():
        abort(404)
    try:
        name, tid, bids = _category_values(db)
        db.execute("UPDATE radio_live_category SET name=?,default_template_id=? WHERE id=?", (name, tid, category_id))
        db.execute("DELETE FROM bouquet_radio_category WHERE category_id=?", (category_id,))
        db.executemany("INSERT INTO bouquet_radio_category(bouquet_id,category_id) VALUES(?,?)",
                       [(bid, category_id) for bid in bids])
        db.commit()
        flash("Kategori güncellendi.", "success")
    except (ValueError, sqlite3.IntegrityError) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Bu kategori adı zaten var.", "error")
    return redirect(url_for("radio_live.index"))


@bp.post("/categories/<int:category_id>/delete")
@login_required
def delete_category(category_id):
    db = get_db()
    if db.execute("SELECT 1 FROM radio_live_channel WHERE category_id=?", (category_id,)).fetchone():
        flash("Bu kategoriyi kullanan radyo kanalları var.", "error")
        return redirect(url_for("radio_live.index"))
    db.execute("DELETE FROM bouquet_radio_category WHERE category_id=?", (category_id,))
    db.execute("DELETE FROM radio_live_category WHERE id=?", (category_id,))
    db.commit()
    flash("Kategori silindi.", "success")
    return redirect(url_for("radio_live.index"))


@bp.post("/templates")
@login_required
def upload_template():
    db = get_db()
    path = None
    try:
        name = _name()
        upload = request.files.get("video")
        ext = Path(upload.filename or "").suffix.lower() if upload else ""
        is_image = ext in IMAGE_EXTENSIONS
        if ext not in EXTENSIONS and not is_image:
            raise ValueError("MP4, MKV, WebM, MOV veya JPG, PNG, WebP seçin.")
        filename = uuid.uuid4().hex + ext
        path = _root() / filename
        size = 0
        with path.open("xb") as target:
            while chunk := upload.stream.read(1024 * 1024):
                size += len(chunk)
                if size > (MAX_IMAGE_BYTES if is_image else MAX_BYTES):
                    raise ValueError("Resim en fazla 20 MB olabilir." if is_image else "Şablon video en fazla 100 MB olabilir.")
                target.write(chunk)
        if is_image:
            with path.open("rb") as stream:
                codec = image_codec(stream.read(12))
            expected = {".jpg": "mjpeg", ".jpeg": "mjpeg", ".png": "png", ".webp": "webp"}[ext]
            if codec != expected:
                raise ValueError("Resim biçimi dosya uzantısıyla eşleşmiyor.")
            input_options = ["-f", "image2", "-pattern_type", "none"]
        else:
            input_options = ["-format_whitelist", "mov,matroska,webm"]
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", *input_options,
             "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=True)
        info = json.loads(result.stdout)
        video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                      and (is_image or not s.get("disposition", {}).get("attached_pic"))), None)
        if not video:
            raise ValueError("Dosyada görüntü bulunamadı.")
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
        if is_image and (video.get("codec_name") != codec or min(width, height) < 2
                         or max(width, height) > 8192):
            raise ValueError("Resim geçersiz veya 8192 piksel sınırını aşıyor.")
        duration = 10.0 if is_image else float(info.get("format", {}).get("duration") or video.get("duration") or 0)
        if not math.isfinite(duration) or duration <= 0 or not width or not height:
            raise ValueError("Görüntü süresi veya çözünürlüğü okunamadı.")
        db.execute("INSERT INTO radio_loop_template(name,filename,duration,width,height) VALUES(?,?,?,?,?)",
                   (name, filename, duration, int(video["width"]), int(video["height"])))
        db.commit()
        path = None
        flash("Resim şablonu yüklendi." if is_image else "Loop şablonu yüklendi.", "success")
    except (ValueError, OSError, subprocess.SubprocessError, sqlite3.IntegrityError) as exc:
        db.rollback()
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                current_app.logger.exception("Geçersiz radyo şablonu temizlenemedi")
        message = str(exc) if isinstance(exc, ValueError) else "Video doğrulanamadı veya şablon adı zaten var."
        flash(message, "error")
    return redirect(url_for("radio_live.index"))


@bp.get("/templates/<int:template_id>/video")
@login_required
def preview(template_id):
    row = get_db().execute("SELECT filename FROM radio_loop_template WHERE id=?", (template_id,)).fetchone()
    if not row:
        abort(404)
    path = _root() / row["filename"]
    if not path.is_file():
        abort(404)
    return send_file(path, conditional=True)


@bp.post("/templates/<int:template_id>/delete")
@login_required
def delete_template(template_id):
    db = get_db()
    row = db.execute("SELECT filename FROM radio_loop_template WHERE id=?", (template_id,)).fetchone()
    if not row:
        abort(404)
    if db.execute("SELECT 1 FROM radio_live_channel WHERE template_id=? OR scheduled_template_id=?", (template_id, template_id)).fetchone():
        flash("Bu şablonu kullanan radyo kanalları var.", "error")
    elif db.execute("SELECT 1 FROM radio_schedule_rule WHERE template_id=?", (template_id,)).fetchone():
        flash("Bu şablon yayın programında kullanılıyor. Önce programdan kaldırın.", "error")
    elif db.execute("SELECT 1 FROM radio_live_category WHERE default_template_id=?", (template_id,)).fetchone():
        flash("Önce bu şablonu kullanan kategorilerin varsayılanını değiştirin.", "error")
    else:
        db.execute("DELETE FROM radio_loop_template WHERE id=?", (template_id,))
        db.commit()
        try:
            (_root() / row["filename"]).unlink(missing_ok=True)
        except OSError:
            current_app.logger.exception("Radyo şablon dosyası silinemedi")
        flash("Şablon silindi.", "success")
    return redirect(url_for("radio_live.index"))


def _channel_values(db):
    name = _name()
    category_id = request.form.get("category_id", type=int)
    category = db.execute("SELECT default_template_id FROM radio_live_category WHERE id=?", (category_id,)).fetchone()
    if not category:
        raise ValueError("Radyo kategorisi seçin.")
    template_id = request.form.get("template_id", type=int) or category["default_template_id"]
    if not db.execute("SELECT 1 FROM radio_loop_template WHERE id=?", (template_id,)).fetchone():
        raise ValueError("Geçerli bir loop şablonu seçin.")
    audio_url = request.form.get("audio_url", "").strip()
    parse_url(audio_url)
    raw_server = request.form.get("stream_server_id", "main")
    server_id = None if raw_server == "main" else request.form.get("stream_server_id", type=int)
    if raw_server != "main" and (server_id is None or not db.execute(
        """SELECT 1 FROM balance_server WHERE id=? AND agent_enabled=1
           AND agent_token_hash!='' AND ssh_host!=''""", (server_id,)).fetchone()):
        raise ValueError("Etkin bir balance sunucusu seçin.")
    return name, category_id, template_id, audio_url, server_id


@bp.get("/channels")
@login_required
def channels():
    db = get_db()
    items = db.execute("""SELECT c.*,g.name AS category_name,t.name AS template_name,b.name AS server_name
        FROM radio_live_channel c JOIN radio_live_category g ON g.id=c.category_id
        JOIN radio_loop_template t ON t.id=c.template_id
        LEFT JOIN balance_server b ON b.id=c.stream_server_id ORDER BY c.name COLLATE NOCASE""").fetchall()
    categories = db.execute("SELECT * FROM radio_live_category ORDER BY name COLLATE NOCASE").fetchall()
    templates = db.execute("SELECT id,name FROM radio_loop_template ORDER BY name COLLATE NOCASE").fetchall()
    servers = db.execute("""SELECT id,name FROM balance_server WHERE agent_enabled=1
        AND agent_token_hash!='' AND ssh_host!='' ORDER BY name""").fetchall()
    return render_template("radio_channels.html", channels=items, categories=categories, templates=templates, servers=servers)


@bp.post("/channels")
@login_required
def create_channel():
    db = get_db()
    try:
        values = _channel_values(db)
        db.execute("INSERT INTO radio_live_channel(name,category_id,template_id,audio_url,stream_server_id) VALUES(?,?,?,?,?)", values)
        db.commit()
        flash("Radyo kanalı oluşturuldu.", "success")
    except (ValueError, sqlite3.IntegrityError) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Bu kanal adı zaten var.", "error")
    return redirect(url_for("radio_live.channels"))


@bp.post("/channels/<int:channel_id>/edit")
@login_required
def edit_channel(channel_id):
    db = get_db()
    try:
        values = _channel_values(db)
        changed = db.execute("""UPDATE radio_live_channel SET name=?,category_id=?,template_id=?,audio_url=?,stream_server_id=?
            WHERE id=? AND enabled=0 AND state='stopped'""", (*values, channel_id)).rowcount
        if not changed:
            raise ValueError("Düzenlemek için kanalı durdurun.")
        db.commit()
        flash("Radyo kanalı güncellendi.", "success")
    except (ValueError, sqlite3.IntegrityError) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Bu kanal adı zaten var.", "error")
    return redirect(url_for("radio_live.channels"))


@bp.post("/channels/<int:channel_id>/start")
@login_required
def start_channel(channel_id):
    db = get_db()
    old = db.execute("SELECT state FROM radio_live_channel WHERE id=?", (channel_id,)).fetchone()
    changed = db.execute("""UPDATE radio_live_channel SET enabled=1,revision=revision+1,
        state='starting',last_error='',agent_seen_at=CURRENT_TIMESTAMP WHERE id=? AND enabled=0 AND state='stopped'""", (channel_id,)).rowcount
    if changed:
        radio_health.begin(db, channel_id)
        radio_health.record(db, channel_id, old["state"], "starting")
    db.commit()
    flash("Radyo yayını başlatılıyor." if changed else "Kanal başlatılamadı.", "success" if changed else "error")
    return redirect(url_for("radio_live.channels"))


@bp.post("/channels/<int:channel_id>/stop")
@login_required
def stop_channel(channel_id):
    db = get_db()
    old = db.execute("SELECT state FROM radio_live_channel WHERE id=? AND enabled=1", (channel_id,)).fetchone()
    if old:
        db.execute("UPDATE radio_live_channel SET enabled=0,state='stopping' WHERE id=?", (channel_id,))
        radio_health.record(db, channel_id, old["state"], "stopping")
    db.commit()
    flash("Radyo yayını durduruluyor.", "success")
    return redirect(url_for("radio_live.channels"))


@bp.post("/channels/<int:channel_id>/delete")
@login_required
def delete_channel(channel_id):
    db = get_db()
    if db.execute("SELECT 1 FROM radio_live_channel WHERE id=? AND enabled=0 AND state='stopped'",
                  (channel_id,)).fetchone():
        db.execute("DELETE FROM radio_health_event WHERE channel_id=?", (channel_id,))
        db.execute("DELETE FROM radio_health_state WHERE channel_id=?", (channel_id,))
    changed = db.execute("DELETE FROM radio_live_channel WHERE id=? AND enabled=0 AND state='stopped'",
                         (channel_id,)).rowcount
    db.commit()
    if changed:
        directory = stream_root(current_app.config["DATABASE_PATH"]) / str(channel_id)
        try:
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)
        except OSError:
            current_app.logger.exception("Radyo HLS dosyaları temizlenemedi")
        flash("Radyo kanalı silindi.", "success")
    else:
        flash("Önce kanalı durdurun.", "error")
    return redirect(url_for("radio_live.channels"))


def _radio_response(channel_id, filename, segment_url=None):
    if not re.fullmatch(r"index\.m3u8|seg_\d+\.ts", filename):
        abort(404)
    row = get_db().execute("""SELECT c.enabled,c.state,c.revision,c.stream_server_id,
        b.ssh_host,b.agent_token_hash,b.agent_enabled FROM radio_live_channel c
        LEFT JOIN balance_server b ON b.id=c.stream_server_id WHERE c.id=?""", (channel_id,)).fetchone()
    if not row or not row["enabled"]:
        abort(404)
    if row["state"] != "live":
        abort(503)
    if row["stream_server_id"]:
        if not row["agent_enabled"] or not row["agent_token_hash"]:
            abort(503)
        from .vod_channels import _origin_request
        try:
            upstream = _origin_request(row["ssh_host"], row["agent_token_hash"],
                                       f"/radio/{channel_id}/{row['revision']}/{filename}", timeout=15)
        except (OSError, ValueError):
            abort(503)
        if filename == "index.m3u8":
            try:
                raw = upstream.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    abort(503)
                playlist = raw.decode("utf-8")
            except (OSError, UnicodeError):
                abort(503)
            finally:
                upstream.close()
            response = Response(playlist, mimetype="application/vnd.apple.mpegurl")
        else:
            def chunks():
                try:
                    while chunk := upstream.read(65536):
                        yield chunk
                finally:
                    upstream.close()
            response = Response(chunks(), mimetype="video/mp2t")
            response.call_on_close(upstream.close)
    else:
        directory = stream_root(current_app.config["DATABASE_PATH"]) / str(channel_id)
        response = send_from_directory(directory, filename, conditional=False,
            mimetype="application/vnd.apple.mpegurl" if filename.endswith(".m3u8") else "video/mp2t")
    if filename == "index.m3u8" and segment_url:
        response.direct_passthrough = False
        playlist = response.get_data(as_text=True)
        response.close()
        playlist = re.sub(r"(?m)^seg_\d+\.ts$", lambda match: segment_url(match.group(0)), playlist)
        response = Response(playlist, mimetype="application/vnd.apple.mpegurl")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/channels/<int:channel_id>/hls/<filename>")
@login_required
def channel_hls(channel_id, filename):
    return _radio_response(channel_id, filename)


@bp.get("/channels/status")
@login_required
def channel_status():
    rows = get_db().execute("SELECT id,state,last_error FROM radio_live_channel").fetchall()
    worker_sha = hashlib.sha256(Path(__file__).with_name("radio_stream_worker.py").read_bytes()).hexdigest()
    response = jsonify(channels=[dict(row) for row in rows], worker_sha256=worker_sha)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def allowed_radio_categories(user):
    db = get_db()
    rows = db.execute("""SELECT rc.category_id FROM media_user_bouquet ub
        JOIN bouquet_radio_category rc ON rc.bouquet_id=ub.bouquet_id
        WHERE ub.user_id=?
        UNION
        SELECT rc.category_id FROM service_package_bouquet pb
        JOIN bouquet_radio_category rc ON rc.bouquet_id=pb.bouquet_id
        WHERE pb.package_id=?""", (user["id"], user["package_id"])).fetchall()
    return {row["category_id"] for row in rows}


def _customer_hls(user, channel_id, filename, segment_url=None):
    from .customers import _reserve_stream_slot, _finish_live_request
    if not re.fullmatch(r"index\.m3u8|seg_\d+\.ts", filename):
        abort(404)
    categories = sorted(allowed_radio_categories(user))
    if not categories:
        abort(404)
    marks = ",".join("?" for _ in categories)
    channel = get_db().execute(
        f"""SELECT id,name,state,stream_server_id FROM radio_live_channel WHERE id=? AND enabled=1
            AND category_id IN ({marks})""", (channel_id, *categories)).fetchone()
    if not channel:
        abort(404)
    if channel["state"] != "live":
        abort(503)
    response = _radio_response(channel_id, filename, segment_url)
    try:
        session_id = _reserve_stream_slot(user, "radio", channel_id, channel["name"], channel["stream_server_id"] or 0)
    except Exception:
        response.close()
        raise
    app = current_app._get_current_object()
    response.direct_passthrough = False
    response.call_on_close(lambda: _finish_live_request(app, session_id))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/playlist/<token>/<int:channel_id>/<filename>")
def customer_token_stream(token, channel_id, filename):
    from .customers import _active_user
    user = _active_user(token)
    if not user:
        abort(404)
    return _customer_hls(user, channel_id, filename)


@bp.get("/xtream/<username>/<password>/<int:channel_id>/<filename>")
def customer_xtream_stream(username, password, channel_id, filename):
    from .customers import _active_xtream_user
    user = _active_xtream_user(username, password)
    if not user:
        abort(404)
    return _customer_hls(user, channel_id, filename)


def _radio_agent():
    from .balance import _agent_from_request
    return _agent_from_request()


@bp.get("/api/agent/channels")
def agent_channels():
    server = _radio_agent()
    if not server:
        return jsonify(error="Ajan doğrulanamadı."), 401
    rows = get_db().execute("""SELECT id,revision,enabled,state,audio_url,COALESCE(scheduled_template_id,template_id) AS template_id FROM radio_live_channel
        WHERE stream_server_id=?""", (server["id"],)).fetchall()
    response = jsonify(channels=[dict(row) for row in rows],
        worker_sha256=hashlib.sha256(Path(__file__).with_name("radio_stream_worker.py").read_bytes()).hexdigest())
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/api/agent/worker")
def agent_worker():
    if not _radio_agent():
        return jsonify(error="Ajan doğrulanamadı."), 401
    source = Path(__file__).with_name("radio_stream_worker.py").read_bytes()
    response = jsonify(source=base64.b64encode(source).decode("ascii"),
                       sha256=hashlib.sha256(source).hexdigest())
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/api/agent/channels/<int:channel_id>/<int:revision>/video")
def agent_video(channel_id, revision):
    server = _radio_agent()
    if not server:
        return jsonify(error="Ajan doğrulanamadı."), 401
    row = get_db().execute("""SELECT t.filename FROM radio_live_channel c
        JOIN radio_loop_template t ON t.id=COALESCE(c.scheduled_template_id,c.template_id) WHERE c.id=? AND c.revision=?
        AND c.stream_server_id=? AND c.enabled=1""", (channel_id, revision, server["id"])).fetchone()
    if not row:
        abort(404)
    response = send_file(_root() / row["filename"], conditional=False)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/api/agent/channels/<int:channel_id>/<int:revision>/status")
@csrf.exempt
def agent_status(channel_id, revision):
    server = _radio_agent()
    if not server:
        return jsonify(error="Ajan doğrulanamadı."), 401
    payload = request.get_json(silent=True) or {}
    state = payload.get("state")
    if state not in ("starting", "live", "error", "stopped"):
        return jsonify(error="Geçersiz durum."), 400
    db = get_db()
    old = db.execute("SELECT state,enabled FROM radio_live_channel WHERE id=? AND revision=? AND stream_server_id=?", (channel_id, revision, server["id"])).fetchone()
    changed = db.execute("""UPDATE radio_live_channel SET
        state=CASE WHEN enabled=0 THEN 'stopped' ELSE ? END,
        last_error=CASE WHEN enabled=0 THEN '' ELSE ? END,agent_seen_at=CURRENT_TIMESTAMP
        WHERE id=? AND revision=? AND stream_server_id=?""",
        (state, radio_health.clean_log(payload.get("error"))[:500], channel_id, revision, server["id"])).rowcount
    if changed and old:
        radio_health.record(db, channel_id, old["state"], state if old["enabled"] else "stopped",
                            payload.get("error", "") if old["enabled"] else "", payload.get("log_tail", ""))
    db.commit()
    return jsonify(ok=bool(changed))



@bp.get("/health")
@login_required
def health():
    servers = get_db().execute("""SELECT id,name FROM balance_server WHERE agent_enabled=1
        AND agent_token_hash!='' AND ssh_host!='' ORDER BY name""").fetchall()
    return render_template("radio_health.html", servers=servers)


@bp.get("/api/health/overview")
@login_required
def health_overview():
    db = get_db()
    response = jsonify(channels=radio_health.overview(db),
                       events=radio_health.events(db, request.args.get("channel_id", type=int)))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/health/probe")
@login_required
def health_probe():
    db = get_db()
    cid = request.form.get("channel_id", type=int)
    if cid is not None:
        row = db.execute("SELECT audio_url,stream_server_id FROM radio_live_channel WHERE id=?", (cid,)).fetchone()
        if not row:
            return jsonify(error="Kanal bulunamadı."), 404
        url, server_id = row["audio_url"], row["stream_server_id"]
    else:
        url = request.form.get("audio_url", "").strip()
        raw = request.form.get("stream_server_id", "main")
        server_id = None if raw == "main" else request.form.get("stream_server_id", type=int)
        if raw != "main" and (server_id is None or not db.execute(
            """SELECT 1 FROM balance_server WHERE id=? AND agent_enabled=1
               AND agent_token_hash!='' AND ssh_host!=''""", (server_id,)).fetchone()):
            return jsonify(error="Geçerli bir sunucu seçin."), 400
    try:
        parse_url(url)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    job = db.execute("INSERT INTO radio_probe_job(server_id,audio_url) VALUES(?,?)", (server_id, url)).lastrowid
    db.commit()
    return jsonify(id=job), 202


@bp.get("/api/health/probes/<int:job_id>")
@login_required
def health_probe_result(job_id):
    row = get_db().execute("SELECT state,result FROM radio_probe_job WHERE id=?", (job_id,)).fetchone()
    if not row:
        abort(404)
    response = jsonify(state=row["state"], result=json.loads(row["result"]) if row["result"].startswith("{") else
                       {"message": row["result"]})
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/api/agent/probes/claim")
@csrf.exempt
def agent_probe_claim():
    server = _radio_agent()
    if not server:
        return jsonify(error="Ajan doğrulanamadı."), 401
    job = radio_health.claim(get_db(), server["id"])
    if job:
        job["worker_sha256"] = hashlib.sha256(Path(__file__).with_name("radio_stream_worker.py").read_bytes()).hexdigest()
    response = jsonify(job=job)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/api/agent/probes/<int:job_id>/complete")
@csrf.exempt
def agent_probe_complete(job_id):
    server = _radio_agent()
    if not server:
        return jsonify(error="Ajan doğrulanamadı."), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Geçersiz sonuç."), 400
    try:
        radio_health.complete(get_db(), job_id, server["id"], payload)
    except (ValueError, TypeError):
        return jsonify(error="Geçersiz sonuç."), 400
    return jsonify(ok=True)



@bp.get("/schedule")
@login_required
def schedule():
    db = get_db()
    channels = db.execute("SELECT id,name FROM radio_live_channel ORDER BY name COLLATE NOCASE").fetchall()
    cid = request.args.get("channel_id", type=int)
    if cid is None and channels:
        cid = channels[0]["id"]
    if cid is not None and not any(c["id"] == cid for c in channels):
        abort(404)
    settings = db.execute("SELECT * FROM radio_schedule_settings WHERE channel_id=?", (cid,)).fetchone()
    rules = db.execute("""SELECT r.*,t.name AS template_name FROM radio_schedule_rule r
        JOIN radio_loop_template t ON t.id=r.template_id WHERE r.channel_id=?
        ORDER BY r.weekday,r.minute""", (cid,)).fetchall()
    templates = db.execute("SELECT id,name FROM radio_loop_template ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("radio_schedule.html", channels=channels, cid=cid, settings=settings,
                           rules=rules, templates=templates, zones=radio_schedule.ZONES,
                           days=radio_schedule.DAYS)


@bp.post("/schedule/<int:channel_id>/settings")
@login_required
def schedule_settings(channel_id):
    db = get_db()
    if not db.execute("SELECT 1 FROM radio_live_channel WHERE id=?", (channel_id,)).fetchone():
        abort(404)
    zone = request.form.get("timezone", "")
    if zone not in radio_schedule.ZONES:
        flash("Geçerli bir saat dilimi seçin.", "error")
    else:
        db.execute("""INSERT INTO radio_schedule_settings(channel_id,timezone,enabled) VALUES(?,?,?)
            ON CONFLICT(channel_id) DO UPDATE SET timezone=excluded.timezone,enabled=excluded.enabled""",
            (channel_id, zone, int(request.form.get("enabled") == "1")))
        db.commit()
        flash("Yayın programı ayarları kaydedildi.", "success")
    return redirect(url_for("radio_live.schedule", channel_id=channel_id))


@bp.post("/schedule/<int:channel_id>/rules")
@login_required
def schedule_rule_create(channel_id):
    db = get_db()
    if not db.execute("SELECT 1 FROM radio_live_channel WHERE id=?", (channel_id,)).fetchone():
        abort(404)
    try:
        day = request.form.get("weekday", type=int)
        clock = request.form.get("time", "")
        tid = request.form.get("template_id", type=int)
        if day not in range(7) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
            raise ValueError("Geçerli gün ve saat seçin.")
        if not db.execute("SELECT 1 FROM radio_loop_template WHERE id=?", (tid,)).fetchone():
            raise ValueError("Şablon seçin.")
        hour, minute = map(int, clock.split(":"))
        db.execute("INSERT INTO radio_schedule_rule(channel_id,weekday,minute,template_id) VALUES(?,?,?,?)",
                   (channel_id, day, hour * 60 + minute, tid))
        db.commit()
        flash("Program satırı eklendi.", "success")
    except (ValueError, sqlite3.IntegrityError) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Bu gün ve saat için program zaten var.", "error")
    return redirect(url_for("radio_live.schedule", channel_id=channel_id))


@bp.post("/schedule/<int:channel_id>/rules/<int:rule_id>/delete")
@login_required
def schedule_rule_delete(channel_id, rule_id):
    db = get_db()
    db.execute("DELETE FROM radio_schedule_rule WHERE id=? AND channel_id=?", (rule_id, channel_id))
    db.commit()
    flash("Program satırı silindi.", "success")
    return redirect(url_for("radio_live.schedule", channel_id=channel_id))
