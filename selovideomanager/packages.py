from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db

bp = Blueprint("packages", __name__)


def init_db(app):
    with app.app_context():
        db = get_db()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS service_package (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                duration_value INTEGER NOT NULL DEFAULT 1,
                duration_unit TEXT NOT NULL DEFAULT 'month',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS service_package_bouquet (
                package_id INTEGER NOT NULL REFERENCES service_package(id) ON DELETE CASCADE,
                bouquet_id INTEGER NOT NULL REFERENCES bouquet(id) ON DELETE CASCADE,
                PRIMARY KEY (package_id, bouquet_id)
            );
            """
        )
        user_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(media_user)").fetchall()
        }
        for name, declaration in (
            ("package_id", "INTEGER REFERENCES service_package(id) ON DELETE SET NULL"),
            ("package_assigned_at", "TEXT"),
            ("expires_at", "TEXT"),
        ):
            if name not in user_columns:
                db.execute(f"ALTER TABLE media_user ADD COLUMN {name} {declaration}")
        db.commit()


def _bouquet_ids(db):
    raw = request.form.getlist("bouquet_ids")
    try:
        values = sorted({int(item) for item in raw})
    except (TypeError, ValueError):
        raise ValueError("Bouquet seçimi geçersiz.")
    if values:
        marks = ",".join("?" for _ in values)
        found = db.execute(f"SELECT id FROM bouquet WHERE id IN ({marks})", values).fetchall()
        if len(found) != len(values):
            raise ValueError("Seçilen bouquet bulunamadı.")
    return values


def _form_values():
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    try:
        duration_value = int(request.form.get("duration_value", ""))
    except (TypeError, ValueError):
        raise ValueError("Paket süresi geçerli bir sayı olmalıdır.")
    duration_unit = request.form.get("duration_unit", "")
    if not name or len(name) > 80:
        raise ValueError("Paket adı 1–80 karakter olmalıdır.")
    if len(description) > 500:
        raise ValueError("Açıklama en fazla 500 karakter olabilir.")
    if duration_unit not in {"day", "month", "year"}:
        raise ValueError("Süre birimini gün, ay veya yıl olarak seçin.")
    maximum = 100 if duration_unit == "year" else 1200
    if not 1 <= duration_value <= maximum:
        raise ValueError(f"Bu süre birimi için değer 1 ile {maximum} arasında olmalıdır.")
    return name, description, duration_value, duration_unit


def _save_bouquets(db, package_id, bouquet_ids):
    db.execute("DELETE FROM service_package_bouquet WHERE package_id = ?", (package_id,))
    db.executemany(
        "INSERT INTO service_package_bouquet (package_id, bouquet_id) VALUES (?, ?)",
        [(package_id, bouquet_id) for bouquet_id in bouquet_ids],
    )


@bp.get("/packages")
@login_required
def index():
    db = get_db()
    bouquets = db.execute("SELECT id, name FROM bouquet ORDER BY name COLLATE NOCASE").fetchall()
    packages = db.execute(
        """SELECT p.*,
                  COUNT(pb.bouquet_id) AS bouquet_count,
                  GROUP_CONCAT(b.name, ', ') AS bouquet_names
           FROM service_package p
           LEFT JOIN service_package_bouquet pb ON pb.package_id = p.id
           LEFT JOIN bouquet b ON b.id = pb.bouquet_id
           GROUP BY p.id ORDER BY p.name COLLATE NOCASE"""
    ).fetchall()
    selected = {
        package["id"]: {
            row["bouquet_id"] for row in db.execute(
                "SELECT bouquet_id FROM service_package_bouquet WHERE package_id = ?",
                (package["id"],),
            ).fetchall()
        }
        for package in packages
    }
    return render_template(
        "packages.html", packages=packages, bouquets=bouquets, selected=selected
    )


@bp.get("/packages/new")
@login_required
def new():
    bouquets = get_db().execute("SELECT id, name FROM bouquet ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("package_new.html", bouquets=bouquets)


@bp.post("/packages")
@login_required
def create():
    db = get_db()
    try:
        name, description, duration_value, duration_unit = _form_values()
        bouquet_ids = _bouquet_ids(db)
        cursor = db.execute(
            """INSERT INTO service_package (name, description, duration_value, duration_unit)
               VALUES (?, ?, ?, ?)""",
            (name, description, duration_value, duration_unit),
        )
        _save_bouquets(db, cursor.lastrowid, bouquet_ids)
        db.commit()
        flash(f"“{name}” paketi oluşturuldu.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
        return redirect(url_for("packages.new"))
    except Exception:
        db.rollback()
        flash("Bu adla paket zaten var veya kayıt sırasında hata oluştu.", "error")
        return redirect(url_for("packages.new"))
    return redirect(url_for("packages.index"))


@bp.post("/packages/<int:package_id>/edit")
@login_required
def edit(package_id):
    db = get_db()
    try:
        name, description, duration_value, duration_unit = _form_values()
        bouquet_ids = _bouquet_ids(db)
        active = 1 if request.form.get("active") == "1" else 0
        changed = db.execute(
            """UPDATE service_package SET name = ?, description = ?, duration_value = ?,
               duration_unit = ?, active = ? WHERE id = ?""",
            (name, description, duration_value, duration_unit, active, package_id),
        ).rowcount
        if not changed:
            raise ValueError("Paket bulunamadı.")
        _save_bouquets(db, package_id, bouquet_ids)
        db.commit()
        flash("Paket ve bouquet içeriği güncellendi. Atanmış kullanıcıların mevcut bitiş tarihleri korunur.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    except Exception:
        db.rollback()
        flash("Paket adı kullanımda veya kayıt sırasında hata oluştu.", "error")
    return redirect(url_for("packages.index"))


@bp.post("/packages/<int:package_id>/delete")
@login_required
def delete(package_id):
    db = get_db()
    package = db.execute("SELECT name FROM service_package WHERE id = ?", (package_id,)).fetchone()
    if not package:
        flash("Paket bulunamadı.", "error")
    else:
        db.execute(
            "UPDATE media_user SET package_id = NULL, package_assigned_at = NULL, expires_at = NULL WHERE package_id = ?",
            (package_id,),
        )
        db.execute("DELETE FROM service_package WHERE id = ?", (package_id,))
        db.commit()
        flash(f"“{package['name']}” paketi silindi; kullanıcı profilleri korunup paket atamaları temizlendi.", "success")
    return redirect(url_for("packages.index"))
