"""Radio Live setup: reusable video loops, categories and bouquet assignments."""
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

from . import get_db
from .radio_engine import stream_root
from .radio_stream_worker import parse_url

bp = Blueprint("radio_live", __name__, url_prefix="/radio-live")
MAX_BYTES = 100 * 1024 * 1024
RADIO_ID_BASE = 1_000_000_000
EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov"}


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
        if ext not in EXTENSIONS:
            raise ValueError("MP4, MKV, WebM veya MOV video seçin.")
        filename = uuid.uuid4().hex + ext
        path = _root() / filename
        size = 0
        with path.open("xb") as target:
            while chunk := upload.stream.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("Şablon video en fazla 100 MB olabilir.")
                target.write(chunk)
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,webm", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=True)
        info = json.loads(result.stdout)
        video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                      and not s.get("disposition", {}).get("attached_pic")), None)
        if not video:
            raise ValueError("Dosyada video akışı bulunamadı.")
        duration = float(info.get("format", {}).get("duration") or video.get("duration") or 0)
        if not math.isfinite(duration) or duration <= 0 or not video.get("width") or not video.get("height"):
            raise ValueError("Video süresi veya çözünürlüğü okunamadı.")
        db.execute("INSERT INTO radio_loop_template(name,filename,duration,width,height) VALUES(?,?,?,?,?)",
                   (name, filename, duration, int(video["width"]), int(video["height"])))
        db.commit()
        path = None
        flash("Loop şablonu yüklendi.", "success")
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
    if db.execute("SELECT 1 FROM radio_live_channel WHERE template_id=?", (template_id,)).fetchone():
        flash("Bu şablonu kullanan radyo kanalları var.", "error")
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
    return name, category_id, template_id, audio_url


@bp.get("/channels")
@login_required
def channels():
    db = get_db()
    items = db.execute("""SELECT c.*,g.name AS category_name,t.name AS template_name
        FROM radio_live_channel c JOIN radio_live_category g ON g.id=c.category_id
        JOIN radio_loop_template t ON t.id=c.template_id ORDER BY c.name COLLATE NOCASE""").fetchall()
    categories = db.execute("SELECT * FROM radio_live_category ORDER BY name COLLATE NOCASE").fetchall()
    templates = db.execute("SELECT id,name FROM radio_loop_template ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("radio_channels.html", channels=items, categories=categories, templates=templates)


@bp.post("/channels")
@login_required
def create_channel():
    db = get_db()
    try:
        values = _channel_values(db)
        db.execute("INSERT INTO radio_live_channel(name,category_id,template_id,audio_url) VALUES(?,?,?,?)", values)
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
        changed = db.execute("""UPDATE radio_live_channel SET name=?,category_id=?,template_id=?,audio_url=?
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
    changed = db.execute("""UPDATE radio_live_channel SET enabled=1,revision=revision+1,
        state='starting',last_error='' WHERE id=? AND enabled=0 AND state='stopped'""", (channel_id,)).rowcount
    db.commit()
    flash("Radyo yayını başlatılıyor." if changed else "Kanal başlatılamadı.", "success" if changed else "error")
    return redirect(url_for("radio_live.channels"))


@bp.post("/channels/<int:channel_id>/stop")
@login_required
def stop_channel(channel_id):
    db = get_db()
    db.execute("UPDATE radio_live_channel SET enabled=0,state='stopping' WHERE id=? AND enabled=1", (channel_id,))
    db.commit()
    flash("Radyo yayını durduruluyor.", "success")
    return redirect(url_for("radio_live.channels"))


@bp.post("/channels/<int:channel_id>/delete")
@login_required
def delete_channel(channel_id):
    db = get_db()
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


@bp.get("/channels/<int:channel_id>/hls/<filename>")
@login_required
def channel_hls(channel_id, filename):
    if not re.fullmatch(r"index\.m3u8|seg_\d+\.ts", filename):
        abort(404)
    row = get_db().execute("SELECT enabled,state FROM radio_live_channel WHERE id=?", (channel_id,)).fetchone()
    if not row or not row["enabled"] or row["state"] != "live":
        abort(404)
    directory = stream_root(current_app.config["DATABASE_PATH"]) / str(channel_id)
    response = send_from_directory(directory, filename, conditional=False,
                                   mimetype="application/vnd.apple.mpegurl" if filename.endswith(".m3u8") else "video/mp2t")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/channels/status")
@login_required
def channel_status():
    rows = get_db().execute("SELECT id,state,last_error FROM radio_live_channel").fetchall()
    response = jsonify(channels=[dict(row) for row in rows])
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
        f"""SELECT id,name,state FROM radio_live_channel WHERE id=? AND enabled=1
            AND category_id IN ({marks})""", (channel_id, *categories)).fetchone()
    if not channel:
        abort(404)
    if channel["state"] != "live":
        abort(503)
    directory = stream_root(current_app.config["DATABASE_PATH"]) / str(channel_id)
    if filename == "index.m3u8" and segment_url:
        try:
            playlist = (directory / filename).read_text(encoding="utf-8")
        except OSError:
            abort(503)
        playlist = re.sub(r"(?m)^seg_\d+\.ts$", lambda match: segment_url(match.group(0)), playlist)
        response = Response(playlist, mimetype="application/vnd.apple.mpegurl")
    else:
        response = send_from_directory(directory, filename, conditional=False,
            mimetype="application/vnd.apple.mpegurl" if filename.endswith(".m3u8") else "video/mp2t")
    try:
        session_id = _reserve_stream_slot(user, "radio", channel_id, channel["name"])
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
