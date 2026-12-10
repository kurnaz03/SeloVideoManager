import sqlite3

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db
from .tmdb import TMDBError, get_tmdb_api_key, tmdb_request


bp = Blueprint("series", __name__, url_prefix="/series")


def _image_url(path, size="w342"):
    return f"https://image.tmdb.org/t/p/{size}{path}" if path else ""


@bp.get("/categories")
@login_required
def categories():
    rows = get_db().execute(
        """SELECT c.id, c.name, c.created_at, COUNT(s.id) AS series_count
           FROM series_category c
           LEFT JOIN tv_series s ON s.category_id = c.id
           GROUP BY c.id
           ORDER BY c.name COLLATE NOCASE"""
    ).fetchall()
    return render_template("series_categories.html", categories=rows)


@bp.post("/categories")
@login_required
def create_category():
    name = request.form.get("name", "").strip()
    if not name or len(name) > 80:
        flash("Dizi kategorisi adı 1–80 karakter olmalıdır.", "error")
    else:
        try:
            db = get_db()
            db.execute("INSERT INTO series_category (name) VALUES (?)", (name,))
            db.commit()
            flash("Dizi kategorisi oluşturuldu.", "success")
        except sqlite3.IntegrityError:
            get_db().rollback()
            flash("Bu dizi kategorisi zaten mevcut.", "error")
    return redirect(url_for("series.categories"))


@bp.post("/categories/<int:category_id>/edit")
@login_required
def edit_category(category_id):
    db = get_db()
    category = db.execute("SELECT id FROM series_category WHERE id = ?", (category_id,)).fetchone()
    name = request.form.get("name", "").strip()
    if not category:
        flash("Dizi kategorisi bulunamadı.", "error")
    elif not name or len(name) > 80:
        flash("Dizi kategorisi adı 1–80 karakter olmalıdır.", "error")
    else:
        try:
            db.execute("UPDATE series_category SET name = ? WHERE id = ?", (name, category_id))
            db.commit()
            flash("Dizi kategorisi güncellendi.", "success")
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Bu dizi kategorisi adı zaten kullanılıyor.", "error")
    return redirect(url_for("series.categories"))


@bp.post("/categories/<int:category_id>/delete")
@login_required
def delete_category(category_id):
    db = get_db()
    category = db.execute("SELECT name FROM series_category WHERE id = ?", (category_id,)).fetchone()
    if not category:
        flash("Dizi kategorisi bulunamadı.", "error")
    else:
        db.execute("UPDATE tv_series SET category_id = NULL WHERE category_id = ?", (category_id,))
        db.execute("DELETE FROM series_category WHERE id = ?", (category_id,))
        db.commit()
        flash(f"“{category['name']}” kategorisi silindi; diziler ve sezon kayıtları korundu.", "success")
    return redirect(url_for("series.categories"))


@bp.get("/categories/<int:category_id>")
@login_required
def category(category_id):
    db = get_db()
    category = db.execute("SELECT id, name FROM series_category WHERE id = ?", (category_id,)).fetchone()
    if not category:
        flash("Dizi kategorisi bulunamadı.", "error")
        return redirect(url_for("series.categories"))

    rows = db.execute(
        """SELECT s.*,
                  COUNT(se.id) AS season_count
           FROM tv_series s
           LEFT JOIN series_season se ON se.series_id = s.id
           WHERE s.category_id = ?
           GROUP BY s.id
           ORDER BY s.name COLLATE NOCASE""",
        (category_id,),
    ).fetchall()

    query = request.args.get("q", "").strip()[:100]
    search_results = []
    search_error = ""
    if query:
        if not get_tmdb_api_key():
            search_error = "Dizi aramak için önce Ayarlar sayfasına TMDB API anahtarını kaydedin."
        else:
            try:
                payload = tmdb_request(
                    "search/tv",
                    {"query": query, "language": "tr-TR", "include_adult": "false", "page": 1},
                )
                for item in payload.get("results", [])[:8]:
                    item["poster_url"] = _image_url(item.get("poster_path"))
                    search_results.append(item)
            except TMDBError as error:
                search_error = str(error)

    return render_template(
        "series.html",
        category=category,
        series=rows,
        query=query,
        search_results=search_results,
        search_error=search_error,
    )




@bp.get("/categories/<int:category_id>/suggestions")
@login_required
def suggestions(category_id):
    db = get_db()
    if not db.execute("SELECT 1 FROM series_category WHERE id = ?", (category_id,)).fetchone():
        return jsonify({"error": "Dizi kategorisi bulunamadı."}), 404

    query = request.args.get("q", "").strip()[:100]
    if len(query) < 2:
        return jsonify({"results": []})

    if not get_tmdb_api_key():
        return jsonify({"error": "Dizi önerileri için önce Ayarlar sayfasına TMDB API anahtarını kaydedin."}), 400

    try:
        payload = tmdb_request(
            "search/tv",
            {"query": query, "language": "tr-TR", "include_adult": "false", "page": 1},
        )
    except TMDBError as error:
        return jsonify({"error": str(error)}), 502

    results = []
    for item in payload.get("results", [])[:8]:
        results.append({
            "id": item.get("id"),
            "name": item.get("name") or item.get("original_name") or "",
            "first_air_date": item.get("first_air_date") or "",
            "overview": item.get("overview") or "",
            "poster_url": _image_url(item.get("poster_path")),
        })
    return jsonify({"results": results})

