"""TV channel configuration and Bouquet assignments."""
import json
import re
import sqlite3
from urllib.parse import urlsplit

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db

bp = Blueprint("tv_channels", __name__, url_prefix="/tv-channels")


def init_db(app):
    with app.app_context():
        from . import tv_epg, tv_epg_source, tv_epg_library
        db = get_db()
        db.executescript("""
        CREATE TABLE IF NOT EXISTS tv_category (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL COLLATE NOCASE UNIQUE
        );
        CREATE TABLE IF NOT EXISTS bouquet_tv_category (
            bouquet_id INTEGER NOT NULL REFERENCES bouquet(id) ON DELETE CASCADE,
            category_id INTEGER NOT NULL REFERENCES tv_category(id) ON DELETE CASCADE,
            PRIMARY KEY(bouquet_id,category_id)
        );
        CREATE TABLE IF NOT EXISTS tv_channel (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            category_id INTEGER NOT NULL REFERENCES tv_category(id) ON DELETE RESTRICT,
            source_url TEXT NOT NULL, logo_url TEXT NOT NULL DEFAULT '', epg_id TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'copy', profile_id INTEGER REFERENCES transcode_profile(id) ON DELETE SET NULL,
            manual_json TEXT NOT NULL DEFAULT '{}', use_main INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS tv_channel_server (
            channel_id INTEGER NOT NULL REFERENCES tv_channel(id) ON DELETE CASCADE,
            server_id INTEGER NOT NULL REFERENCES balance_server(id) ON DELETE CASCADE,
            PRIMARY KEY(channel_id,server_id)
        );
        """)
        columns = {r["name"] for r in db.execute("PRAGMA table_info(tv_channel)")}
        if "backup_url" not in columns:
            db.execute("ALTER TABLE tv_channel ADD COLUMN backup_url TEXT NOT NULL DEFAULT ''")
        tv_epg.init_db(db)
        tv_epg_source.init_db(db)
        tv_epg_library.init_db(db)
        db.commit()


def _name():
    name = request.form.get("name", "").strip()
    if not name or len(name) > 100:
        raise ValueError("Ad 1–100 karakter olmalıdır.")
    return name


def _url(value, optional=False):
    value = value.strip()
    if optional and not value:
        return ""
    try:
        parsed = urlsplit(value)
        port = parsed.port
        if (len(value) > 4096 or any(ord(c) < 33 or ord(c) == 127 for c in value)
                or parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or (port is not None and not 1 <= port <= 65535)):
            raise ValueError()
    except ValueError:
        raise ValueError("Geçerli bir HTTP(S) adresi girin.") from None
    return value


def _manual():
    values = {}
    choices = {"encoder": ("cpu", "nvidia", "qsv"), "codec": ("h264", "hevc"),
               "resolution": ("original", "1080", "720", "480"),
               "fps": ("original", "25", "30", "50", "60"), "audio": ("copy", "aac"),
               "format": ("hls",)}
    for key, allowed in choices.items():
        value = request.form.get(key, allowed[0])
        if value not in allowed:
            raise ValueError("Manuel yayın ayarı geçersiz.")
        values[key] = value
    try:
        bitrate = int(request.form.get("bitrate", "0") or "0")
    except ValueError:
        raise ValueError("Bitrate geçersiz.") from None
    if not 0 <= bitrate <= 100000:
        raise ValueError("Bitrate 0–100000 kbit/s arasında olmalıdır.")
    values["bitrate_kbps"] = bitrate
    return values


def _values(db):
    name = _name()
    category = request.form.get("category_id", type=int)
    if not db.execute("SELECT 1 FROM tv_category WHERE id=?", (category,)).fetchone():
        raise ValueError("TV kategorisi seçin.")
    source = _url(request.form.get("source_url", ""))
    logo = _url(request.form.get("logo_url", ""), optional=True)
    epg = request.form.get("epg_id", "").strip()
    if len(epg) > 200:
        raise ValueError("EPG ID en fazla 200 karakter olabilir.")
    mode = request.form.get("mode", "copy")
    if mode not in ("copy", "profile", "manual"):
        raise ValueError("Yayın modu geçersiz.")
    profile = request.form.get("profile_id", type=int) if mode == "profile" else None
    if mode == "profile" and not db.execute("SELECT 1 FROM transcode_profile WHERE id=?", (profile,)).fetchone():
        raise ValueError("Geçerli bir transcode profili seçin.")
    try:
        servers = sorted({int(x) for x in request.form.getlist("server_ids")})
    except ValueError:
        raise ValueError("Sunucu seçimi geçersiz.") from None
    main = int(request.form.get("use_main") == "1")
    for server in servers:
        if not db.execute("SELECT 1 FROM balance_server WHERE id=? AND agent_enabled=1 AND agent_token_hash!=''",
                          (server,)).fetchone():
            raise ValueError("Etkin bir balance sunucusu seçin.")
    if not main and not servers:
        raise ValueError("En az bir yayın sunucusu seçin.")
    manual = _manual() if mode == "manual" else {}
    return (name, category, source, logo, epg, mode, profile, json.dumps(manual), main), servers


