"""Administrator sessions and security events. Two-factor authentication is not enabled."""
import hashlib
import ipaddress
import secrets
import sqlite3

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, logout_user, user_logged_in

from . import get_db
from .notifications import publish

bp = Blueprint("security", __name__, url_prefix="/security")
SESSION_KEY = "admin_session_token"


def init_db(app):
    with sqlite3.connect(app.config["DATABASE_PATH"]) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS admin_session (
            id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL, ip TEXT NOT NULL, country TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revoked INTEGER NOT NULL DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS admin_login_event (
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, ip TEXT NOT NULL,
            country TEXT NOT NULL DEFAULT '', success INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_admin_session_user ON admin_session(user_id,revoked)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_admin_login_ip ON admin_login_event(ip,created_at)")


def client_ip():
    # Nginx overwrites X-Real-IP. Trust it only on a loopback connection to Gunicorn.
    remote = request.remote_addr or ""
    raw = request.headers.get("X-Real-IP", "") if remote in ("127.0.0.1", "::1") else remote
    try:
        return str(ipaddress.ip_address(raw or remote))
    except ValueError:
        return "Bilinmiyor"


def country_for(db, ip):
    try:
        row = db.execute("SELECT country_name,country_code FROM media_user_isp_cache WHERE ip_address=?",
                         (ip,)).fetchone()
        return (row["country_name"] or row["country_code"] or "")[:100] if row else ""
    except sqlite3.Error:
        return ""


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def alert(db, key, title, body):
    publish(db, "security:" + key, "security", title, body)


def create_session(user_id, username, is_login):
    db = get_db()
    ip = client_ip()
    country = country_for(db, ip)
    previous = db.execute("""SELECT 1 FROM admin_login_event
        WHERE username=? AND success=1 AND ip!=? LIMIT 1""", (username, ip)).fetchone()
    known = db.execute("SELECT 1 FROM admin_login_event WHERE username=? AND success=1 AND ip=? LIMIT 1",
                       (username, ip)).fetchone()
    token = secrets.token_urlsafe(32)
    db.execute("""INSERT INTO admin_session(token_hash,user_id,ip,country,user_agent)
        VALUES(?,?,?,?,?)""", (digest(token), user_id, ip, country, (request.user_agent.string or "")[:250]))
    if is_login:
        event = db.execute("INSERT INTO admin_login_event(username,ip,country,success) VALUES(?,?,?,1)",
                           (username[:100], ip, country)).lastrowid
        if previous and not known:
            alert(db, "new-ip:" + str(event), "Yeni IP ile yönetici girişi",
                  username + " · " + ip + (" · " + country if country else ""))
    db.commit()
    session[SESSION_KEY] = token


def failed_login(username):
    db = get_db()
    ip = client_ip()
    country = country_for(db, ip)
    db.execute("INSERT INTO admin_login_event(username,ip,country,success) VALUES(?,?,?,0)",
               (str(username)[:100], ip, country))
    count = db.execute("""SELECT count(*) FROM admin_login_event WHERE ip=? AND success=0
        AND created_at >= datetime('now','-15 minutes')""", (ip,)).fetchone()[0]
    if count >= 5:
        bucket = db.execute("SELECT strftime('%Y%m%d%H', 'now')").fetchone()[0]
        alert(db, "failed:" + ip + ":" + bucket, "Şüpheli giriş denemeleri",
              ip + " adresinden son 15 dakikada en az 5 başarısız giriş.")
    db.execute("DELETE FROM admin_login_event WHERE created_at < datetime('now','-30 days')")
    db.commit()


def install(app):
    init_db(app)

    def logged_in(sender, user, **extra):
        create_session(user.id, user.username, True)
    user_logged_in.connect(logged_in, app, weak=False)

    @app.before_request
    def verify_session():
        if not current_user.is_authenticated or request.endpoint == "static":
            return
        token = session.get(SESSION_KEY)
        if not token:
            # Untracked cookies must authenticate again before becoming tracked.
            logout_user()
            if request.is_json or "/api/" in request.path:
                return jsonify(error="Yeniden giriş yapın."), 401
            return redirect(url_for("main.login"))
        db = get_db()
        row = db.execute("""SELECT id,revoked,last_seen < datetime('now','-60 seconds') AS stale FROM admin_session
            WHERE token_hash=? AND user_id=?""", (digest(token), current_user.id)).fetchone()
        if not row or row["revoked"]:
            logout_user()
            session.pop(SESSION_KEY, None)
            if request.is_json or "/api/" in request.path:
                return jsonify(error="Yönetici oturumu kapatıldı."), 401
            return redirect(url_for("main.login"))
        g.admin_session_id = row["id"]
        if row["stale"]:
            db.execute("UPDATE admin_session SET last_seen=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
            db.commit()



@bp.get("/")
@login_required
def index():
    db = get_db()
    token = session.get(SESSION_KEY, "")
    current_hash = digest(token)
    sessions = db.execute("""SELECT id,token_hash,ip,country,user_agent,created_at,last_seen
        FROM admin_session WHERE user_id=? AND revoked=0 ORDER BY last_seen DESC""",
        (current_user.id,)).fetchall()
    items = [{"id": r["id"], "ip": r["ip"], "country": r["country"], "agent": r["user_agent"],
              "created": r["created_at"], "seen": r["last_seen"], "current": r["token_hash"] == current_hash}
             for r in sessions]
    events = db.execute("""SELECT username,ip,country,success,created_at FROM admin_login_event
        ORDER BY id DESC LIMIT 100""").fetchall()
    return render_template("security.html", sessions=items, events=events)


@bp.post("/sessions/revoke-others")
@login_required
def revoke_others():
    db = get_db()
    db.execute("UPDATE admin_session SET revoked=1 WHERE user_id=? AND token_hash!=? AND revoked=0",
               (current_user.id, digest(session.get(SESSION_KEY, ""))))
    db.commit()
    return redirect(url_for("security.index"))


@bp.post("/sessions/<int:session_id>/revoke")
@login_required
def revoke(session_id):
    db = get_db()
    db.execute("""UPDATE admin_session SET revoked=1 WHERE id=? AND user_id=?
        AND token_hash!=?""", (session_id, current_user.id, digest(session.get(SESSION_KEY, ""))))
    db.commit()
    return redirect(url_for("security.index"))


def close_current():
    token = session.get(SESSION_KEY)
    if token:
        db = get_db()
        db.execute("UPDATE admin_session SET revoked=1 WHERE token_hash=? AND user_id=?",
                   (digest(token), current_user.id))
        db.commit()
        session.pop(SESSION_KEY, None)