@bp.post("/categories/<int:category_id>/add")
@login_required
def add_from_tmdb(category_id):
    db = get_db()
    category = db.execute("SELECT id, name FROM series_category WHERE id = ?", (category_id,)).fetchone()
    if not category:
        flash("Dizi kategorisi bulunamadı.", "error")
        return redirect(url_for("series.categories"))

    try:
        tmdb_id = int(request.form.get("tmdb_id", ""))
        details = tmdb_request(f"tv/{tmdb_id}", {"language": "tr-TR"})
    except ValueError:
        flash("Geçersiz TMDB dizi numarası.", "error")
        return redirect(url_for("series.category", category_id=category_id))
    except TMDBError as error:
        flash(str(error), "error")
        return redirect(url_for("series.category", category_id=category_id))

    name = (details.get("name") or "").strip()
    if not name:
        flash("TMDB dizi adı döndürmedi.", "error")
        return redirect(url_for("series.category", category_id=category_id))

    if db.execute("SELECT 1 FROM tv_series WHERE tmdb_id = ?", (tmdb_id,)).fetchone():
        flash("Bu dizi daha önce kataloğa eklenmiş.", "info")
        return redirect(url_for("series.category", category_id=category_id))

    try:
        cursor = db.execute(
            """INSERT INTO tv_series
               (category_id, tmdb_id, name, original_name, overview, first_air_date, poster_path)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                category_id, tmdb_id, name, details.get("original_name") or "",
                details.get("overview") or "", details.get("first_air_date") or "",
                details.get("poster_path") or "",
            ),
        )
        series_id = cursor.lastrowid
        seasons = details.get("seasons") or []
        imported = 0
        for season in seasons:
            number = season.get("season_number")
            if not isinstance(number, int) or number < 0:
                continue
            db.execute(
                """INSERT OR IGNORE INTO series_season
                   (series_id, tmdb_season_id, season_number, name, overview, air_date, episode_count, poster_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    series_id, season.get("id"), number,
                    season.get("name") or f"Sezon {number}",
                    season.get("overview") or "", season.get("air_date") or "",
                    int(season.get("episode_count") or 0), season.get("poster_path") or "",
                ),
            )
            imported += 1
        db.commit()
        flash(f"“{name}” eklendi; TMDB'den {imported} sezon bilgisi alındı.", "success")
    except (sqlite3.IntegrityError, TypeError, ValueError):
        db.rollback()
        flash("Dizi veya sezon bilgileri kaydedilemedi.", "error")

    return redirect(url_for("series.category", category_id=category_id))




@bp.post("/<int:series_id>/seasons")
@login_required
def add_season(series_id):
    db = get_db()
    show = db.execute("SELECT id, name FROM tv_series WHERE id = ?", (series_id,)).fetchone()
    if not show:
        flash("Dizi bulunamadı.", "error")
        return redirect(url_for("series.categories"))

    try:
        season_number = int(request.form.get("season_number", ""))
        episode_count = int(request.form.get("episode_count", "0") or "0")
    except ValueError:
        flash("Sezon numarası ve bölüm sayısı sayı olmalıdır.", "error")
        return redirect(url_for("series.detail", series_id=series_id))

    name = request.form.get("name", "").strip()
    overview = request.form.get("overview", "").strip()
    air_date = request.form.get("air_date", "").strip()
    if season_number < 0 or season_number > 999:
        flash("Sezon numarası 0 ile 999 arasında olmalıdır.", "error")
    elif not name or len(name) > 120:
        flash("Sezon adı 1–120 karakter olmalıdır.", "error")
    elif episode_count < 0 or episode_count > 10000:
        flash("Bölüm sayısı 0 ile 10000 arasında olmalıdır.", "error")
    elif len(overview) > 4000:
        flash("Sezon açıklaması en fazla 4000 karakter olabilir.", "error")
    elif air_date and (len(air_date) != 10 or air_date[4:5] != "-" or air_date[7:8] != "-"):
        flash("Yayın tarihi YYYY-AA-GG biçiminde olmalıdır.", "error")
    else:
        try:
            db.execute(
                """INSERT INTO series_season
                   (series_id, tmdb_season_id, season_number, name, overview, air_date, episode_count, poster_path)
                   VALUES (?, NULL, ?, ?, ?, ?, ?, '')""",
                (series_id, season_number, name, overview, air_date, episode_count),
            )
            db.commit()
            flash(f"“{name}” sezonu {show['name']} dizisine eklendi.", "success")
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Bu sezon numarası bu dizi için zaten mevcut.", "error")

    return redirect(url_for("series.detail", series_id=series_id))





