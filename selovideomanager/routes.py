import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import UserMixin, current_user, login_required, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

from . import get_db, login_manager

bp = Blueprint("main", __name__)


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
        flash("Kullanıcı adı veya parola hatalı.", "error")

    return render_template("login.html")


@bp.post("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("main.login"))


@bp.get("/")
def index():
    if not has_admin():
        return redirect(url_for("main.setup"))
    if not current_user.is_authenticated:
        return redirect(url_for("main.login"))
    return redirect(url_for("main.dashboard"))


@bp.get("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html", version=current_app.config["APP_VERSION"])


GITHUB_LATEST_RELEASE = "https://api.github.com/repos/kurnaz03/SeloVideoManager/releases/latest"
UPDATE_HELPER = Path(__file__).with_name("updater.py")
VERSION_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _version_tuple(value):
    match = VERSION_PATTERN.fullmatch(value.strip())
    if not match:
        raise ValueError("Geçersiz sürüm numarası")
    return tuple(int(part) for part in match.groups())


def _latest_release():
    github_request = Request(
        GITHUB_LATEST_RELEASE,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "SeloVideoManager-Updater"},
    )
    with urlopen(github_request, timeout=8) as response:
        payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
    if payload.get("draft") or payload.get("prerelease"):
        raise ValueError("GitHub kararlı sürüm döndürmedi")
    tag = payload.get("tag_name", "")
    _version_tuple(tag)
    return tag.removeprefix("v")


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
    return jsonify(current_version=current_version, status=status, busy=busy)
