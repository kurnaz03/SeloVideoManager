"""Persistent, bounded error history for the administration panel."""
import hashlib
import re
import sqlite3

from flask import Blueprint, current_app, g, message_flashed, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db

bp = Blueprint("error_center", __name__, url_prefix="/errors")
MODULES = {"panel": "Panel", "transcodes": "Dönüştürme", "downloader": "İndirici",
           "servers": "Sunucular", "radio": "Radyo", "tv": "TV", "vod": "VOD", "other": "Diğer"}


def redact(value):
    value = str(value or "")[:12000]
    value = re.sub(r"([?&](?:password|passwd|token|api_key|apikey|key|secret|username|user)=)[^&\s]+",
                   r"\1[redacted]", value, flags=re.I)
    value = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", value, flags=re.I)
    value = re.sub(r"(/(?:live|movie|series)/)[^/\s]+/[^/\s]+/",
                   r"\1[redacted]/[redacted]/", value, flags=re.I)
    value = re.sub(r"(?i)(authorization:\s*(?:bearer|basic)\s+)\S+", r"\1[redacted]", value)
    return value


def init_db(app):
    with sqlite3.connect(app.config["DATABASE_PATH"]) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS panel_error_event (
            id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT NOT NULL UNIQUE,
            module TEXT NOT NULL, server TEXT NOT NULL DEFAULT '', message TEXT NOT NULL,
            occurrences INTEGER NOT NULL DEFAULT 1, resolved INTEGER NOT NULL DEFAULT 0,
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_panel_error_last ON panel_error_event(last_seen)")


def record_error(db, module, message, server=""):
    message, server = redact(message), redact(server)[:160]
    if not message.strip():
        return
    module = module if module in MODULES else "other"
    fingerprint = hashlib.sha256((module + "\n" + server + "\n" + message).encode()).hexdigest()
    db.execute("""INSERT INTO panel_error_event(fingerprint,module,server,message)
        VALUES(?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET
        occurrences=occurrences+1, resolved=0, last_seen=CURRENT_TIMESTAMP""",
        (fingerprint, module, server, message))
    db.execute("""DELETE FROM panel_error_event WHERE id IN
        (SELECT id FROM panel_error_event ORDER BY last_seen DESC,id DESC LIMIT -1 OFFSET 1000)""")
    db.commit()


def install(app):
    init_db(app)

    def capture_flash(sender, message, category, **extra):
        if category in ("error", "danger", "alert-danger"):
            endpoint = (request.endpoint or "panel").split(".")[0]
            module = {"balance": "servers", "radio_live": "radio", "tv_channels": "tv",
                      "vod_channels": "vod"}.get(endpoint, endpoint)
            g.setdefault("_pending_panel_errors", []).append((module, str(message)))

    message_flashed.connect(capture_flash, app, weak=False)

    @app.after_request
    def save_flashes(response):
        for module, message in g.pop("_pending_panel_errors", []):
            try:
                record_error(get_db(), module, message)
            except sqlite3.Error:
                get_db().rollback()
                app.logger.exception("Hata kaydı yazılamadı")
        return response

    @app.errorhandler(500)
    def internal_error(error):
        original = getattr(error, "original_exception", None)
        message = type(original).__name__ + ": " + str(original) if original else "HTTP 500"
        try:
            get_db().rollback()
            record_error(get_db(), "panel", message)
        except sqlite3.Error:
            get_db().rollback()
        return render_template("error_center_500.html"), 500


@bp.get("/")
@login_required
def index():
    module = request.args.get("module", "")
    state = request.args.get("state", "")
    where, params = ["1=1"], []
    if module in MODULES:
        where.append("module=?")
        params.append(module)
    if state in ("open", "resolved"):
        where.append("resolved=?")
        params.append(int(state == "resolved"))
    db = get_db()
    rows = db.execute("SELECT * FROM panel_error_event WHERE " + " AND ".join(where) +
                      " ORDER BY last_seen DESC,id DESC LIMIT 200", params).fetchall()
    counts = db.execute("SELECT count(*) AS total, coalesce(sum(resolved=0),0) AS open_count FROM panel_error_event").fetchone()
    return render_template("error_center.html", events=rows, modules=MODULES, selected_module=module,
                           state=state, counts=counts)


@bp.post("/<int:event_id>/resolve")
@login_required
def resolve(event_id):
    get_db().execute("UPDATE panel_error_event SET resolved=1 WHERE id=?", (event_id,))
    get_db().commit()
    return redirect(url_for("error_center.index"))


def safe_record(db, module, message, server=""):
    try:
        record_error(db, module, message, server)
    except sqlite3.Error:
        db.rollback()
        current_app.logger.exception("Hata kaydı yazılamadı")
