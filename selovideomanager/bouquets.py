import calendar
import re
from datetime import datetime, timedelta, timezone

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db
from .customers import encrypt_password, new_token
from werkzeug.security import generate_password_hash

bp = Blueprint("bouquets", __name__)


def _package_assignment(db, raw_package_id):
    if not raw_package_id:
        return None, None, None
    try:
        package_id = int(raw_package_id)
    except (TypeError, ValueError):
        raise ValueError("Paket seçimi geçersiz.")
    package = db.execute(
        "SELECT id, duration_value, duration_unit FROM service_package WHERE id = ? AND active = 1",
        (package_id,),
    ).fetchone()
    if not package:
        raise ValueError("Seçilen paket bulunamadı veya aktif değil.")
    started = datetime.now(timezone.utc).replace(microsecond=0)
    value = int(package["duration_value"])
    if package["duration_unit"] == "day":
        expires = started + timedelta(days=value)
    elif package["duration_unit"] == "month":
        month_index = started.year * 12 + started.month - 1 + value
        year, month = divmod(month_index, 12)
        month += 1
        day = min(started.day, calendar.monthrange(year, month)[1])
        expires = started.replace(year=year, month=month, day=day)
    else:
        year = started.year + value
        day = min(started.day, calendar.monthrange(year, started.month)[1])
        expires = started.replace(year=year, day=day)
    return package_id, started.strftime("%Y-%m-%d %H:%M:%S"), expires.strftime("%Y-%m-%d %H:%M:%S")