def _servers(db, cid, servers):
    db.execute("DELETE FROM tv_channel_server WHERE channel_id=?", (cid,))
    db.executemany("INSERT INTO tv_channel_server(channel_id,server_id) VALUES(?,?)",
                   [(cid, sid) for sid in servers])


@bp.get("")
@login_required
def index():
    db = get_db()
    channels = db.execute("""SELECT c.*,g.name AS category_name,p.name AS profile_name
        FROM tv_channel c JOIN tv_category g ON g.id=c.category_id
        LEFT JOIN transcode_profile p ON p.id=c.profile_id ORDER BY c.name COLLATE NOCASE""").fetchall()
    metrics = _table_metrics(db)
    servers = db.execute("SELECT id,name FROM balance_server WHERE agent_enabled=1 ORDER BY name").fetchall()
    return render_template("tv_channels.html", channels=channels, metrics=metrics, servers=servers)


def _table_metrics(db):
    from .tv_runtime import TV_ID_BASE
    result = {}
    for row in db.execute("""SELECT c.id,c.enabled,c.revision,c.use_main,c.runtime_json,c.epg_id,c.epg_feed_id,
        (SELECT COUNT(*) FROM media_user_stream_session ss WHERE ss.media_type='live'
          AND ss.media_id=?+c.id AND datetime(ss.last_seen_at)>=datetime('now','-2 minutes')) AS clients
        FROM tv_channel c""", (TV_ID_BASE,)):
        try:
            config = json.loads(row["runtime_json"] or "{}")
        except (ValueError, TypeError):
            config = {}
        info = {key: config.get(key) for key in ("encoder", "height", "fps", "bitrate")
                if config.get(key)} if config.get("mode") == "encode" else {}
        result[row["id"]] = {"enabled": bool(row["enabled"]), "revision": row["revision"], "info": info,
            "epg_mapping": (row["epg_feed_id"], row["epg_id"]),
            "clients": row["clients"], "servers": [], "state": "starting" if row["enabled"] else "off",
            "uptime": None, "measured": {}}
    for row in db.execute("""SELECT c.id,0 AS server_id,'Ana sunucu' AS name,t.state,t.error,t.live_since,
        t.revision=c.revision AND t.seen_at>datetime('now','-90 seconds') AS fresh,
        CAST((julianday('now')-julianday(t.live_since))*86400 AS INTEGER) AS elapsed,t.info_json
        FROM tv_channel c LEFT JOIN tv_stream_state t ON t.channel_id=c.id AND t.server_id=0
        WHERE c.use_main=1
        UNION ALL
        SELECT c.id,s.id,s.name,t.state,t.error,t.live_since,
        t.revision=c.revision AND t.seen_at>datetime('now','-90 seconds'),
        CAST((julianday('now')-julianday(t.live_since))*86400 AS INTEGER),t.info_json
        FROM tv_channel c JOIN tv_channel_server cs ON cs.channel_id=c.id
        JOIN balance_server s ON s.id=cs.server_id
        LEFT JOIN tv_stream_state t ON t.channel_id=c.id AND t.server_id=s.id"""):
        item = result[row["id"]]
        state = "off" if not item["enabled"] else (row["state"] if row["fresh"] else
                "error" if row["state"] == "live" else "starting")
        try:
            measured = json.loads(row["info_json"] or "{}") if state == "live" else {}
        except (ValueError, TypeError):
            measured = {}
        error = "Ajan yanıtı gecikti." if item["enabled"] and not row["fresh"] and row["state"] == "live" else row["error"] or ""
        item["servers"].append({"id": row["server_id"], "name": row["name"], "state": state,
                                "error": error, "info": measured})
        if state == "live":
            item["state"] = "live"
            if measured and not item["measured"]:
                item["measured"] = measured
            if row["elapsed"] is not None:
                item["uptime"] = max(item["uptime"] or 0, max(0, row["elapsed"]))
        elif state == "error" and item["state"] != "live":
            item["state"] = "error"
    from .tv_epg_library import now_next
    guide = now_next(db, [item["epg_mapping"] for item in result.values()])
    for item in result.values():
        item["guide"] = guide.get(item.pop("epg_mapping"), {"current": None, "next": None})
    return result