@bp.post("/<int:series_id>/seasons/<int:season_id>/delete")
@login_required
def delete_season(series_id, season_id):
    db = get_db()
    season = db.execute(
        "SELECT name FROM series_season WHERE id = ? AND series_id = ?",
        (season_id, series_id),
    ).fetchone()
    if not season:
        flash("Bu diziye ait sezon bulunamadı.", "error")
    else:
        db.execute(
            "DELETE FROM series_season WHERE id = ? AND series_id = ?",
            (season_id, series_id),
        )
        db.commit()
        flash(f"“{season['name']}” sezonu silindi.", "success")
    return redirect(url_for("series.detail", series_id=series_id))

@bp.get("/<int:series_id>/seasons/<int:season_id>")
@login_required
def season_detail(series_id, season_id):
    db = get_db()
    season = db.execute(
        """SELECT se.*, s.id AS parent_series_id, s.tmdb_id, s.name AS series_name, s.category_id
           FROM series_season se
           JOIN tv_series s ON s.id = se.series_id
           WHERE se.id = ? AND se.series_id = ?""",
        (season_id, series_id),
    ).fetchone()
    if not season:
        flash("Bu diziye ait sezon bulunamadı.", "error")
        return redirect(url_for("series.detail", series_id=series_id))

    episodes = []
    episode_error = ""
    if not get_tmdb_api_key():
        episode_error = "Bölüm listesini göstermek için Ayarlar sayfasına TMDB API anahtarını kaydedin."
    else:
        try:
            payload = tmdb_request(
                f"tv/{season['tmdb_id']}/season/{season['season_number']}",
                {"language": "tr-TR"},
            )
            for episode in payload.get("episodes", []):
                episode_number = int(episode.get("episode_number") or 0)
                runtime = episode.get("runtime")
                episodes.append({
                    **episode,
                    "code": f"S{int(season['season_number']):02d}E{episode_number:02d}",
                    "still_url": _image_url(episode.get("still_path"), "w300"),
                    "runtime_label": f"{runtime} dk" if runtime else "—",
                })
        except (TMDBError, TypeError, ValueError) as error:
            episode_error = str(error) if isinstance(error, TMDBError) else "TMDB bölüm bilgileri okunamadı."

    return render_template(
        "series_season.html",
        series=season,
        season=season,
        episodes=episodes,
        episode_error=episode_error,
    )


@bp.post("/<int:series_id>/category")
@login_required
def change_category(series_id):
    db = get_db()
    show = db.execute("SELECT id, name FROM tv_series WHERE id = ?", (series_id,)).fetchone()
    if not show:
        flash("Dizi bulunamadı.", "error")
        return redirect(url_for("series.categories"))

    raw_category_id = request.form.get("category_id", "").strip()
    category_id = None
    if raw_category_id:
        try:
            category_id = int(raw_category_id)
        except ValueError:
            flash("Geçersiz dizi kategorisi.", "error")
            return redirect(url_for("series.detail", series_id=series_id))
        category = db.execute("SELECT id FROM series_category WHERE id = ?", (category_id,)).fetchone()
        if not category:
            flash("Seçilen dizi kategorisi bulunamadı.", "error")
            return redirect(url_for("series.detail", series_id=series_id))

    db.execute("UPDATE tv_series SET category_id = ? WHERE id = ?", (category_id, series_id))
    db.commit()
    flash(f"“{show['name']}” dizisinin kategorisi güncellendi.", "success")
    return redirect(url_for("series.detail", series_id=series_id))


@bp.post("/<int:series_id>/delete")
@login_required
def delete_series(series_id):
    db = get_db()
    show = db.execute(
        "SELECT id, name, category_id FROM tv_series WHERE id = ?", (series_id,)
    ).fetchone()
    if not show:
        flash("Dizi bulunamadı.", "error")
        return redirect(url_for("series.categories"))

    category_id = show["category_id"]
    db.execute("DELETE FROM tv_series WHERE id = ?", (series_id,))
    db.commit()
    flash(f"“{show['name']}” dizisi ve bağlı sezon kayıtları silindi.", "success")
    if category_id and db.execute(
        "SELECT 1 FROM series_category WHERE id = ?", (category_id,)
    ).fetchone():
        return redirect(url_for("series.category", category_id=category_id))
    return redirect(url_for("series.categories"))

@bp.get("/<int:series_id>")
@login_required
def detail(series_id):
    db = get_db()
    show = db.execute(
        """SELECT s.*, c.name AS category_name FROM tv_series s
           LEFT JOIN series_category c ON c.id = s.category_id
           WHERE s.id = ?""",
        (series_id,),
    ).fetchone()
    if not show:
        flash("Dizi bulunamadı.", "error")
        return redirect(url_for("series.categories"))
    seasons = db.execute(
        "SELECT * FROM series_season WHERE series_id = ? ORDER BY season_number",
        (series_id,),
    ).fetchall()
    categories = db.execute("SELECT id, name FROM series_category ORDER BY name COLLATE NOCASE").fetchall()
    return render_template(
        "series_detail.html",
        series=show,
        seasons=seasons,
        categories=categories,
        poster_url=_image_url(show["poster_path"], "w500"),
    )
