import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import UserMixin, current_user, login_required, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

from . import get_db, login_manager
from .air_schedule import schedule_rows, today_weekday, WEEKDAYS
from .tmdb import TMDBError, get_tmdb_api_key, get_tmdb_language, get_tmdb_language_options, tmdb_request

bp = Blueprint("main", __name__)

HTTPS_REQUEST_PATH = Path("/var/lib/selovideomanager/https-request.json")
HTTPS_STATUS_PATH = Path("/var/lib/selovideomanager/https-status.json")
HTTPS_HELPER_PATH = Path("/usr/local/sbin/selovideomanager-https-apply")
DOMAIN_PATTERN = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$",
    re.IGNORECASE,
)


class AdminUser(UserMixin):
    def __init__(self, row):
        self.id = str(row["id"])
        self.username = row["username"]


@login_manager.user_loader
def load_user(user_id):
    row = get_db().execute(
        "SELECT id, username FROM admin_user WHERE id = ?", (user_id,)
    ).fetchone()
    return AdminUser(row) if row else None


def has_admin():
    return get_db().execute("SELECT 1 FROM admin_user LIMIT 1").fetchone() is not None


@bp.get("/health")
def health():
    return jsonify(status="ok", version=current_app.config["APP_VERSION"])


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    if has_admin():
        return redirect(url_for("main.login"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirmation = request.form.get("password_confirmation", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            flash("Kullanıcı adı 3–32 karakter olmalı; harf, rakam, nokta, tire ve alt çizgi kullanın.", "error")
        elif len(password) < 12:
            flash("Parola en az 12 karakter olmalı.", "error")
        elif password != confirmation:
            flash("Parola tekrarı eşleşmiyor.", "error")
        else:
            db = get_db()
            try:
                db.execute(
                    "INSERT INTO admin_user (username, password_hash) VALUES (?, ?)",
                    (username, generate_password_hash(password)),
                )
                db.commit()
            except Exception:
                db.rollback()
                flash("Yönetici oluşturulamadı. Kurulumu yeniden deneyin.", "error")
            else:
                row = db.execute(
                    "SELECT id, username FROM admin_user WHERE username = ?", (username,)
                ).fetchone()
                login_user(AdminUser(row))
                return redirect(url_for("main.dashboard"))

    return render_template("setup.html")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if not has_admin():
        return redirect(url_for("main.setup"))
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        row = get_db().execute(
            "SELECT id, username, password_hash FROM admin_user WHERE username = ?",
            (username,),
        ).fetchone()
        if row and check_password_hash(row["password_hash"], password):
            login_user(AdminUser(row))
            return redirect(url_for("main.dashboard"))
        from .security import failed_login
        failed_login(username)
        flash("Kullanıcı adı veya parola hatalı.", "error")

    return render_template("login.html")


@bp.post("/logout")
@login_required
def logout():
    from .security import close_current
    close_current()
    logout_user()
    return redirect(url_for("main.login"))


@bp.get("/")
def index():
    if not has_admin():
        return redirect(url_for("main.setup"))
    if not current_user.is_authenticated:
        return redirect(url_for("main.login"))
    return redirect(url_for("main.dashboard"))


def _default_media_path():
    return str(Path(current_app.config["DATABASE_PATH"]).resolve().parent / "media")


def _media_path():
    row = get_db().execute(
        "SELECT value FROM app_setting WHERE key = ?", ("media_root",)
    ).fetchone()
    return row["value"] if row else _default_media_path()


def _media_info(path):
    target = Path(path)
    try:
        disk = shutil.disk_usage(target)
        writable = os.access(target, os.W_OK)
        return {
            "exists": target.is_dir(),
            "writable": writable,
            "total_gib": round(disk.total / 1024**3, 1),
            "free_gib": round(disk.free / 1024**3, 1),
            "used_percent": round(disk.used * 100 / disk.total) if disk.total else 0,
            "error": None,
        }
    except OSError as error:
        return {
            "exists": False,
            "writable": False,
            "total_gib": None,
            "free_gib": None,
            "used_percent": None,
            "error": error.strerror or str(error),
        }


@bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    if request.method == "POST":
        action = request.form.get("settings_action", "save_tmdb_api_key")
        if action in {"ddownload_connect", "ddownload_test", "ddownload_disconnect"}:
            from . import ddownload
            try:
                result = ddownload.account_action(action.removeprefix("ddownload_"), request.form.get("ddownload_api_key", ""))
                if result["connected"]:
                    flash("Ddownload Premium hesabı doğrulandı.", "success")
                else:
                    flash("Ddownload bağlantısı kaldırıldı.", "success")
            except ValueError as error:
                flash(str(error), "error")
            return redirect(url_for("main.settings", _anchor="ddownload"))
        if action == "save_tmdb_language":
            language = request.form.get("tmdb_language", "").strip()
            api_key = get_tmdb_api_key()
            if not api_key:
                flash("Önce TMDB API anahtarını kaydedin.", "error")
            else:
                try:
                    valid_languages = {
                        option["code"] for option in get_tmdb_language_options(api_key)
                    }
                    if language not in valid_languages:
                        flash("Seçilen TMDB dil ve ülke seçeneği geçersiz.", "error")
                    else:
                        db.execute(
                            """INSERT INTO app_setting (key, value, updated_at)
                               VALUES (?, ?, CURRENT_TIMESTAMP)
                               ON CONFLICT(key) DO UPDATE SET
                                 value = excluded.value, updated_at = CURRENT_TIMESTAMP""",
                            ("tmdb_language", language),
                        )
                        db.commit()
                        flash("TMDB dili kaydedildi. Sonraki film ve dizi aramalarında bu dil kullanılacak.", "success")
                except TMDBError as error:
                    flash(str(error), "error")
            return redirect(url_for("main.settings", _anchor="tmdb"))

        api_key = request.form.get("tmdb_api_key", "").strip()
        if not api_key or len(api_key) > 1024:
            flash("TMDB API anahtarını girin (en fazla 1024 karakter).", "error")
        else:
            try:
                tmdb_request("configuration", api_key=api_key)
                db.execute(
                    """INSERT INTO app_setting (key, value, updated_at)
                       VALUES (?, ?, CURRENT_TIMESTAMP)
                       ON CONFLICT(key) DO UPDATE SET
                         value = excluded.value, updated_at = CURRENT_TIMESTAMP""",
                    ("tmdb_api_key", api_key),
                )
                db.commit()
                flash("TMDB API anahtarı doğrulandı ve güvenli panel veritabanına kaydedildi.", "success")
            except TMDBError as error:
                flash(str(error), "error")
        return redirect(url_for("main.settings", _anchor="tmdb"))

    from . import ddownload
    try:
        dd_connected = bool(ddownload.get_secret("ddownload_api_key"))
    except ValueError:
        dd_connected = False
    api_key = get_tmdb_api_key()
    language_options = []
    language_error = ""
    if api_key:
        try:
            language_options = get_tmdb_language_options(api_key)
        except TMDBError as error:
            language_error = str(error)

    from .tv_epg_library import feeds as epg_feeds
    return render_template(
        "settings.html",
        epg_feeds=epg_feeds(db),
        dd_connected=dd_connected,
        tmdb_configured=bool(api_key),
        tmdb_language=get_tmdb_language(),
        tmdb_language_options=language_options,
        tmdb_language_error=language_error,
    )


@bp.get("/dashboard/countries")
@login_required
def dashboard_countries():
    from .dashboard_geo import country_summary
    response = jsonify(country_summary(current_app._get_current_object()))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/dashboard/network")
@login_required
def dashboard_network():
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%d %H:%M:%S")
    rows = get_db().execute(
        """SELECT id, name, network_rx_mbps, network_tx_mbps FROM balance_server
           WHERE agent_enabled = 1 AND last_status = 'online' AND last_seen_at >= ?
           ORDER BY id""", (cutoff,)
    ).fetchall()
    servers = [{"id": 0, "name": "Ana sunucu", **_network_io_metrics(sample_seconds=0.5)}]
    servers.extend(dict(row) for row in rows)
    response = jsonify(
        servers=servers,
        input_mbps=round(sum(float(s.get("network_rx_mbps") or 0) for s in servers), 2),
        output_mbps=round(sum(float(s.get("network_tx_mbps") or 0) for s in servers), 2),
        server_count=len(servers),
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/dashboard")
@login_required
def dashboard():
    media_path = _media_path()
    media_info = _media_info(media_path)
    metrics = _server_metrics()
    db = get_db()
    movie_count = db.execute("SELECT COUNT(*) FROM movie WHERE present = 1").fetchone()[0]
    category_count = db.execute("SELECT COUNT(*) FROM movie_category").fetchone()[0]
    today_day = today_weekday()
    today_series = schedule_rows(db, today_day)
    online_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    online_users = db.execute(
        """SELECT DISTINCT u.id, u.expires_at
           FROM media_user_stream_session s
           JOIN media_user u ON u.id = s.user_id
           LEFT JOIN service_package p ON p.id = u.package_id
           WHERE s.last_seen_at >= ?
             AND u.active = 1 AND u.m3u_enabled = 1
             AND (u.package_id IS NULL OR p.active = 1)""",
        (online_cutoff,),
    ).fetchall()
    online_user_count = 0
    now_utc = datetime.now(timezone.utc)
    for online_user in online_users:
        expires_at = online_user["expires_at"]
        if expires_at:
            try:
                expiry = datetime.fromisoformat(expires_at)
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry <= now_utc:
                    continue
            except ValueError:
                continue
        online_user_count += 1
    recent_movies = db.execute(
        """SELECT m.id, m.title, m.release_year, m.duration_seconds, m.width, m.height,
                  m.file_size, m.container, c.name AS category_name, m.created_at
           FROM movie m
           LEFT JOIN movie_category c ON c.id = m.category_id
           WHERE m.present = 1
           ORDER BY m.created_at DESC, m.id DESC
           LIMIT 5"""
    ).fetchall()

    activities = []

    def add_activity(timestamp, title, detail, icon):
        try:
            event_time = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            sort_time = event_time.timestamp()
            display_time = event_time.strftime("%d.%m.%Y %H:%M")
        except (TypeError, ValueError):
            sort_time = 0
            display_time = ""
        activities.append({
            "sort_time": sort_time, "title": title, "detail": detail,
            "when": display_time, "icon": icon,
        })

    latest_category = db.execute(
        "SELECT name, created_at FROM movie_category ORDER BY created_at DESC, id DESC LIMIT 1"
    ).fetchone()
    if latest_category:
        add_activity(latest_category["created_at"], "Film kategorisi oluşturuldu",
                     latest_category["name"], "category")

    latest_movie = db.execute(
        "SELECT title, created_at FROM movie WHERE present = 1 ORDER BY created_at DESC, id DESC LIMIT 1"
    ).fetchone()
    if latest_movie:
        add_activity(latest_movie["created_at"], "Film kataloğa eklendi",
                     latest_movie["title"], "movie")

    scan_status = {}
    scan_status_path = Path(current_app.config["DATABASE_PATH"]).resolve().parent / "movie-scan-status.json"
    try:
        scan_status = json.loads(scan_status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if scan_status.get("stage") in {"complete", "failed", "scanning"}:
        updated_at = scan_status.get("updated_at") or scan_status.get("started_at")
        try:
            event_time = datetime.fromtimestamp(float(updated_at), tz=timezone.utc)
            activities.append({
                "sort_time": event_time.timestamp(),
                "title": "Medya taraması" if scan_status.get("stage") != "scanning" else "Medya taraması sürüyor",
                "detail": scan_status.get("message", ""),
                "when": event_time.strftime("%d.%m.%Y %H:%M"),
                "icon": "scan",
            })
        except (TypeError, ValueError, OSError):
            pass
    activities.sort(key=lambda item: item["sort_time"], reverse=True)

    cpu_load_percent = None
    if metrics["load_1m"] is not None:
        cpu_load_percent = min(100, max(0, round(metrics["load_1m"] * 100 / metrics["cpu_cores"])))
    ram_used_gib = None
    if metrics["ram_total_gib"] is not None and metrics["ram_used_percent"] is not None:
        ram_used_gib = round(metrics["ram_total_gib"] * metrics["ram_used_percent"] / 100, 1)
    media_used_gib = None
    if media_info["exists"] and media_info["total_gib"] is not None and media_info["free_gib"] is not None:
        media_used_gib = round(media_info["total_gib"] - media_info["free_gib"], 1)

    # Dashboard kartları ana sunucu ile son 45 saniyede heartbeat atan ajanlardan oluşur.
    dashboard_servers = [{
        "id": 0,
        "name": metrics["hostname"],
        "role": "Ana sunucu",
        "status": "online",
        "platform": platform.system(),
        "cpu_cores": metrics["cpu_cores"],
        "cpu_load_percent": cpu_load_percent,
        "load_1m": metrics["load_1m"],
        "ram_total_gib": metrics["ram_total_gib"],
        "ram_used_gib": ram_used_gib,
        "ram_used_percent": metrics["ram_used_percent"],
        "disk_total_gib": media_info["total_gib"] if media_info["exists"] else None,
        "disk_free_gib": media_info["free_gib"] if media_info["exists"] else None,
        "disk_used_percent": media_info["used_percent"] if media_info["exists"] else None,
        "network_rx_mbps": metrics["network_rx_mbps"],
        "network_tx_mbps": metrics["network_tx_mbps"],
    }]
    balance_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%d %H:%M:%S")
    balance_rows = db.execute(
        """SELECT * FROM balance_server WHERE agent_enabled = 1 AND last_status = 'online'
           AND last_seen_at >= ? ORDER BY id""",
        (balance_cutoff,),
    ).fetchall()
    for server in balance_rows:
        cpu_percent = None
        if server["load_1m"] is not None and server["cpu_cores"]:
            cpu_percent = min(100, max(0, round(server["load_1m"] * 100 / server["cpu_cores"])))
        used_ram = None
        if server["ram_total_gib"] is not None and server["ram_used_percent"] is not None:
            used_ram = round(server["ram_total_gib"] * server["ram_used_percent"] / 100, 1)
        disk_used_percent = None
        if server["disk_total_gib"] and server["disk_free_gib"] is not None:
            disk_used_percent = min(
                100, max(0, round((server["disk_total_gib"] - server["disk_free_gib"])
                                  * 100 / server["disk_total_gib"]))
            )
        dashboard_servers.append({
            "id": server["id"],
            "name": server["name"],
            "role": "Denge sunucusu",
            "status": "online",
            "platform": server["platform"] or server["hostname"] or "Linux",
            "cpu_cores": server["cpu_cores"] or 0,
            "cpu_load_percent": cpu_percent,
            "load_1m": server["load_1m"],
            "ram_total_gib": server["ram_total_gib"],
            "ram_used_gib": used_ram,
            "ram_used_percent": server["ram_used_percent"],
            "disk_total_gib": server["disk_total_gib"],
            "disk_free_gib": server["disk_free_gib"],
            "disk_used_percent": disk_used_percent,
            "network_rx_mbps": server["network_rx_mbps"],
            "network_tx_mbps": server["network_tx_mbps"],
        })
    network_pool_rx_mbps = round(sum(
        float(server.get("network_rx_mbps") or 0) for server in dashboard_servers
    ), 2)
    network_pool_tx_mbps = round(sum(
        float(server.get("network_tx_mbps") or 0) for server in dashboard_servers
    ), 2)
    network_pool_server_count = len(dashboard_servers)
    subscription_today, subscription_expired = db.execute(
        """SELECT
           COUNT(CASE WHEN julianday(expires_at) > julianday('now')
             AND date(expires_at, 'localtime') = date('now', 'localtime') THEN 1 END),
           COUNT(CASE WHEN julianday(expires_at) <= julianday('now') THEN 1 END)
           FROM media_user WHERE active=1"""
    ).fetchone()
    expiring_count = db.execute(
        """SELECT COUNT(*) FROM media_user WHERE active = 1
           AND julianday(expires_at) > julianday('now')
           AND julianday(expires_at) <= julianday('now', '+7 days')"""
    ).fetchone()[0]

    return render_template(
        "dashboard.html",
        expiring_count=expiring_count,
        subscription_today=subscription_today,
        subscription_expired=subscription_expired,
        today_series_count=len(today_series),
        today_series=today_series[:8],
        today_series_day=WEEKDAYS[today_day],
        version=current_app.config["APP_VERSION"],
        media_path=media_path,
        media_info=media_info,
        server_metrics=metrics,
        dashboard_servers=dashboard_servers,
        cpu_load_percent=cpu_load_percent,
        ram_used_gib=ram_used_gib,
        movie_count=movie_count,
        category_count=category_count,
        online_user_count=online_user_count,
        network_pool_rx_mbps=network_pool_rx_mbps,
        network_pool_tx_mbps=network_pool_tx_mbps,
        network_pool_server_count=network_pool_server_count,
        recent_movies=recent_movies,
        activities=activities[:5],
        media_used_gib=media_used_gib,
    )

@bp.route("/storage", methods=["GET", "POST"])
@login_required
def storage():
    media_path = _media_path()
    if request.method == "POST":
        submitted = request.form.get("media_path", "").strip()
        if not submitted or len(submitted) > 1024:
            flash("Mutlak bir medya klasörü yolu girin (en fazla 1024 karakter).", "error")
        else:
            candidate = Path(submitted)
            if not candidate.is_absolute():
                flash("Klasör yolu / ile başlayan mutlak bir yol olmalıdır.", "error")
            else:
                try:
                    target = candidate.resolve(strict=False)
                    data_dir = Path(current_app.config["DATABASE_PATH"]).resolve().parent
                    app_root = Path(__file__).resolve().parent.parent
                    blocked = (
                        target == Path("/")
                        or target == data_dir
                        or target in data_dir.parents
                        or target == app_root
                        or target in app_root.parents
                        or app_root in target.parents
                    )
                    if blocked:
                        raise ValueError("Sistem, uygulama veya veritabanı kök klasörünü medya dizini olarak kullanmayın.")
                    if target.exists() and not target.is_dir():
                        raise ValueError("Girilen yol bir klasör değil.")
                    target.mkdir(parents=True, exist_ok=True)
                    target = target.resolve(strict=True)
                    file_descriptor, probe_name = tempfile.mkstemp(
                        prefix=".selovideomanager-write-check-", dir=str(target)
                    )
                    os.close(file_descriptor)
                    os.unlink(probe_name)
                    db = get_db()
                    db.execute(
                        """INSERT INTO app_setting (key, value, updated_at)
                           VALUES (?, ?, CURRENT_TIMESTAMP)
                           ON CONFLICT(key) DO UPDATE SET
                             value = excluded.value,
                             updated_at = CURRENT_TIMESTAMP""",
                        ("media_root", str(target)),
                    )
                    db.commit()
                    media_path = str(target)
                    flash("Medya klasörü kaydedildi; yazma izni doğrulandı.", "success")
                except ValueError as error:
                    flash(str(error), "error")
                except OSError as error:
                    flash(f"Klasör oluşturulamadı veya yazma izni yok: {error.strerror or error}", "error")

    media_info = _media_info(media_path)
    return render_template(
        "storage.html",
        media_path=media_path,
        media_info=media_info,
    )


GITHUB_LATEST_RELEASE = "https://api.github.com/repos/kurnaz03/SeloVideoManager/releases/latest"
UPDATE_HELPER = Path(__file__).with_name("updater.py")
VERSION_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _version_tuple(value):
    match = VERSION_PATTERN.fullmatch(value.strip())
    if not match:
        raise ValueError("Geçersiz sürüm numarası")
    return tuple(int(part) for part in match.groups())


def _latest_release():
    from .release_source import latest_version
    return latest_version()



def _release_history(limit=20):
    request = Request(
        f"{GITHUB_LATEST_RELEASE.removesuffix('/latest')}?per_page={int(limit)}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "SeloVideoManager-Updater"},
    )
    try:
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
    except (OSError, URLError, TimeoutError, json.JSONDecodeError):
        return []
    history = []
    for item in payload if isinstance(payload, list) else []:
        if item.get("draft") or item.get("prerelease"):
            continue
        tag = str(item.get("tag_name") or "")
        try:
            release_version = _version_tuple(tag)
        except ValueError:
            continue
        history.append({
            "tag": tag,
            "version": tag.removeprefix("v"),
            "name": str(item.get("name") or f"SeloVideoManager {tag}")[:180],
            "body": str(item.get("body") or "").strip()[:12000],
            "published_at": str(item.get("published_at") or item.get("created_at") or ""),
            "html_url": str(item.get("html_url") or ""),
            "_version_tuple": release_version,
        })
    history.sort(key=lambda item: item["_version_tuple"], reverse=True)
    for item in history:
        item.pop("_version_tuple", None)
    return history


def _update_status():
    database_path = Path(current_app.config["DATABASE_PATH"])
    status_path = database_path.parent / "update-status.json"
    try:
        return json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _reconcile_update_status(status, current_version):
    if not status or status.get("stage") != "restarting":
        return status
    target_version = status.get("version")
    try:
        reached_target = bool(target_version) and _version_tuple(current_version) >= _version_tuple(target_version)
    except ValueError:
        return status

    updated_at = status.get("updated_at", 0)
    try:
        elapsed = time.time() - float(updated_at)
    except (TypeError, ValueError):
        elapsed = 0

    if reached_target:
        status["stage"] = "complete"
        status["progress"] = 100
        status["message"] = f"Güncelleme v{target_version} sürümüne tamamlandı."
    elif elapsed >= 180:
        status["stage"] = "failed"
        status["message"] = "Yeni sürüm zamanında başlamadı. Servis durumunu kontrol edin."
    else:
        return status

    database_path = Path(current_app.config["DATABASE_PATH"])
    status_path = database_path.parent / "update-status.json"
    temp_path = status_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    os.replace(temp_path, status_path)
    return status


@bp.route("/updates", methods=["GET", "POST"])
@login_required
def updates():
    current_version = current_app.config["APP_VERSION"]
    status = _reconcile_update_status(_update_status(), current_version)
    busy = status and status.get("stage") in {"downloading", "installing", "restarting"}
    latest_version = None
    error = None
    try:
        latest_version = _latest_release()
        update_available = _version_tuple(latest_version) > _version_tuple(current_version)
    except (OSError, URLError, ValueError, TimeoutError, json.JSONDecodeError):
        update_available = False
        error = "GitHub sürümü kontrol edilemedi. Sunucunun internet bağlantısını kontrol edin."

    if request.method == "POST":
        if busy:
            flash("Güncelleme zaten devam ediyor.", "info")
        elif error:
            flash(error, "error")
        elif not update_available:
            flash("Sistem zaten en güncel kararlı sürümde.", "info")
        else:
            try:
                # Gunicorn worker'ın ebeveyni master süreçtir. Güncelleme bitince
                # SIGKILL systemd'nin Restart=on-failure kuralını çalıştırır.
                master_pid = os.getppid()
                environment = {
                    "DATABASE_PATH": current_app.config["DATABASE_PATH"],
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "PYTHONUNBUFFERED": "1",
                }
                subprocess.Popen(
                    [sys.executable, str(UPDATE_HELPER), str(master_pid)],
                    cwd=str(UPDATE_HELPER.parent.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    start_new_session=True,
                    env=environment,
                )
                flash("Güncelleme başlatıldı. Sayfa işlem sırasında yenilenecek.", "info")
            except OSError:
                flash("Güncelleme başlatılamadı. Servis günlüklerini kontrol edin.", "error")
        return redirect(url_for("main.updates"))

    return render_template(
        "updates.html",
        current_version=current_version,
        latest_version=latest_version,
        release_history=_release_history(),
        update_available=update_available,
        update_error=error,
        update_status=status,
    )


@bp.get("/updates/status")
@login_required
def update_status():
    current_version = current_app.config["APP_VERSION"]
    status = _reconcile_update_status(_update_status(), current_version)
    busy = bool(status and status.get("stage") in {"downloading", "installing", "restarting"})
    if request.args.get("availability") != "1":
        return jsonify(current_version=current_version, status=status, busy=busy)

    latest = None
    check_error = False
    try:
        latest = _latest_release()
        available = _version_tuple(latest) > _version_tuple(current_version)
    except (OSError, URLError, ValueError, TimeoutError):
        available = False
        check_error = True
    response = jsonify(current_version=current_version, latest_version=latest, status=status,
                       busy=busy, update_available=available, check_error=check_error)
    response.headers["Cache-Control"] = "no-store"
    return response


def _read_https_status():
    try:
        return json.loads(HTTPS_STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _https_helper_ready():
    if not HTTPS_HELPER_PATH.is_file():
        return False
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", "selovideomanager-https.path"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=3,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _network_interface_counters():
    """Return received/sent byte counters for physical network interfaces."""
    virtual_prefixes = ("lo", "veth", "docker", "br-", "virbr", "tun", "tap", "wg")
    try:
        lines = Path("/proc/net/dev").read_text(encoding="ascii").splitlines()[2:]
    except OSError:
        return None

    interfaces = []
    fallback = []
    for line in lines:
        if ":" not in line:
            continue
        name, raw_stats = line.split(":", 1)
        name = name.strip()
        try:
            values = [int(value) for value in raw_stats.split()]
            received, sent = values[0], values[8]
        except (ValueError, IndexError):
            continue
        if name != "lo":
            fallback.append((received, sent))
        if name and not name.startswith(virtual_prefixes):
            interfaces.append((received, sent))

    selected = interfaces or fallback
    if not selected:
        return None
    return (sum(item[0] for item in selected), sum(item[1] for item in selected))


def _network_io_metrics(sample_seconds=0.3):
    before = _network_interface_counters()
    if before is None:
        return {"network_rx_mbps": None, "network_tx_mbps": None}
    started = time.monotonic()
    time.sleep(sample_seconds)
    after = _network_interface_counters()
    elapsed = time.monotonic() - started
    if after is None or elapsed <= 0 or after[0] < before[0] or after[1] < before[1]:
        return {"network_rx_mbps": None, "network_tx_mbps": None}
    return {
        "network_rx_mbps": round((after[0] - before[0]) * 8 / elapsed / 1_000_000, 2),
        "network_tx_mbps": round((after[1] - before[1]) * 8 / elapsed / 1_000_000, 2),
    }


def _server_metrics():
    data_dir = Path(current_app.config["DATABASE_PATH"]).resolve().parent
    disk = shutil.disk_usage(data_dir)
    memory = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, value = line.split(":", 1)
            memory[key] = int(value.strip().split()[0])
    except (OSError, ValueError, IndexError):
        memory = {}
    total_kib = memory.get("MemTotal", 0)
    available_kib = memory.get("MemAvailable", 0)
    try:
        load_1m = os.getloadavg()[0]
    except (AttributeError, OSError):
        load_1m = None
    network_metrics = _network_io_metrics()
    return {
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "cpu_cores": os.cpu_count() or 1,
        "load_1m": load_1m,
        "ram_total_gib": round(total_kib / 1024 / 1024, 1) if total_kib else None,
        "ram_used_percent": round((total_kib - available_kib) * 100 / total_kib) if total_kib else None,
        "disk_total_gib": round(disk.total / 1024**3, 1),
        "disk_used_percent": round(disk.used * 100 / disk.total) if disk.total else 0,
        "disk_free_gib": round(disk.free / 1024**3, 1),
        **network_metrics,
    }



@bp.route("/servers", methods=["GET", "POST"])
@login_required
def servers():
    db = get_db()
    if request.method == "POST" and request.form.get("settings_action") == "save_public_ports":
        action = "save_public_ports"
        if action == "save_public_ports":
            from .public_ports import validate_port, validate_m3u_base
            try:
                panel_port = validate_port(request.form.get("panel_port", ""))
                m3u_port = validate_port(request.form.get("m3u_port", ""))
                m3u_base = validate_m3u_base(request.form.get("m3u_base_url", ""))
            except ValueError as error:
                flash(str(error), "error")
            else:
                for key, value in (("public_panel_port", panel_port), ("public_m3u_port", m3u_port),
                                   ("public_m3u_base_url", m3u_base)):
                    db.execute(
                        """INSERT INTO app_setting (key, value, updated_at)
                           VALUES (?, ?, CURRENT_TIMESTAMP)
                           ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP""",
                        (key, value),
                    )
                db.commit()
                if request.form.get("apply_ports") == "1":
                    from .public_ports import queue_apply
                    try:
                        queue_apply(panel_port, m3u_port)
                        flash("Nginx port uygulama isteği gönderildi. Sonucu aşağıdan kontrol edin.", "success")
                    except (ValueError, OSError) as error:
                        flash(str(error), "error")
                else:
                    flash("Ana sunucunun adres portları kaydedildi.", "success")
            return redirect(url_for("main.servers", _anchor="main-server-settings"))
    helper_ready = _https_helper_ready()
    status = _read_https_status()
    current_domain = status.get("domain", "") if status else ""
    if request.method == "POST":
        domain = request.form.get("domain", "").strip().rstrip(".")
        dns_ready = request.form.get("dns_ready") == "yes"
        terms_accepted = request.form.get("agree_terms") == "yes"
        try:
            domain = domain.encode("idna").decode("ascii").lower()
        except UnicodeError:
            domain = ""
        if status and status.get("stage") in {"validating", "issuing", "configuring", "restarting"}:
            flash("HTTPS kurulumu zaten devam ediyor.", "info")
        elif not helper_ready:
            flash("HTTPS yardımcısı kurulu değil. PuTTY'deki tek seferlik komutu çalıştırın.", "error")
        elif not dns_ready:
            flash("Önce DNS kaydını bu sunucuya yönlendirin ve TCP 80/443 erişimini doğrulayın.", "error")
        elif not terms_accepted:
            flash("Sertifika isteği icin Let's Encrypt kullanım koşullarını kabul edin.", "error")
        elif not DOMAIN_PATTERN.fullmatch(domain):
            flash("Geçerli bir alan adı girin; http://, port veya yol eklemeyin.", "error")
        else:
            payload = json.dumps(
                {"domain": domain, "requested_at": int(time.time())},
                ensure_ascii=False,
            )
            temp_path = HTTPS_REQUEST_PATH.with_suffix(".tmp")
            temp_path.write_text(payload, encoding="utf-8")
            os.chmod(temp_path, 0o640)
            os.replace(temp_path, HTTPS_REQUEST_PATH)
            flash("HTTPS isteği sıraya alındı. Kurulum aşamalarını bu sayfada izleyebilirsiniz.", "info")
            return redirect(url_for("main.servers"))

    data_dir = Path(current_app.config["DATABASE_PATH"]).resolve().parent
    heartbeat_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        """UPDATE balance_server SET last_status = 'offline', active_jobs = 0
           WHERE agent_token_hash != '' AND last_seen_at < ? AND last_status = 'online'""",
        (heartbeat_cutoff,),
    )
    db.commit()
    balance_servers = db.execute(
        "SELECT * FROM balance_server ORDER BY name COLLATE NOCASE, id"
    ).fetchall()
    balance_online_count = sum(
        server["last_status"] == "online"
        and server["last_seen_at"] >= heartbeat_cutoff
        for server in balance_servers
    )
    install_command = "bash /opt/selovideomanager/selovideomanager/deploy/install_https_helper.sh"
    from .public_ports import get_ports, get_m3u_base, with_port, apply_status
    ports = get_ports(db)
    return render_template(
        "servers.html",
        public_ports=ports,
        public_m3u_base=get_m3u_base(db),
        ports_apply_status=apply_status(),
        public_panel_url=with_port(request.url_root.rstrip("/"), ports["panel"]),
        version=current_app.config["APP_VERSION"],
        metrics=_server_metrics(),
        balance_servers=balance_servers,
        balance_online_count=balance_online_count,
        helper_ready=helper_ready,
        https_status=status,
        https_domain=current_domain,
        install_command=install_command,
        data_dir=str(data_dir),
    )


@bp.get("/servers/https-status")
@login_required
def servers_https_status():
    return jsonify(status=_read_https_status(), helper_ready=_https_helper_ready())