def init_db(app):
    with app.app_context():
        db = get_db()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS bouquet (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS bouquet_movie_category (
                bouquet_id INTEGER NOT NULL REFERENCES bouquet(id) ON DELETE CASCADE,
                category_id INTEGER NOT NULL REFERENCES movie_category(id) ON DELETE CASCADE,
                PRIMARY KEY (bouquet_id, category_id)
            );
            CREATE TABLE IF NOT EXISTS bouquet_series_category (
                bouquet_id INTEGER NOT NULL REFERENCES bouquet(id) ON DELETE CASCADE,
                category_id INTEGER NOT NULL REFERENCES series_category(id) ON DELETE CASCADE,
                PRIMARY KEY (bouquet_id, category_id)
            );
            CREATE TABLE IF NOT EXISTS bouquet_live_category (
                bouquet_id INTEGER NOT NULL REFERENCES bouquet(id) ON DELETE CASCADE,
                category_id INTEGER NOT NULL REFERENCES live_channel_category(id) ON DELETE CASCADE,
                PRIMARY KEY (bouquet_id, category_id)
            );
            CREATE TABLE IF NOT EXISTS media_user (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                notes TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS media_user_bouquet (
                user_id INTEGER NOT NULL REFERENCES media_user(id) ON DELETE CASCADE,
                bouquet_id INTEGER NOT NULL REFERENCES bouquet(id) ON DELETE CASCADE,
                PRIMARY KEY (user_id, bouquet_id)
            );
            """
        )
        db.commit()


def _selected_ids(field):
    raw_values = request.form.getlist(field)
    try:
        values = {int(value) for value in raw_values}
    except (TypeError, ValueError):
        raise ValueError("Kategori veya bouquet seçimi geçersiz.")
    return sorted(values)


def _validate_categories(db, field, table):
    values = _selected_ids(field)
    if values:
        marks = ",".join("?" for _ in values)
        rows = db.execute(f"SELECT id FROM {table} WHERE id IN ({marks})", values).fetchall()
        if len(rows) != len(values):
            raise ValueError("Seçilen kategorilerden biri artık bulunamadı.")
    return values


def _save_categories(db, bouquet_id, movie_ids, series_ids, live_ids, radio_ids, tv_ids):
    db.execute("DELETE FROM bouquet_movie_category WHERE bouquet_id = ?", (bouquet_id,))
    db.execute("DELETE FROM bouquet_series_category WHERE bouquet_id = ?", (bouquet_id,))
    db.execute("DELETE FROM bouquet_live_category WHERE bouquet_id = ?", (bouquet_id,))
    db.execute("DELETE FROM bouquet_tv_category WHERE bouquet_id = ?", (bouquet_id,))
    db.executemany("INSERT INTO bouquet_tv_category(bouquet_id,category_id) VALUES(?,?)",
                   [(bouquet_id, value) for value in tv_ids])
    db.execute("DELETE FROM bouquet_radio_category WHERE bouquet_id = ?", (bouquet_id,))
    db.executemany("INSERT INTO bouquet_radio_category(bouquet_id,category_id) VALUES(?,?)",
                   [(bouquet_id, value) for value in radio_ids])
    db.executemany(
        "INSERT INTO bouquet_movie_category (bouquet_id, category_id) VALUES (?, ?)",
        [(bouquet_id, value) for value in movie_ids],
    )
    db.executemany(
        "INSERT INTO bouquet_series_category (bouquet_id, category_id) VALUES (?, ?)",
        [(bouquet_id, value) for value in series_ids],
    )
    db.executemany(
        "INSERT INTO bouquet_live_category (bouquet_id, category_id) VALUES (?, ?)",
        [(bouquet_id, value) for value in live_ids],
    )


@bp.get("/bouquets")
@login_required
def index():
    db = get_db()
    movie_categories = db.execute(
        "SELECT id, name FROM movie_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    series_categories = db.execute(
        "SELECT id, name FROM series_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    live_categories = db.execute(
        "SELECT id, name FROM live_channel_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    tv_categories = db.execute("SELECT id,name FROM tv_category ORDER BY name COLLATE NOCASE").fetchall()
    radio_categories = db.execute(
        "SELECT id,name FROM radio_live_category ORDER BY name COLLATE NOCASE"
    ).fetchall()
    bouquets = db.execute(
        """SELECT b.*,
                  (SELECT COUNT(*) FROM bouquet_movie_category x WHERE x.bouquet_id = b.id) AS movie_count,
                  (SELECT COUNT(*) FROM bouquet_series_category x WHERE x.bouquet_id = b.id) AS series_count,
                  (SELECT COUNT(*) FROM bouquet_live_category x WHERE x.bouquet_id = b.id) AS live_count,
                  (SELECT COUNT(DISTINCT v.id) FROM vod_live_channel v
                   JOIN bouquet_live_category x ON x.category_id = v.live_category_id
                   WHERE x.bouquet_id = b.id) AS stream_count,
                  (SELECT COUNT(DISTINCT s.id) FROM tv_series s
                   JOIN bouquet_series_category x ON x.category_id = s.category_id
                   WHERE x.bouquet_id = b.id) AS series_item_count,
                  (SELECT GROUP_CONCAT(c.name, ', ') FROM bouquet_movie_category x
                   JOIN movie_category c ON c.id = x.category_id WHERE x.bouquet_id = b.id) AS movie_names,
                  (SELECT GROUP_CONCAT(c.name, ', ') FROM bouquet_series_category x
                   JOIN series_category c ON c.id = x.category_id WHERE x.bouquet_id = b.id) AS series_names,
                  (SELECT GROUP_CONCAT(c.name, ', ') FROM bouquet_tv_category x
                   JOIN tv_category c ON c.id = x.category_id WHERE x.bouquet_id = b.id) AS tv_names,
                  (SELECT GROUP_CONCAT(c.name, ', ') FROM bouquet_radio_category x
                   JOIN radio_live_category c ON c.id = x.category_id WHERE x.bouquet_id = b.id) AS radio_names,
                  (SELECT GROUP_CONCAT(c.name, ', ') FROM bouquet_live_category x
                   JOIN live_channel_category c ON c.id = x.category_id WHERE x.bouquet_id = b.id) AS live_names
           FROM bouquet b ORDER BY b.name COLLATE NOCASE"""
    ).fetchall()
    selected = {}
    for item in bouquets:
        selected[item["id"]] = {
            "movie_ids": {
                row["category_id"] for row in db.execute(
                    "SELECT category_id FROM bouquet_movie_category WHERE bouquet_id = ?", (item["id"],)
                ).fetchall()
            },
            "series_ids": {
                row["category_id"] for row in db.execute(
                    "SELECT category_id FROM bouquet_series_category WHERE bouquet_id = ?", (item["id"],)
                ).fetchall()
            },
            "tv_ids": {
                row["category_id"] for row in db.execute(
                    "SELECT category_id FROM bouquet_tv_category WHERE bouquet_id = ?", (item["id"],)
                ).fetchall()
            },
            "radio_ids": {
                row["category_id"] for row in db.execute(
                    "SELECT category_id FROM bouquet_radio_category WHERE bouquet_id = ?", (item["id"],)
                ).fetchall()
            },
            "live_ids": {
                row["category_id"] for row in db.execute(
                    "SELECT category_id FROM bouquet_live_category WHERE bouquet_id = ?", (item["id"],)
                ).fetchall()
            },
        }
    packages = db.execute(
        "SELECT id, name, duration_value, duration_unit, active FROM service_package ORDER BY name COLLATE NOCASE"
    ).fetchall()
    users = db.execute(
        """SELECT u.id, u.name, u.username, u.notes, u.active, u.package_id,
                  u.package_assigned_at, u.expires_at, p.name AS package_name,
                  GROUP_CONCAT(b.name, ', ') AS bouquet_names
           FROM media_user u LEFT JOIN media_user_bouquet ub ON ub.user_id = u.id
           LEFT JOIN bouquet b ON b.id = ub.bouquet_id
           LEFT JOIN service_package p ON p.id = u.package_id
           GROUP BY u.id ORDER BY u.name COLLATE NOCASE"""
    ).fetchall()
    user_selected = {
        item["id"]: {
            row["bouquet_id"] for row in db.execute(
                "SELECT bouquet_id FROM media_user_bouquet WHERE user_id = ?", (item["id"],)
            ).fetchall()
        }
        for item in users
    }
    return render_template(
        "bouquets.html", movie_categories=movie_categories,
        series_categories=series_categories, live_categories=live_categories, radio_categories=radio_categories,
        tv_categories=tv_categories,
        bouquets=bouquets,
        selected=selected, users=users, user_selected=user_selected, packages=packages,
    )


@bp.post("/bouquets")
@login_required
def create():
    db = get_db()
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    try:
        if not name or len(name) > 80:
            raise ValueError("Bouquet adı 1–80 karakter olmalıdır.")
        if len(description) > 500:
            raise ValueError("Açıklama en fazla 500 karakter olabilir.")
        movie_ids = _validate_categories(db, "movie_category_ids", "movie_category")
        series_ids = _validate_categories(db, "series_category_ids", "series_category")
        live_ids = _validate_categories(db, "live_category_ids", "live_channel_category")
        radio_ids = _validate_categories(db, "radio_category_ids", "radio_live_category")
        tv_ids = _validate_categories(db, "tv_category_ids", "tv_category")
        cursor = db.execute(
            "INSERT INTO bouquet (name, description) VALUES (?, ?)", (name, description)
        )
        _save_categories(db, cursor.lastrowid, movie_ids, series_ids, live_ids, radio_ids, tv_ids)
        db.commit()
        flash(f"“{name}” bouquet'i oluşturuldu.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    except Exception:
        db.rollback()
        flash("Bu adla bir bouquet zaten var veya kayıt sırasında hata oluştu.", "error")
    return redirect(url_for("bouquets.index"))


@bp.post("/bouquets/<int:bouquet_id>/edit")
@login_required
def edit(bouquet_id):
    db = get_db()
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    try:
        if not name or len(name) > 80:
            raise ValueError("Bouquet adı 1–80 karakter olmalıdır.")
        if len(description) > 500:
            raise ValueError("Açıklama en fazla 500 karakter olabilir.")
        movie_ids = _validate_categories(db, "movie_category_ids", "movie_category")
        series_ids = _validate_categories(db, "series_category_ids", "series_category")
        live_ids = _validate_categories(db, "live_category_ids", "live_channel_category")
        radio_ids = _validate_categories(db, "radio_category_ids", "radio_live_category")
        tv_ids = _validate_categories(db, "tv_category_ids", "tv_category")
        changed = db.execute(
            "UPDATE bouquet SET name = ?, description = ? WHERE id = ?",
            (name, description, bouquet_id),
        ).rowcount
        if not changed:
            raise ValueError("Bouquet bulunamadı.")
        _save_categories(db, bouquet_id, movie_ids, series_ids, live_ids, radio_ids, tv_ids)
        db.commit()
        flash("Bouquet güncellendi.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    except Exception:
        db.rollback()
        flash("Bouquet adı kullanımda veya kayıt sırasında hata oluştu.", "error")
    return redirect(url_for("bouquets.index"))


@bp.post("/bouquets/<int:bouquet_id>/delete")
@login_required
def delete(bouquet_id):
    db = get_db()
    bouquet = db.execute("SELECT name FROM bouquet WHERE id = ?", (bouquet_id,)).fetchone()
    if not bouquet:
        flash("Bouquet bulunamadı.", "error")
    else:
        db.execute("DELETE FROM bouquet WHERE id = ?", (bouquet_id,))
        db.commit()
        flash(f"“{bouquet['name']}” bouquet'i silindi.", "success")
    return redirect(url_for("bouquets.index"))


@bp.post("/users")
@login_required
def create_user():
    db = get_db()
    name = request.form.get("name", "").strip()
    username = request.form.get("username", "").strip()
    notes = request.form.get("notes", "").strip()
    password = request.form.get("password", "")
    created = False
    try:
        if not name or len(name) > 100:
            raise ValueError("Kullanıcı adı/etiketi 1–100 karakter olmalıdır.")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            raise ValueError("Kullanıcı kodu 3–32 karakter olmalı; harf, rakam, nokta, tire ve alt çizgi kullanın.")
        if len(notes) > 500:
            raise ValueError("Not en fazla 500 karakter olabilir.")
        if not re.fullmatch(r"[A-Za-z0-9._-]{8,64}", password):
            raise ValueError("Şifre 8–64 karakter olmalı; harf, rakam, nokta, tire ve alt çizgi kullanın.")
        try:
            max_connections = int(request.form.get("max_connections", "1"))
        except (TypeError, ValueError):
            raise ValueError("Bağlantı limiti geçersiz.")
        if not 1 <= max_connections <= 10:
            raise ValueError("Bağlantı limiti 1–10 arasında olmalıdır.")
        bouquet_ids = _selected_ids("bouquet_ids")
        if bouquet_ids:
            marks = ",".join("?" for _ in bouquet_ids)
            found = db.execute(f"SELECT id FROM bouquet WHERE id IN ({marks})", bouquet_ids).fetchall()
            if len(found) != len(bouquet_ids):
                raise ValueError("Seçilen bouquet bulunamadı.")
        raw_package_id = request.form.get("package_id", "").strip()
        if not raw_package_id:
            raise ValueError("Kullanıcı oluşturmak için bir paket seçin.")
        package_id, package_assigned_at, expires_at = _package_assignment(db, raw_package_id)
        m3u_token = new_token()
        cursor = db.execute(
            """INSERT INTO media_user
               (name, username, notes, package_id, package_assigned_at, expires_at, m3u_token,
                password_hash, password_encrypted, max_connections)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, username, notes, package_id, package_assigned_at, expires_at, m3u_token,
             generate_password_hash(password), encrypt_password(password), max_connections),
        )
        db.executemany(
            "INSERT INTO media_user_bouquet (user_id, bouquet_id) VALUES (?, ?)",
            [(cursor.lastrowid, value) for value in bouquet_ids],
        )
        db.commit()
        created = True
        flash(f"“{name}” kullanıcısı oluşturuldu. Paket süresi başlatıldı ve M3U bağlantısı hazır.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    except Exception:
        db.rollback()
        flash("Bu kullanıcı kodu kullanımda veya kayıt sırasında hata oluştu.", "error")
    return redirect(url_for("customers.index") if created else url_for("customers.create"))


@bp.post("/users/<int:user_id>/edit")
@login_required
def edit_user(user_id):
    db = get_db()
    name = request.form.get("name", "").strip()
    notes = request.form.get("notes", "").strip()
    active = 1 if request.form.get("active") == "1" else 0
    password = request.form.get("password", "").strip()
    try:
        if not name or len(name) > 100:
            raise ValueError("Kullanıcı adı/etiketi 1–100 karakter olmalıdır.")
        if len(notes) > 500:
            raise ValueError("Not en fazla 500 karakter olabilir.")
        try:
            max_connections = int(request.form.get("max_connections", "1"))
        except (TypeError, ValueError):
            raise ValueError("Bağlantı limiti geçersiz.")
        if not 1 <= max_connections <= 10:
            raise ValueError("Bağlantı limiti 1–10 arasında olmalıdır.")
        if password and not re.fullmatch(r"[A-Za-z0-9._-]{8,64}", password):
            raise ValueError("Yeni şifre 8–64 karakter olmalı; harf, rakam, nokta, tire ve alt çizgi kullanın.")
        bouquet_ids = _selected_ids("bouquet_ids")
        if bouquet_ids:
            marks = ",".join("?" for _ in bouquet_ids)
            found = db.execute(f"SELECT id FROM bouquet WHERE id IN ({marks})", bouquet_ids).fetchall()
            if len(found) != len(bouquet_ids):
                raise ValueError("Seçilen bouquet bulunamadı.")
        existing_user = db.execute(
            "SELECT package_id, package_assigned_at, expires_at FROM media_user WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not existing_user:
            raise ValueError("Kullanıcı bulunamadı.")
        package_id, package_assigned_at, expires_at = existing_user["package_id"], existing_user["package_assigned_at"], existing_user["expires_at"]
        selected_package = request.form.get("package_id", "").strip()
        current_package = str(package_id) if package_id is not None else ""
        if selected_package != current_package:
            package_id, package_assigned_at, expires_at = _package_assignment(db, selected_package)
        if password:
            db.execute(
                "UPDATE media_user SET password_hash = ?, password_encrypted = ? WHERE id = ?",
                (generate_password_hash(password), encrypt_password(password), user_id),
            )
        changed = db.execute(
            """UPDATE media_user SET name = ?, notes = ?, active = ?, package_id = ?,
               package_assigned_at = ?, expires_at = ?, max_connections = ? WHERE id = ?""",
            (name, notes, active, package_id, package_assigned_at, expires_at, max_connections, user_id),
        ).rowcount
        if not changed:
            raise ValueError("Kullanıcı bulunamadı.")
        db.execute("DELETE FROM media_user_bouquet WHERE user_id = ?", (user_id,))
        db.executemany(
            "INSERT INTO media_user_bouquet (user_id, bouquet_id) VALUES (?, ?)",
            [(user_id, value) for value in bouquet_ids],
        )
        db.commit()
        flash("Kullanıcı ve bouquet atamaları güncellendi.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    except Exception:
        db.rollback()
        flash("Atamalar kaydedilirken hata oluştu.", "error")
    return redirect(url_for("customers.index"))


@bp.post("/users/<int:user_id>/delete")
@login_required
def delete_user(user_id):
    db = get_db()
    db.execute("DELETE FROM media_user WHERE id = ?", (user_id,))
    db.commit()
    flash("Kullanıcı profili silindi.", "success")
    return redirect(url_for("customers.index"))
