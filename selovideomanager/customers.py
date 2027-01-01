import io
import ipaddress
import json
import mimetypes
import secrets
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
import base64
import hashlib
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.security import check_password_hash
from flask_login import current_user, login_required

from . import get_db
from .movies import _media_root

bp = Blueprint("customers", __name__)


def init_db(app):
    with app.app_context():
        db = get_db()
        columns = {
            row["name"] for row in db.execute("PRAGMA table_info(media_user)").fetchall()
        }
        for name, declaration in (
            ("m3u_token", "TEXT"),
            ("m3u_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("password_hash", "TEXT"),
            ("password_encrypted", "TEXT"),
            ("max_connections", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if name not in columns:
                db.execute(f"ALTER TABLE media_user ADD COLUMN {name} {declaration}")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_media_user_m3u_token ON media_user(m3u_token) WHERE m3u_token IS NOT NULL"
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS media_user_stream_session (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES media_user(id) ON DELETE CASCADE,
                started_at TEXT NOT NULL,
                ip_address TEXT,
                media_type TEXT,
                media_id INTEGER,
                media_title TEXT,
                client_key TEXT,
                active_requests INTEGER NOT NULL DEFAULT 1
            )"""
        )
        session_columns = {row["name"] for row in db.execute("PRAGMA table_info(media_user_stream_session)").fetchall()}
        for name, declaration in (
            ("ip_address", "TEXT"), ("media_type", "TEXT"), ("media_id", "INTEGER"),
            ("media_title", "TEXT"), ("last_seen_at", "TEXT"),
            ("client_key", "TEXT"), ("active_requests", "INTEGER NOT NULL DEFAULT 1"), ("server_id", "INTEGER"),
        ):
            if name not in session_columns:
                db.execute(f"ALTER TABLE media_user_stream_session ADD COLUMN {name} {declaration}")
        db.execute(
            "UPDATE media_user_stream_session SET last_seen_at = started_at "
            "WHERE last_seen_at IS NULL OR trim(last_seen_at) = ''"
        )
        # Old per-request rows cannot be safely mapped to a device slot; discard those legacy live records.
        db.execute(
            "DELETE FROM media_user_stream_session WHERE client_key IS NULL OR trim(client_key) = ''"
        )
        db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_media_user_stream_client
               ON media_user_stream_session(user_id, client_key)
               WHERE client_key IS NOT NULL"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS media_user_isp_cache (
                ip_address TEXT PRIMARY KEY, isp_name TEXT NOT NULL DEFAULT '',
                country_name TEXT NOT NULL DEFAULT '', country_code TEXT NOT NULL DEFAULT '',
                country_flag_url TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL
            )"""
        )
        cache_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(media_user_isp_cache)").fetchall()
        }
        if "country_name" not in cache_columns:
            db.execute("ALTER TABLE media_user_isp_cache ADD COLUMN country_name TEXT NOT NULL DEFAULT ''")
        if "country_code" not in cache_columns:
            db.execute("ALTER TABLE media_user_isp_cache ADD COLUMN country_code TEXT NOT NULL DEFAULT ''")
        if "country_flag_url" not in cache_columns:
            db.execute("ALTER TABLE media_user_isp_cache ADD COLUMN country_flag_url TEXT NOT NULL DEFAULT ''")
        db.execute("""CREATE TABLE IF NOT EXISTS viewer_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
            user_id INTEGER NOT NULL, media_type TEXT NOT NULL, media_id INTEGER NOT NULL,
            title TEXT NOT NULL, started_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_viewer_activity_session ON viewer_activity(session_id, id DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_viewer_activity_start ON viewer_activity(started_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_viewer_activity_seen ON viewer_activity(last_seen_at)")
        db.execute("""CREATE TABLE IF NOT EXISTS stream_disconnect (
            user_id INTEGER NOT NULL, client_key TEXT NOT NULL, media_type TEXT NOT NULL,
            media_id INTEGER NOT NULL, until_at TEXT NOT NULL,
            PRIMARY KEY (user_id, client_key, media_type, media_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS subscription_renewal (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            user_name TEXT NOT NULL, days INTEGER NOT NULL,
            previous_expiry TEXT NOT NULL, new_expiry TEXT NOT NULL,
            renewed_at TEXT NOT NULL, renewed_by TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_subscription_renewal_user ON subscription_renewal(user_id, id)")
        users = db.execute("SELECT id FROM media_user WHERE m3u_token IS NULL OR m3u_token = ''").fetchall()
        for user in users:
            db.execute(
                "UPDATE media_user SET m3u_token = ? WHERE id = ?",
                (secrets.token_urlsafe(32), user["id"]),
            )
        db.commit()


def new_token():
    return secrets.token_urlsafe(32)


def _password_cipher():
    secret = str(current_app.config["SECRET_KEY"]).encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key)


def encrypt_password(password):
    return _password_cipher().encrypt(password.encode("utf-8")).decode("ascii")


def decrypt_password(value):
    if not value:
        return None
    try:
        return _password_cipher().decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return None


def _user_query():
    db = get_db()
    rows = db.execute(
        """SELECT u.id, u.name, u.username, u.notes, u.active, u.package_id,
                  u.package_assigned_at, u.expires_at, u.m3u_token, u.m3u_enabled,
                  u.password_encrypted, u.max_connections,
                  p.name AS package_name, p.duration_value, p.duration_unit, p.active AS package_active,
                  (SELECT COUNT(*) FROM media_user_bouquet ub WHERE ub.user_id = u.id) AS extra_bouquet_count,
                  (SELECT COUNT(*) FROM service_package_bouquet pb WHERE pb.package_id = u.package_id) AS package_bouquet_count
           FROM media_user u LEFT JOIN service_package p ON p.id = u.package_id
           ORDER BY u.created_at DESC, u.id DESC"""
    ).fetchall()
    return rows


def _client_ip():
    remote = request.remote_addr or ""
    candidate = request.headers.get("X-Real-IP", "").strip() or remote
    try:
        remote_ip = ipaddress.ip_address(remote)
        if remote_ip.is_loopback or remote_ip.is_private:
            forwarded = request.headers.get("X-Forwarded-For", "").split(",")
            if forwarded and forwarded[-1].strip():
                candidate = forwarded[-1].strip()
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return ""


def _lookup_network(ip_address):
    try:
        parsed = ipaddress.ip_address(ip_address)
    except ValueError:
        return {"isp_name": "", "country_name": "", "country_code": "", "country_flag_url": ""}
    if not parsed.is_global:
        return {"isp_name": "", "country_name": "", "country_code": "", "country_flag_url": ""}
    db = get_db()
    now = datetime.now(timezone.utc)
    cache_key = hashlib.sha256(str(parsed).encode("ascii")).hexdigest()
    cached = db.execute(
        "SELECT isp_name, country_name, country_code, country_flag_url, checked_at "
        "FROM media_user_isp_cache WHERE ip_address = ?", (cache_key,)
    ).fetchone()
    if cached:
        try:
            checked = datetime.fromisoformat(cached["checked_at"])
            has_flag = bool(cached["country_code"] and cached["country_flag_url"])
            ttl = timedelta(days=30) if has_flag else timedelta(minutes=15)
            if now - checked < ttl:
                return {
                    "isp_name": cached["isp_name"],
                    "country_name": cached["country_name"],
                    "country_code": cached["country_code"],
                    "country_flag_url": cached["country_flag_url"],
                }
        except ValueError:
            pass
    isp_name = country_name = country_code = country_flag_url = ""
    try:
        url = (
            f"https://ipwho.is/{urllib.parse.quote(str(parsed), safe=':')}"
            "?fields=success,connection,country,country_code,flag.img"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "SeloVideoManager/1.9.0"})
        with urllib.request.urlopen(req, timeout=2.5) as response:
            payload = json.loads(response.read(65536).decode("utf-8"))
        connection = payload.get("connection") or {}
        if payload.get("success") is True:
            isp_name = str(connection.get("isp") or "")[:160]
            country_name = str(payload.get("country") or "")[:100]
            code = str(payload.get("country_code") or "").upper()
            country_code = code if len(code) == 2 and code.isalpha() else ""
            flag_data = payload.get("flag") or {}
            flag_url = str(flag_data.get("img") or "")
            flag_prefix = "https://cdn.ipwhois.io/flags/"
            flag_name = flag_url[len(flag_prefix):] if flag_url.startswith(flag_prefix) else ""
            if flag_name.lower() == f"{country_code.lower()}.svg" and country_code:
                country_flag_url = flag_url
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    db.execute(
        "INSERT INTO media_user_isp_cache "
        "(ip_address, isp_name, country_name, country_code, country_flag_url, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(ip_address) DO UPDATE SET "
        "isp_name = excluded.isp_name, country_name = excluded.country_name, "
        "country_code = excluded.country_code, country_flag_url = excluded.country_flag_url, "
        "checked_at = excluded.checked_at",
        (cache_key, isp_name, country_name, country_code, country_flag_url, now.isoformat()),
    )
    db.commit()
    return {"isp_name": isp_name, "country_name": country_name, "country_code": country_code, "country_flag_url": country_flag_url}


@bp.get("/users/create")
@login_required
def create():
    db = get_db()
    packages = db.execute(
        """SELECT id, name, duration_value, duration_unit
           FROM service_package WHERE active = 1 ORDER BY name COLLATE NOCASE"""
    ).fetchall()
    bouquets = db.execute(
        "SELECT id, name FROM bouquet ORDER BY name COLLATE NOCASE"
    ).fetchall()
    return render_template("user_create.html", packages=packages, bouquets=bouquets)


@bp.get("/users")
@login_required
def index():
    db = get_db()
    packages = db.execute(
        "SELECT id, name, duration_value, duration_unit, active FROM service_package ORDER BY name COLLATE NOCASE"
    ).fetchall()
    bouquets = db.execute(
        "SELECT id, name FROM bouquet ORDER BY name COLLATE NOCASE"
    ).fetchall()
    users = _user_query()
    links = {}
    passwords = {}
    xtream_ready = {}
    for user in users:
        password = decrypt_password(user["password_encrypted"])
        passwords[user["id"]] = password
        xtream_ready[user["id"]] = bool(password)
        links[user["id"]] = (
            url_for(
                "customers.xtream_playlist", username=user["username"], password=password,
                type="m3u_plus", _external=True,
            ) if password else url_for(
                "customers.playlist", token=user["m3u_token"], _external=True
            )
        )
    from .public_ports import get_ports, get_m3u_base, with_m3u_base
    m3u_port = get_ports(db)["m3u"]
    m3u_base = get_m3u_base(db)
    links = {user_id: with_m3u_base(link, m3u_port, m3u_base) for user_id, link in links.items()}
    user_bouquets = {
        user["id"]: {
            row["bouquet_id"] for row in db.execute(
                "SELECT bouquet_id FROM media_user_bouquet WHERE user_id = ?", (user["id"],)
            ).fetchall()
        }
        for user in users
    }
    active_before = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    db.execute("DELETE FROM media_user_stream_session WHERE last_seen_at < ?", (active_before,))
    db.commit()
    active_sessions = db.execute(
        "SELECT user_id, ip_address, media_type, media_title, started_at FROM media_user_stream_session "
        "WHERE last_seen_at >= ? ORDER BY started_at DESC",
        (active_before,),
    ).fetchall()
    user_streams = {user["id"]: [] for user in users}
    for session in active_sessions:
        if session["user_id"] in user_streams:
            stream = dict(session)
            stream.update(_lookup_network(stream["ip_address"] or ""))
            user_streams[session["user_id"]].append(stream)
    now = datetime.now(timezone.utc)
    user_statuses = {}
    for user in users:
        if not user["active"] or not user["m3u_enabled"]:
            user_statuses[user["id"]] = "disabled"
            continue
        if user["package_id"] is not None and not user["package_active"]:
            user_statuses[user["id"]] = "expired"
            continue
        expiry_value = user["expires_at"]
        if expiry_value:
            try:
                expiry = datetime.fromisoformat(expiry_value)
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry <= now:
                    user_statuses[user["id"]] = "expired"
                    continue
            except ValueError:
                user_statuses[user["id"]] = "expired"
                continue
        user_statuses[user["id"]] = "active"
    active_user_count = sum(status == "active" for status in user_statuses.values())
    online_user_count = sum(bool(user_streams.get(user["id"])) for user in users)
    return render_template(
        "users.html", users=users, packages=packages, bouquets=bouquets,
        links=links, passwords=passwords, xtream_ready=xtream_ready,
        server_url=request.url_root.rstrip("/"), user_bouquets=user_bouquets,
        user_streams=user_streams, user_statuses=user_statuses,
        active_user_count=active_user_count, online_user_count=online_user_count,
    )


def subscription_overview(days=7):
    """Return active accounts grouped by their subscription expiry."""
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=days)
    rows = get_db().execute(
        """SELECT u.id, u.name, u.username, u.expires_at, p.name AS package_name
           FROM media_user u LEFT JOIN service_package p ON p.id = u.package_id
           WHERE u.active = 1 AND (u.expires_at IS NULL OR u.expires_at = ''
              OR julianday(u.expires_at) <= julianday(?))
           ORDER BY u.id""", (horizon.isoformat(),)
    ).fetchall()
    upcoming, expired = [], []
    unlimited = 0
    for row in rows:
        value = row["expires_at"]
        if not value:
            unlimited += 1
            continue
        try:
            expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            expiry = expiry.astimezone(timezone.utc)
        except (ValueError, TypeError):
            continue
        seconds = (expiry - now).total_seconds()
        item = {
            "id": row["id"], "name": row["name"], "username": row["username"],
            "package_name": row["package_name"] or "Paket yok",
            "expires_at": expiry.isoformat(),
            "expiry_text": expiry.strftime("%d.%m.%Y %H:%M UTC"),
            "remaining_hours": max(1, int((seconds + 3599) // 3600)),
            "remaining_days": max(1, int((seconds + 86399) // 86400)),
        }
        if now < expiry <= horizon:
            upcoming.append(item)
        elif expiry <= now:
            expired.append(item)
    upcoming.sort(key=lambda item: item["expires_at"])
    expired.sort(key=lambda item: item["expires_at"], reverse=True)
    return {"upcoming": upcoming, "expired": expired, "unlimited": unlimited}


@bp.get("/subscriptions")
@login_required
def subscriptions():
    try:
        days = int(request.args.get("days", 7))
    except (ValueError, TypeError):
        days = 7
    if days not in {3, 7, 14, 30}:
        days = 7
    view = request.args.get("view", "upcoming")
    if view not in {"upcoming", "today", "expired", "history"}:
        view = "upcoming"
    overview = subscription_overview(days)
    today = datetime.now().astimezone().date()
    overview["today"] = [item for item in overview["upcoming"]
                         if datetime.fromisoformat(item["expires_at"]).astimezone().date() == today]
    history = get_db().execute(
        "SELECT * FROM subscription_renewal ORDER BY id DESC LIMIT 100"
    ).fetchall() if view == "history" else []
    return render_template("subscriptions.html", days=days, view=view, history=history, **overview)


@bp.post("/subscriptions/<int:user_id>/renew")
@login_required
def renew_subscription(user_id):
    try:
        days = int(request.form.get("days", "0"))
    except (ValueError, TypeError):
        days = 0
    if days not in {30, 90, 180, 365}:
        flash("Yenileme süresi geçersiz.", "error")
        return redirect(url_for("customers.subscriptions"))
    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        user = db.execute("SELECT id, name, expires_at FROM media_user WHERE id = ?", (user_id,)).fetchone()
        if not user or not user["expires_at"]:
            raise ValueError("Kullanıcı bulunamadı veya abonelik süresiz.")
        try:
            old = datetime.fromisoformat(user["expires_at"].replace("Z", "+00:00"))
        except (ValueError, TypeError):
            raise ValueError("Abonelik bitiş tarihi geçersiz.")
        if old.tzinfo is None:
            old = old.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        new_expiry = max(now, old.astimezone(timezone.utc)) + timedelta(days=days)
        db.execute("UPDATE media_user SET expires_at = ? WHERE id = ?", (new_expiry.isoformat(), user_id))
        db.execute(
            """INSERT INTO subscription_renewal
               (user_id, user_name, days, previous_expiry, new_expiry, renewed_at, renewed_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, user["name"], days, old.isoformat(), new_expiry.isoformat(),
             now.isoformat(), str(current_user.username)),
        )
        db.commit()
        flash(f"Abonelik {days} gün uzatıldı.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    except Exception:
        db.rollback()
        current_app.logger.exception("Abonelik yenileme başarısız")
        flash("Abonelik yenilenemedi.", "error")
    return redirect(url_for("customers.subscriptions", view="history"))


@bp.get("/users/active-streams")
@login_required
def active_streams_status():
    db = get_db()
    active_before = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    db.execute("DELETE FROM media_user_stream_session WHERE last_seen_at < ?", (active_before,))
    rows = db.execute(
        """SELECT user_id, ip_address, media_type, media_title, started_at
           FROM media_user_stream_session
           WHERE last_seen_at >= ?
           ORDER BY started_at DESC""",
        (active_before,),
    ).fetchall()
    db.commit()
    grouped = {}
    for row in rows:
        stream = dict(row)
        stream.update(_lookup_network(stream["ip_address"] or ""))
        grouped.setdefault(str(stream["user_id"]), []).append(stream)
    response = jsonify(grouped)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/users/<int:user_id>/rotate-token")
@login_required
def rotate_token(user_id):
    db = get_db()
    changed = db.execute(
        "UPDATE media_user SET m3u_token = ? WHERE id = ?",
        (new_token(), user_id),
    ).rowcount
    db.commit()
    if changed:
        flash("M3U anahtarı yenilendi. Önceki bağlantı artık kullanılamaz.", "success")
    else:
        flash("Kullanıcı bulunamadı.", "error")
    return redirect(url_for("customers.index") + f"#user-{user_id}")


def _user_is_active(user):
    if not user:
        return None
    if user["package_id"] is not None and not user["package_active"]:
        return None
    expires_at = user["expires_at"]
    if expires_at:
        try:
            expiry = datetime.fromisoformat(expires_at)
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry <= datetime.now(timezone.utc):
                return None
        except ValueError:
            return None
    return user


def _active_user(token):
    db = get_db()
    user = db.execute(
        """SELECT u.*, p.active AS package_active
           FROM media_user u LEFT JOIN service_package p ON p.id = u.package_id
           WHERE u.m3u_token = ? AND u.m3u_enabled = 1 AND u.active = 1""",
        (token,),
    ).fetchone()
    return _user_is_active(user)


def _active_xtream_user(username, password):
    if not username or not password:
        return None
    user = get_db().execute(
        """SELECT u.*, p.active AS package_active
           FROM media_user u LEFT JOIN service_package p ON p.id = u.package_id
           WHERE u.username = ? COLLATE NOCASE AND u.m3u_enabled = 1 AND u.active = 1""",
        (username,),
    ).fetchone()
    if not user or not user["password_hash"] or not check_password_hash(user["password_hash"], password):
        return None
    return _user_is_active(user)


def _allowed_categories(user):
    db = get_db()
    movie_ids = {
        row["category_id"] for row in db.execute(
            """SELECT DISTINCT mc.category_id
               FROM media_user_bouquet ub
               JOIN bouquet_movie_category mc ON mc.bouquet_id = ub.bouquet_id
               WHERE ub.user_id = ?""",
            (user["id"],),
        ).fetchall()
    }
    series_ids = {
        row["category_id"] for row in db.execute(
            """SELECT DISTINCT sc.category_id
               FROM media_user_bouquet ub
               JOIN bouquet_series_category sc ON sc.bouquet_id = ub.bouquet_id
               WHERE ub.user_id = ?""",
            (user["id"],),
        ).fetchall()
    }
    live_ids = {
        row["category_id"] for row in db.execute(
            """SELECT DISTINCT lc.category_id
               FROM media_user_bouquet ub
               JOIN bouquet_live_category lc ON lc.bouquet_id = ub.bouquet_id
               WHERE ub.user_id = ?""",
            (user["id"],),
        ).fetchall()
    }
    if user["package_id"] is not None:
        movie_ids.update(
            row["category_id"] for row in db.execute(
                """SELECT DISTINCT mc.category_id
                   FROM service_package_bouquet pb
                   JOIN bouquet_movie_category mc ON mc.bouquet_id = pb.bouquet_id
                   WHERE pb.package_id = ?""",
                (user["package_id"],),
            ).fetchall()
        )
        series_ids.update(
            row["category_id"] for row in db.execute(
                """SELECT DISTINCT sc.category_id
                   FROM service_package_bouquet pb
                   JOIN bouquet_series_category sc ON sc.bouquet_id = pb.bouquet_id
                   WHERE pb.package_id = ?""",
                (user["package_id"],),
            ).fetchall()
        )
        live_ids.update(
            row["category_id"] for row in db.execute(
                """SELECT DISTINCT lc.category_id
                   FROM service_package_bouquet pb
                   JOIN bouquet_live_category lc ON lc.bouquet_id = pb.bouquet_id
                   WHERE pb.package_id = ?""",
                (user["package_id"],),
            ).fetchall()
        )
    return movie_ids, series_ids, live_ids

def _clean_tag(value):
    return " ".join(str(value or "").replace('"', "").replace(",", " ").split())


def _checked_media_path(relative_path):
    root = _media_root().resolve()
    path = (root / relative_path).resolve(strict=True)
    if not path.is_file() or not path.is_relative_to(root):
        abort(404)
    return path


def _available_media_file(relative_path):
    if not relative_path:
        return None
    try:
        return _checked_media_path(relative_path)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _media_extension(relative_path):
    suffix = Path(str(relative_path or "")).suffix.lower().lstrip(".")
    return suffix if suffix.isalnum() and len(suffix) <= 8 else "mp4"


def _playlist_response(user, auth_mode, token=None, password=None):
    movie_categories, series_categories, live_categories = _allowed_categories(user)
    db = get_db()
    entries = []
    if movie_categories:
        ids = sorted(movie_categories)
        marks = ",".join("?" for _ in ids)
        entries.extend(
            ("movie", row) for row in db.execute(
                f"""SELECT m.id, m.title, m.release_year, c.name AS category_name
                    FROM movie m JOIN movie_category c ON c.id = m.category_id
                    WHERE m.present = 1 AND m.category_id IN ({marks})
                    ORDER BY c.name COLLATE NOCASE, m.title COLLATE NOCASE""",
                ids,
            ).fetchall()
        )
    if series_categories:
        ids = sorted(series_categories)
        marks = ",".join("?" for _ in series_categories)
        entries.extend(
            ("episode", row) for row in db.execute(
                f"""SELECT ep.id, ep.name, ep.episode_number, ep.relative_path,
                           ss.season_number, s.name AS series_name,
                           c.name AS category_name
                    FROM series_episode ep
                    JOIN tv_series s ON s.id = ep.series_id
                    JOIN series_season ss ON ss.id = ep.season_id
                    JOIN series_category c ON c.id = s.category_id
                    WHERE s.category_id IN ({marks})
                      AND ep.relative_path IS NOT NULL
                      AND trim(ep.relative_path) <> ''
                    ORDER BY c.name COLLATE NOCASE, s.name COLLATE NOCASE,
                             ss.season_number, ep.episode_number""",
                ids,
            ).fetchall()
        )
    if live_categories:
        ids = sorted(live_categories)
        marks = ",".join("?" for _ in ids)
        entries.extend(
            ("live", row) for row in db.execute(
                f"""SELECT ch.id, ch.name, ch.access_token, c.name AS category_name
                    FROM vod_live_channel ch
                    JOIN live_channel_category c ON c.id = ch.live_category_id
                    WHERE ch.is_enabled = 1 AND ch.live_category_id IN ({marks})
                    ORDER BY c.name COLLATE NOCASE, ch.name COLLATE NOCASE""",
                ids,
            ).fetchall()
        )
    from .radio_live import allowed_radio_categories
    radio_categories = allowed_radio_categories(user)
    if radio_categories:
        ids = sorted(radio_categories)
        marks = ",".join("?" for _ in ids)
        entries.extend(
            ("radio", row) for row in db.execute(
                f"""SELECT ch.id,ch.name,c.name AS category_name FROM radio_live_channel ch
                    JOIN radio_live_category c ON c.id=ch.category_id
                    WHERE ch.enabled=1 AND ch.category_id IN ({marks})
                    ORDER BY c.name COLLATE NOCASE,ch.name COLLATE NOCASE""", ids
            ).fetchall()
        )
    from .tv_runtime import allowed_tv_categories
    tv_categories = allowed_tv_categories(user)
    if tv_categories:
        ids = sorted(tv_categories)
        marks = ",".join("?" for _ in ids)
        entries.extend(("tv", row) for row in db.execute(
            f"""SELECT ch.id,ch.name,c.name AS category_name FROM tv_channel ch
                JOIN tv_category c ON c.id=ch.category_id
                WHERE ch.enabled=1 AND ch.category_id IN ({marks}) ORDER BY c.name,ch.name""", ids))
    from .public_ports import get_ports, get_m3u_base, with_m3u_base
    m3u_port = get_ports(db)["m3u"]
    m3u_base = get_m3u_base(db)
    lines = ["#EXTM3U"]
    for kind, item in entries:
        if kind == "movie":
            title = item["title"]
            if item["release_year"]:
                title = f"{title} ({item['release_year']})"
            if auth_mode == "xtream":
                media_url = url_for(
                    "customers.xtream_movie_stream", username=user["username"],
                    password=password, movie_id=item["id"], _external=True,
                )
            else:
                media_url = url_for(
                    "customers.movie_stream", token=token, movie_id=item["id"], _external=True
                )
        elif kind == "episode":
            if _available_media_file(item["relative_path"]) is None:
                continue
            title = (
                f"{item['series_name']} "
                f"S{int(item['season_number'])}E{int(item['episode_number'])}"
            )
            extension = _media_extension(item["relative_path"])
            if auth_mode == "xtream":
                media_url = url_for(
                    "customers.xtream_episode_stream", username=user["username"],
                    password=password, episode_id=item["id"], extension=extension,
                    _external=True,
                )
            else:
                media_url = url_for(
                    "customers.episode_stream", token=token, episode_id=item["id"],
                    extension=extension, _external=True
                )
        elif kind == "tv":
            from .tv_runtime import TV_ID_BASE
            title = item["name"]
            if auth_mode == "xtream":
                media_url = url_for("customers.xtream_live_channel", username=user["username"],
                    password=password, channel_id=TV_ID_BASE + item["id"], _external=True)
            else:
                media_url = url_for("tv_runtime.token_stream", token=token,
                    cid=item["id"], filename="index.m3u8", _external=True)
        elif kind == "radio":
            title = item["name"]
            if auth_mode == "xtream":
                from .radio_live import RADIO_ID_BASE
                media_url = url_for("customers.xtream_live_channel", username=user["username"],
                                    password=password, channel_id=RADIO_ID_BASE + item["id"], _external=True)
            else:
                media_url = url_for("radio_live.customer_token_stream", token=token,
                                    channel_id=item["id"], filename="index.m3u8", _external=True)
        else:
            title = item["name"]
            if auth_mode == "xtream":
                media_url = url_for(
                    "customers.xtream_live_channel", username=user["username"],
                    password=password, channel_id=item["id"], _external=True,
                )
            else:
                media_url = url_for(
                    "customers.live_channel", token=token, channel_id=item["id"], _external=True,
                )
        group = _clean_tag(item["category_name"])
        lines.append(f'#EXTINF:-1 group-title="{group}",{_clean_tag(title)}')
        lines.append(with_m3u_base(media_url, m3u_port, m3u_base))
    response = send_file(
        io.BytesIO(("\n".join(lines) + "\n").encode("utf-8")),
        mimetype="audio/x-mpegurl",
        as_attachment=True,
        download_name=f"{user['username']}.m3u",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response

@bp.get("/playlist/<token>.m3u")
def playlist(token):
    user = _active_user(token)
    if not user:
        abort(404)
    return _playlist_response(user, "token", token=token)


@bp.get("/get.php")
def xtream_playlist():
    username = request.args.get("username", "")
    password = request.args.get("password", "")
    user = _active_xtream_user(username, password)
    if not user:
        abort(404)
    return _playlist_response(user, "xtream", password=password)


def _record_viewer_activity(db, session_id, user_id, media_type, media_id, title, stamp, new=False):
    if not new:
        latest = db.execute(
            """SELECT id,media_type,media_id,last_seen_at FROM viewer_activity
               WHERE session_id=? ORDER BY id DESC LIMIT 1""", (session_id,)
        ).fetchone()
        if latest and latest["media_type"] == media_type and latest["media_id"] == media_id:
            threshold = (datetime.fromisoformat(stamp) - timedelta(seconds=15)).isoformat()
            if latest["last_seen_at"] <= threshold:
                db.execute("UPDATE viewer_activity SET last_seen_at=? WHERE id=?", (stamp, latest["id"]))
            return
    db.execute(
        """INSERT INTO viewer_activity
           (session_id,user_id,media_type,media_id,title,started_at,last_seen_at)
           VALUES (?,?,?,?,?,?,?)""",
        (session_id, user_id, media_type, media_id, (title or "")[:300], stamp, stamp),
    )
    cutoff = (datetime.fromisoformat(stamp) - timedelta(days=30)).isoformat()
    db.execute("DELETE FROM viewer_activity WHERE last_seen_at < ?", (cutoff,))


def _reserve_stream_slot(user, media_type, media_id, media_title, server_id=0):
    db = get_db()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    now_text = now.isoformat()
    stale_before = (now - timedelta(minutes=2)).isoformat()
    ip_address = _client_ip()
    user_agent = request.headers.get("User-Agent", "").strip()[:500]
    client_key = hashlib.sha256(
        f"{user['id']}\n{ip_address}\n{user_agent}".encode("utf-8")
    ).hexdigest()

    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM stream_disconnect WHERE until_at <= ?", (now_text,))
    blocked = db.execute(
        """SELECT 1 FROM stream_disconnect
           WHERE user_id=? AND client_key=? AND media_type=? AND media_id=? AND until_at>?""",
        (user["id"], client_key, media_type, media_id, now_text),
    ).fetchone()
    if blocked:
        db.rollback()
        abort(403, description="Bu bağlantı yönetici tarafından geçici olarak kesildi.")
    db.execute("DELETE FROM media_user_stream_session WHERE last_seen_at < ?", (stale_before,))
    existing = db.execute(
        """SELECT id, media_type, media_id, started_at
           FROM media_user_stream_session
           WHERE user_id = ? AND client_key = ?""",
        (user["id"], client_key),
    ).fetchone()
    if existing:
        media_changed = existing["media_type"] != media_type or existing["media_id"] != media_id
        started_at = now_text if media_changed else existing["started_at"]
        db.execute(
            """UPDATE media_user_stream_session
               SET last_seen_at = ?, started_at = ?, ip_address = ?, media_type = ?,
                   media_id = ?, media_title = ?, server_id = ?, active_requests = active_requests + 1
               WHERE id = ?""",
            (now_text, started_at, ip_address, media_type, media_id, media_title[:300], server_id, existing["id"]),
        )
        _record_viewer_activity(db, existing["id"], user["id"], media_type, media_id,
                                media_title, now_text, new=media_changed)
        db.commit()
        return existing["id"]

    active = db.execute(
        "SELECT COUNT(*) AS count FROM media_user_stream_session WHERE user_id = ?",
        (user["id"],),
    ).fetchone()["count"]
    if active >= max(1, int(user["max_connections"] or 1)):
        db.rollback()
        abort(429, description="Kullanıcının eşzamanlı bağlantı sınırına ulaşıldı.")
    session_id = secrets.token_urlsafe(24)
    db.execute(
        """INSERT INTO media_user_stream_session
           (id, user_id, started_at, last_seen_at, ip_address, media_type, media_id,
            media_title, client_key, server_id, active_requests)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
        (
            session_id, user["id"], now_text, now_text, ip_address, media_type,
            media_id, media_title[:300], client_key, server_id,
        ),
    )
    _record_viewer_activity(db, session_id, user["id"], media_type, media_id, media_title, now_text, new=True)
    db.commit()
    return session_id


def _track_stream_activity(app, session_id, iterable):
    last_update = time.monotonic()
    try:
        for chunk in iterable:
            now = time.monotonic()
            if now - last_update >= 15:
                with app.app_context():
                    db = get_db()
                    user = db.execute(
                        """SELECT u.*, p.active AS package_active FROM media_user_stream_session s
                           JOIN media_user u ON u.id=s.user_id
                           LEFT JOIN service_package p ON p.id=u.package_id
                           WHERE s.id=? AND u.active=1 AND u.m3u_enabled=1""", (session_id,)
                    ).fetchone()
                    if not _user_is_active(user):
                        break
                    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                    db.execute(
                        "UPDATE media_user_stream_session SET last_seen_at = ? WHERE id = ?",
                        (stamp, session_id),
                    )
                    db.execute(
                        """UPDATE viewer_activity SET last_seen_at=?
                           WHERE id=(SELECT id FROM viewer_activity WHERE session_id=? ORDER BY id DESC LIMIT 1)""",
                        (stamp, session_id),
                    )
                    db.commit()
                last_update = now
            yield chunk
    finally:
        close = getattr(iterable, "close", None)
        if close:
            close()


def _release_stream_slot(app, session_id):
    with app.app_context():
        db = get_db()
        db.execute(
            """UPDATE media_user_stream_session
               SET active_requests = MAX(active_requests - 1, 0),
                   last_seen_at = ?
               WHERE id = ?""",
            (datetime.now(timezone.utc).isoformat(), session_id),
        )
        db.execute(
            """UPDATE viewer_activity SET last_seen_at=?
               WHERE id=(SELECT id FROM viewer_activity WHERE session_id=? ORDER BY id DESC LIMIT 1)""",
            (datetime.now(timezone.utc).replace(microsecond=0).isoformat(), session_id),
        )
        db.execute(
            "DELETE FROM media_user_stream_session WHERE id = ? AND active_requests <= 0",
            (session_id,),
        )
        db.commit()


def _finish_live_request(app, session_id):
    # Keep the HLS session leased between segment requests.
    with app.app_context():
        db = get_db()
        db.execute(
            """UPDATE media_user_stream_session SET active_requests=MAX(active_requests-1, 0),
               last_seen_at=? WHERE id=?""",
            (datetime.now(timezone.utc).isoformat(), session_id),
        )
        db.commit()


def _authorized_live_channel(user, channel_id, filename, segment_url):
    _movies, _series, categories = _allowed_categories(user)
    if not categories:
        abort(404)
    marks = ",".join("?" for _ in categories)
    channel = get_db().execute(
        f"""SELECT id, name, is_enabled, stream_revision, stream_server_id FROM vod_live_channel
            WHERE id=? AND is_enabled=1 AND live_category_id IN ({marks})""",
        (channel_id, *sorted(categories)),
    ).fetchone()
    if not channel:
        abort(404)
    from .vod_channels import serve_channel_hls
    response = serve_channel_hls(channel, filename, segment_url=segment_url)
    try:
        session_id = _reserve_stream_slot(user, "live", channel_id, channel["name"], channel["stream_server_id"] or 0)
    except Exception:
        response.close()
        raise
    app = current_app._get_current_object()
    response.direct_passthrough = False
    response.call_on_close(lambda: _finish_live_request(app, session_id))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/live/<username>/<password>/<int:channel_id>.m3u8")
def xtream_live_channel(username, password, channel_id):
    user = _active_xtream_user(username, password)
    if not user:
        abort(404)
    from .radio_live import RADIO_ID_BASE, _customer_hls
    from .tv_runtime import TV_ID_BASE
    if channel_id >= TV_ID_BASE:
        from .tv_runtime import customer_stream
        cid = channel_id - TV_ID_BASE
        if request.path.endswith(".m3u8"):
            return customer_stream(user, cid, "index.m3u8", segment_url=lambda server, name:
                url_for("tv_runtime.xtream_stream", username=username, password=password,
                        cid=cid, filename=name, server=server, _external=True))
        abort(404)
    if channel_id >= RADIO_ID_BASE:
        return _customer_hls(user, channel_id - RADIO_ID_BASE, "index.m3u8", lambda filename: url_for(
            "customers.xtream_live_segment", username=username, password=password,
            channel_id=channel_id, filename=filename, _external=True))
    return _authorized_live_channel(user, channel_id, "index.m3u8", lambda filename: url_for(
        "customers.xtream_live_segment", username=username, password=password,
        channel_id=channel_id, filename=filename, _external=True,
    ))


@bp.get("/live/<username>/<password>/<int:channel_id>/<filename>")
def xtream_live_segment(username, password, channel_id, filename):
    if not filename.endswith(".ts"):
        abort(404)
    user = _active_xtream_user(username, password)
    if not user:
        abort(404)
    from .radio_live import RADIO_ID_BASE, _customer_hls
    from .tv_runtime import TV_ID_BASE
    if channel_id >= TV_ID_BASE:
        from .tv_runtime import customer_stream
        cid = channel_id - TV_ID_BASE
        if request.path.endswith(".m3u8"):
            return customer_stream(user, cid, "index.m3u8", segment_url=lambda server, name:
                url_for("tv_runtime.xtream_stream", username=username, password=password,
                        cid=cid, filename=name, server=server, _external=True))
        abort(404)
    if channel_id >= RADIO_ID_BASE:
        return _customer_hls(user, channel_id - RADIO_ID_BASE, filename)
    return _authorized_live_channel(user, channel_id, filename, None)


@bp.get("/playlist/<token>/live/<int:channel_id>/index.m3u8")
def live_channel(token, channel_id):
    user = _active_user(token)
    if not user:
        abort(404)
    return _authorized_live_channel(user, channel_id, "index.m3u8", lambda filename: url_for(
        "customers.live_segment", token=token, channel_id=channel_id,
        filename=filename, _external=True,
    ))


@bp.get("/playlist/<token>/live/<int:channel_id>/<filename>")
def live_segment(token, channel_id, filename):
    if not filename.endswith(".ts"):
        abort(404)
    user = _active_user(token)
    if not user:
        abort(404)
    return _authorized_live_channel(user, channel_id, filename, None)


def _stream_file_for_authorized_user(user, media_type, media_id, extension=None):
    movie_categories, series_categories, _live_categories = _allowed_categories(user)
    db = get_db()
    if media_type == "movie":
        if not movie_categories:
            abort(404)
        ids = sorted(movie_categories)
        marks = ",".join("?" for _ in ids)
        row = db.execute(
            f"""SELECT relative_path, title, release_year FROM movie
                WHERE id = ? AND present = 1 AND category_id IN ({marks})""",
            (media_id, *ids),
        ).fetchone()
    else:
        if not series_categories:
            abort(404)
        ids = sorted(series_categories)
        marks = ",".join("?" for _ in ids)
        row = db.execute(
            f"""SELECT ep.relative_path, ep.name, s.name AS series_name, ss.season_number, ep.episode_number
                FROM series_episode ep
                JOIN tv_series s ON s.id = ep.series_id
                JOIN series_season ss ON ss.id = ep.season_id
                WHERE ep.id = ? AND s.category_id IN ({marks})""",
            (media_id, *ids),
        ).fetchone()
    if not row:
        abort(404)
    path = _checked_media_path(row["relative_path"])
    if media_type == "episode" and extension:
        if _media_extension(row["relative_path"]) != extension.lower():
            abort(404)
    if media_type == "movie":
        media_title = row["title"] + (f" ({row['release_year']})" if row["release_year"] else "")
    else:
        media_title = (
            f"{row['series_name']} "
            f"S{int(row['season_number'])}E{int(row['episode_number'])}"
        )
    session_id = _reserve_stream_slot(user, media_type, media_id, media_title)
    mimetype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    app = current_app._get_current_object()
    response = send_file(path, mimetype=mimetype, conditional=True, as_attachment=False)
    response.response = _track_stream_activity(app, session_id, response.response)
    response.call_on_close(lambda: _release_stream_slot(app, session_id))
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _stream_file_for_token(token, media_type, media_id, extension=None):
    user = _active_user(token)
    if not user:
        abort(404)
    return _stream_file_for_authorized_user(user, media_type, media_id, extension)


@bp.get("/playlist/<token>/movie/<int:movie_id>.mp4")
def movie_stream(token, movie_id):
    return _stream_file_for_token(token, "movie", movie_id)


@bp.get("/playlist/<token>/episode/<int:episode_id>.<extension>")
def episode_stream(token, episode_id, extension):
    return _stream_file_for_token(token, "episode", episode_id, extension)


@bp.get("/movie/<username>/<password>/<int:movie_id>.mp4")
def xtream_movie_stream(username, password, movie_id):
    user = _active_xtream_user(username, password)
    if not user:
        abort(404)
    return _stream_file_for_authorized_user(user, "movie", movie_id)


@bp.get("/series/<username>/<password>/<int:episode_id>.<extension>")
def xtream_episode_stream(username, password, episode_id, extension):
    user = _active_xtream_user(username, password)
    if not user:
        abort(404)
    return _stream_file_for_authorized_user(user, "episode", episode_id, extension)


@bp.get("/player_api.php")
def player_api():
    """Xtream authentication and live category/stream discovery."""
    from .radio_live import RADIO_ID_BASE, allowed_radio_categories
    username = request.args.get("username", "")
    password = request.args.get("password", "")
    user = _active_xtream_user(username, password)
    if not user:
        response = jsonify(user_info={"auth": 0, "status": "Disabled"})
        response.headers["Cache-Control"] = "private, no-store"
        return response
    action = request.args.get("action", "")
    db = get_db()
    if action in ("get_live_categories", "get_live_streams"):
        _movies, _series, live_ids = _allowed_categories(user)
        radio_ids = allowed_radio_categories(user)
        categories, streams = [], []
        if live_ids:
            ids = sorted(live_ids)
            marks = ",".join("?" for _ in ids)
            for row in db.execute(f"SELECT id,name FROM live_channel_category WHERE id IN ({marks}) ORDER BY name", ids):
                categories.append({"category_id": str(row["id"]), "category_name": row["name"], "parent_id": 0})
            for row in db.execute(f"""SELECT id,name,live_category_id AS category_id FROM vod_live_channel
                    WHERE is_enabled=1 AND live_category_id IN ({marks}) ORDER BY name""", ids):
                streams.append((row["id"], row["name"], row["category_id"]))
        if radio_ids:
            ids = sorted(radio_ids)
            marks = ",".join("?" for _ in ids)
            for row in db.execute(f"SELECT id,name FROM radio_live_category WHERE id IN ({marks}) ORDER BY name", ids):
                categories.append({"category_id": str(RADIO_ID_BASE + row["id"]), "category_name": row["name"], "parent_id": 0})
            for row in db.execute(f"""SELECT id,name,category_id FROM radio_live_channel
                    WHERE enabled=1 AND category_id IN ({marks}) ORDER BY name""", ids):
                streams.append((RADIO_ID_BASE + row["id"], row["name"], RADIO_ID_BASE + row["category_id"]))
        from .tv_runtime import TV_ID_BASE, allowed_tv_categories
        tv_ids = sorted(allowed_tv_categories(user))
        if tv_ids:
            marks = ",".join("?" for _ in tv_ids)
            for row in db.execute(f"SELECT id,name FROM tv_category WHERE id IN ({marks}) ORDER BY name", tv_ids):
                categories.append({"category_id": str(TV_ID_BASE + row["id"]), "category_name": row["name"], "parent_id": 0})
            for row in db.execute(f"""SELECT id,name,category_id FROM tv_channel
                    WHERE enabled=1 AND category_id IN ({marks}) ORDER BY name""", tv_ids):
                streams.append((TV_ID_BASE + row["id"], row["name"], TV_ID_BASE + row["category_id"]))
        if action == "get_live_categories":
            payload = categories
        else:
            category = request.args.get("category_id", "")
            payload = [{"num": n, "name": name, "stream_type": "live", "stream_id": sid,
                        "stream_icon": "", "category_id": str(cid), "tv_archive": 0,
                        "tv_archive_duration": 0, "direct_source": ""}
                       for n, (sid, name, cid) in enumerate(streams, 1)
                       if not category or category == "0" or category == str(cid)]
        response = jsonify(payload)
    elif action in ("get_vod_categories", "get_vod_streams", "get_series_categories", "get_series"):
        movies, series, _live = _allowed_categories(user)
        is_movie = action.startswith("get_vod")
        ids = sorted(movies if is_movie else series)
        payload = []
        if ids:
            marks = ",".join("?" for _ in ids)
            table = "movie_category" if is_movie else "series_category"
            if action.endswith("_categories"):
                payload = [{"category_id": str(row["id"]), "category_name": row["name"], "parent_id": 0}
                           for row in db.execute(f"SELECT id,name FROM {table} WHERE id IN ({marks}) ORDER BY name", ids)]
            else:
                category = request.args.get("category_id", "")
                if is_movie:
                    rows = db.execute(f"SELECT id,title,category_id FROM movie WHERE present=1 AND category_id IN ({marks}) ORDER BY title", ids)
                    payload = [{"num": n, "name": row["title"], "stream_type": "movie", "stream_id": row["id"],
                                "category_id": str(row["category_id"]), "container_extension": "mp4",
                                "stream_icon": "", "direct_source": ""}
                               for n, row in enumerate(rows, 1) if not category or category == "0" or category == str(row["category_id"])]
                else:
                    rows = db.execute(f"SELECT id,name,category_id FROM tv_series WHERE category_id IN ({marks}) ORDER BY name", ids)
                    payload = [{"num": n, "name": row["name"], "series_id": row["id"],
                                "category_id": str(row["category_id"]), "cover": ""}
                               for n, row in enumerate(rows, 1) if not category or category == "0" or category == str(row["category_id"])]
        response = jsonify(payload)
    elif not action:
        root = urllib.parse.urlsplit(request.url_root)
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat()
        active = db.execute("SELECT COUNT(*) FROM media_user_stream_session WHERE user_id=? AND last_seen_at>=?",
                            (user["id"], cutoff)).fetchone()[0]
        expiry = None
        if user["expires_at"]:
            try:
                dt = datetime.fromisoformat(user["expires_at"])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                expiry = str(int(dt.timestamp()))
            except ValueError:
                pass
        response = jsonify(
            user_info={"username": username, "password": password, "auth": 1, "status": "Active",
                       "exp_date": expiry, "is_trial": "0", "active_cons": str(active),
                       "max_connections": str(user["max_connections"] or 1),
                       "allowed_output_formats": ["m3u8"]},
            server_info={"url": root.hostname, "port": str(root.port or (443 if root.scheme == "https" else 80)),
                         "server_protocol": root.scheme})
    else:
        response = jsonify(error="Bu Xtream işlemi desteklenmiyor.")
        response.status_code = 400
    response.headers["Cache-Control"] = "private, no-store"
    return response