@bp.get("/epg")
@login_required
def epg():
    return redirect(url_for("main.settings", _anchor="epg"))


@bp.post("/epg/feeds")
@bp.post("/epg/feeds/<int:feed_id>/<action>")
@login_required
def epg_feed_action(feed_id=None, action="save"):
    from . import tv_epg_library as library
    db = get_db()
    try:
        if action == "save":
            library.save(db, request.form.get("name"), request.form.get("url"),
                         request.form.get("hours", type=int), feed_id)
            message = "EPG kaynağı kaydedildi. Yenileme sıraya alındı."
        elif action == "refresh" and feed_id:
            library.refresh(db, feed_id)
            message = "EPG yenilemesi sıraya alındı."
        elif action == "delete" and feed_id:
            library.delete(db, feed_id)
            message = "EPG kaynağı silindi."
        else:
            raise ValueError("Geçersiz EPG işlemi.")
        flash(message, "success")
    except (ValueError, sqlite3.Error) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "EPG işlemi tamamlanamadı.", "error")
    return redirect(url_for("main.settings", _anchor="epg"))


@bp.get("/epg/feeds/<int:feed_id>/channels")
@login_required
def epg_feed_channels(feed_id):
    from . import tv_epg_library as library
    rows = library.search(get_db(), feed_id, request.args.get("q", ""))
    response = jsonify(channels=[dict(row) for row in rows])
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/table-status")
@login_required
def table_status():
    response = jsonify(channels=_table_metrics(get_db()))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/<int:channel_id>/start")
@login_required
def start(channel_id):
    from .tv_runtime import _config
    db = get_db()
    row = db.execute("SELECT * FROM tv_channel WHERE id=?", (channel_id,)).fetchone()
    if not row:
        abort(404)
    try:
        config = _config(row)
        db.execute("UPDATE tv_channel SET enabled=1,revision=revision+1,runtime_json=? WHERE id=? AND enabled=0",
                   (json.dumps(config), channel_id))
        db.commit()
        flash("TV yayını başlatma isteği gönderildi.", "success")
    except (ValueError, TypeError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("tv_channels.index"))


@bp.post("/<int:channel_id>/stop")
@login_required
def stop(channel_id):
    db = get_db()
    db.execute("UPDATE tv_channel SET enabled=0 WHERE id=?", (channel_id,))
    db.commit()
    flash("TV yayını durduruluyor.", "success")
    return redirect(url_for("tv_channels.index"))


@bp.get("/categories")
@login_required
def categories():
    db = get_db()
    rows = db.execute("""SELECT g.*, (SELECT COUNT(*) FROM tv_channel c WHERE c.category_id=g.id) AS channel_count
        FROM tv_category g ORDER BY g.name COLLATE NOCASE""").fetchall()
    links = {}
    for row in db.execute("""SELECT x.category_id,b.name FROM bouquet_tv_category x
        JOIN bouquet b ON b.id=x.bouquet_id ORDER BY b.name"""):
        links.setdefault(row["category_id"], []).append(row["name"])
    return render_template("tv_categories.html", categories=rows, links=links)


@bp.post("/categories")
@login_required
def category_create():
    db = get_db()
    try:
        db.execute("INSERT INTO tv_category(name) VALUES(?)", (_name(),))
        db.commit()
        flash("TV kategorisi oluşturuldu.", "success")
    except (ValueError, sqlite3.IntegrityError) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Bu kategori zaten var.", "error")
    return redirect(url_for("tv_channels.categories"))


