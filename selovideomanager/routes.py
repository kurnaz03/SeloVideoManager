import re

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
            flash("Kullan�c� ad� 3-32 karakter olmal�; harf, rakam, nokta, tire ve alt �izgi kullan�n.", "error")
        elif len(password) < 12:
            flash("Parola en az 12 karakter olmal�.", "error")
        elif password != confirmation:
            flash("Parola tekrar� e�le�miyor.", "error")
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
                flash("Y�netici olu�turulamad�. Kurulumu yeniden deneyin.", "error")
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
        flash("Kullan�c� ad� veya parola hatal�.", "error")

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

