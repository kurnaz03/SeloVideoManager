"""Per-user notification inbox backed by panel events and stable releases."""
import threading
import time
import sqlite3

from flask import Blueprint, current_app, jsonify, redirect, render_template, url_for
from flask_login import current_user, login_required
from . import get_db

bp = Blueprint("notifications", __name__, url_prefix="/notifications")
_started = False
_lock = threading.Lock()
TARGETS = {"security": "security.index", "backup": "backups.index", "update": "main.updates", "server": "system_health.index", "error": "error_center.index"}


def init_db(app):
    with sqlite3.connect(app.config["DATABASE_PATH"]) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS notification (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS notification_state (
            user_id INTEGER NOT NULL, notification_id INTEGER NOT NULL, revision INTEGER NOT NULL,
            dismissed INTEGER NOT NULL DEFAULT 0, read_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id,notification_id))""")


def publish(db, key, kind, title, body, revision=1):
    db.execute("""INSERT INTO notification(source_key,kind,title,body,revision) VALUES(?,?,?,?,?)
        ON CONFLICT(source_key) DO UPDATE SET title=excluded.title, body=excluded.body,
        revision=excluded.revision, updated_at=CURRENT_TIMESTAMP
        WHERE notification.revision != excluded.revision""", (key, kind, title, body[:1000], revision))


def sync_errors(db):
    db.execute("""INSERT INTO notification(source_key,kind,title,body,revision)
        SELECT 'error:' || id, CASE WHEN module='servers' THEN 'server' ELSE 'error' END,
          CASE WHEN module='servers' THEN 'Sunucu uyarısı' ELSE 'Panel hatası' END ||
          CASE WHEN server!='' THEN ' · ' || server ELSE '' END, substr(message,1,1000), occurrences
        FROM panel_error_event WHERE 1=1
        ON CONFLICT(source_key) DO UPDATE SET title=excluded.title,body=excluded.body,
        revision=excluded.revision,updated_at=CURRENT_TIMESTAMP
        WHERE notification.revision != excluded.revision""")
    db.commit()


def check_release(app):
    from .release_source import latest_version
    from .routes import _version_tuple
    with app.app_context():
        db = get_db()
        # Shared lease prevents every Gunicorn worker checking GitHub.
        minute = int(time.time()) // 300
        key = "notification-release-check"
        row = db.execute("SELECT value FROM app_setting WHERE key=?", (key,)).fetchone()
        if row and row["value"] == str(minute):
            return
        claimed = db.execute("""INSERT INTO app_setting(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            WHERE app_setting.value != excluded.value""", (key, str(minute))).rowcount
        db.commit()
        if not claimed:
            return
        try:
            latest = latest_version()
            if _version_tuple(latest) > _version_tuple(app.config["APP_VERSION"]):
                publish(db, "release:" + latest, "update", "Yeni sürüm mevcut",
                        "SeloVideoManager v" + latest + " kuruluma hazır.")
                db.commit()
        except (OSError, ValueError, TimeoutError):
            app.logger.info("Sürüm bildirimi kontrol edilemedi")


def ensure_worker(app):
    global _started
    if app.testing:
        return
    with _lock:
        if _started:
            return
        _started = True

    def loop():
        while True:
            try:
                check_release(app)
            except Exception:
                app.logger.exception("Bildirim sürüm kontrolü başarısız")
            time.sleep(300)
    threading.Thread(target=loop, name="notification-release", daemon=True).start()


def _rows(db):
    return db.execute("""SELECT n.*, CASE WHEN s.notification_id IS NULL THEN 0 ELSE 1 END AS is_read
        FROM notification n LEFT JOIN notification_state s
        ON s.notification_id=n.id AND s.user_id=? AND s.revision=n.revision
        WHERE coalesce(s.dismissed,0)=0 ORDER BY n.updated_at DESC,n.id DESC LIMIT 200""",
        (current_user.id,)).fetchall()


@bp.get("/")
@login_required
def index():
    db = get_db()
    sync_errors(db)
    return render_template("notifications.html", items=_rows(db), targets=TARGETS)


@bp.get("/count")
@login_required
def count():
    db = get_db()
    sync_errors(db)
    n = db.execute("""SELECT count(*) FROM notification n LEFT JOIN notification_state s
        ON s.notification_id=n.id AND s.user_id=? AND s.revision=n.revision
        WHERE s.notification_id IS NULL""", (current_user.id,)).fetchone()[0]
    return jsonify(unread=n)


@bp.post("/read")
@login_required
def read():
    db = get_db()
    sync_errors(db)
    db.execute("""INSERT INTO notification_state(user_id,notification_id,revision,dismissed)
        SELECT ?,id,revision,0 FROM notification WHERE 1=1
        ON CONFLICT(user_id,notification_id) DO NOTHING""", (current_user.id,))
    db.execute("""UPDATE notification_state SET revision=(SELECT revision FROM notification WHERE id=notification_id),
        dismissed=0,read_at=CURRENT_TIMESTAMP WHERE user_id=? AND revision !=
        (SELECT revision FROM notification WHERE id=notification_id)""", (current_user.id,))
    db.commit()
    return redirect(url_for("notifications.index"))


@bp.post("/<int:notification_id>/read")
@login_required
def read_one(notification_id):
    db = get_db()
    db.execute("""INSERT INTO notification_state(user_id,notification_id,revision,dismissed)
        SELECT ?,id,revision,0 FROM notification WHERE id=?
        ON CONFLICT(user_id,notification_id) DO UPDATE SET revision=excluded.revision,
        dismissed=0,read_at=CURRENT_TIMESTAMP""", (current_user.id, notification_id))
    db.commit()
    return redirect(url_for("notifications.index"))


@bp.post("/clear")
@login_required
def clear():
    db = get_db()
    db.execute("""UPDATE notification_state SET dismissed=1 WHERE user_id=? AND revision=
        (SELECT revision FROM notification WHERE id=notification_id)""", (current_user.id,))
    db.commit()
    return redirect(url_for("notifications.index"))


@bp.post("/<int:notification_id>/open")
@login_required
def open_item(notification_id):
    db = get_db()
    row = db.execute("SELECT kind,revision FROM notification WHERE id=?", (notification_id,)).fetchone()
    if not row:
        return redirect(url_for("notifications.index"))
    db.execute("""INSERT INTO notification_state(user_id,notification_id,revision,dismissed)
        VALUES(?,?,?,0) ON CONFLICT(user_id,notification_id) DO UPDATE SET
        revision=excluded.revision,dismissed=0,read_at=CURRENT_TIMESTAMP""",
        (current_user.id, notification_id, row["revision"]))
    db.commit()
    return redirect(url_for(TARGETS.get(row["kind"], "notifications.index")))


@bp.get("/preview")
@login_required
def preview():
    db = get_db()
    sync_errors(db)
    rows = _rows(db)[:6]
    unread = db.execute("""SELECT count(*) FROM notification n LEFT JOIN notification_state s
        ON s.notification_id=n.id AND s.user_id=? AND s.revision=n.revision
        WHERE s.notification_id IS NULL""", (current_user.id,)).fetchone()[0]
    return jsonify(unread=unread, items=[{"title": r["title"], "kind": r["kind"],
                   "read": bool(r["is_read"]), "updated_at": r["updated_at"]} for r in rows])