@bp.post("/categories/<int:category_id>/edit")
@login_required
def category_edit(category_id):
    db = get_db()
    try:
        if not db.execute("UPDATE tv_category SET name=? WHERE id=?", (_name(), category_id)).rowcount:
            abort(404)
        db.commit()
        flash("TV kategorisi güncellendi.", "success")
    except (ValueError, sqlite3.IntegrityError) as exc:
        db.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Bu kategori zaten var.", "error")
    return redirect(url_for("tv_channels.categories"))


@bp.post("/categories/<int:category_id>/delete")
@login_required
def category_delete(category_id):
    db = get_db()
    try:
        db.execute("DELETE FROM tv_category WHERE id=?", (category_id,))
        db.commit()
        flash("TV kategorisi silindi.", "success")
    except sqlite3.IntegrityError:
        db.rollback()
        flash("Bu kategoride kanallar var. Önce kanalları taşıyın.", "error")
    return redirect(url_for("tv_channels.categories"))


@bp.route("/new", methods=["GET", "POST"])
@bp.route("/<int:channel_id>/edit", methods=["GET", "POST"])
@login_required
def channel_form(channel_id=None):
    db = get_db()
    channel = db.execute("SELECT * FROM tv_channel WHERE id=?", (channel_id,)).fetchone() if channel_id else None
    if channel_id and not channel:
        abort(404)
    if channel and channel["enabled"]:
        flash("Düzenlemek için önce yayını durdurun.", "error")
        return redirect(url_for("tv_channels.index"))
    if request.method == "POST":
        try:
            values, servers = _values(db)
            backup = _url(request.form.get("backup_url", ""), optional=True)
            if backup and backup == values[2]:
                raise ValueError("Yedek kaynak ana kaynakla aynı olamaz.")
            feed_id = request.form.get("epg_feed_id", type=int)
            epg_id = values[4]
            if epg_id and (not feed_id or not db.execute(
                "SELECT 1 FROM tv_epg_feed_channel WHERE feed_id=? AND epg_id=?",
                (feed_id, epg_id)).fetchone()):
                raise ValueError("Seçilen EPG kanalı bu kaynakta bulunamadı.")
            if not epg_id:
                feed_id = None
            if channel_id:
                db.execute("""UPDATE tv_channel SET name=?,category_id=?,source_url=?,logo_url=?,epg_id=?,
                    mode=?,profile_id=?,manual_json=?,use_main=? WHERE id=?""", (*values, channel_id))
            else:
                channel_id = db.execute("""INSERT INTO tv_channel(name,category_id,source_url,logo_url,epg_id,
                    mode,profile_id,manual_json,use_main) VALUES(?,?,?,?,?,?,?,?,?)""", values).lastrowid
            db.execute("UPDATE tv_channel SET epg_feed_id=?,backup_url=? WHERE id=?", (feed_id, backup, channel_id))
            _servers(db, channel_id, servers)
            db.commit()
            flash("TV kanal ayarları kaydedildi.", "success")
            return redirect(url_for("tv_channels.index"))
        except (ValueError, sqlite3.IntegrityError) as exc:
            db.rollback()
            flash(str(exc) if isinstance(exc, ValueError) else "Kanal adı zaten var veya kayıt geçersiz.", "error")
    categories = db.execute("SELECT id,name FROM tv_category ORDER BY name").fetchall()
    servers = db.execute("""SELECT id,name FROM balance_server WHERE agent_enabled=1
        AND agent_token_hash!='' ORDER BY name""").fetchall()
    profiles = db.execute("SELECT id,name FROM transcode_profile ORDER BY name").fetchall()
    selected = {r["server_id"] for r in db.execute("SELECT server_id FROM tv_channel_server WHERE channel_id=?", (channel_id,))}
    from .tv_epg_library import feeds
    return render_template("tv_channel_form.html", channel=channel, categories=categories, servers=servers,
                           profiles=profiles, selected=selected, epg_feeds=feeds(db),
                           manual=json.loads(channel["manual_json"]) if channel else {})


@bp.post("/<int:channel_id>/delete")
@login_required
def channel_delete(channel_id):
    db = get_db()
    changed = db.execute("DELETE FROM tv_channel WHERE id=? AND enabled=0", (channel_id,)).rowcount
    db.commit()
    flash("TV kanalı silindi." if changed else "Önce yayını durdurun.", "success" if changed else "error")
    return redirect(url_for("tv_channels.index"))


