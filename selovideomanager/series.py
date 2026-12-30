import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import login_required

from . import get_db
from .series_library_storage import delete_series_media, episode_table, media_file
from .air_schedule import WEEKDAYS, parse_schedule, save_schedule, schedule_rows, today_weekday
from .movies import VIDEO_EXTENSIONS, _human_duration, _human_size, _media_root, _start_scan_if_due
from .tmdb import TMDBError, get_tmdb_api_key, tmdb_request


bp = Blueprint("series", __name__, url_prefix="/series")


def _catalogued_series():
    rows = get_db().execute(
        """SELECT s.id, s.tmdb_id, s.category_id, c.name AS category_name
           FROM tv_series s LEFT JOIN series_category c ON c.id = s.category_id"""
    ).fetchall()
    return {row["tmdb_id"]: dict(row) for row in rows}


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

    catalogued = _catalogued_series()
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
                    item["existing"] = catalogued.get(item.get("id"))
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
        weekdays=WEEKDAYS,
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

    catalogued = _catalogued_series()
    results = []
    for item in payload.get("results", [])[:8]:
        results.append({
            "id": item.get("id"),
            "existing": catalogued.get(item.get("id")),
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
        channel, air_days = parse_schedule(request.form)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("series.category", category_id=category_id))

    try:
        tmdb_id = int(request.form.get("tmdb_id", ""))
        if tmdb_id <= 0:
            raise ValueError
        existing = db.execute("SELECT id, category_id FROM tv_series WHERE tmdb_id = ?", (tmdb_id,)).fetchone()
        if existing:
            flash("Bu dizi zaten kayıtlı. Arama sonucundan mevcut kaydı açabilir veya kategorisini değiştirebilirsin.", "info")
            return redirect(url_for("series.category", category_id=category_id))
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
        save_schedule(db, series_id, channel, air_days)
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
    except sqlite3.IntegrityError:
        db.rollback()
        if db.execute("SELECT 1 FROM tv_series WHERE tmdb_id = ?", (tmdb_id,)).fetchone():
            flash("Bu dizi zaten kayıtlı. Mevcut kaydı arama sonucundan açabilirsin.", "info")
        else:
            flash("Dizi veya sezon bilgileri kaydedilemedi.", "error")
    except (TypeError, ValueError):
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

def _safe_media_file(relative_path):
    root = _media_root()
    try:
        root = root.resolve(strict=True)
        target = (root / relative_path).resolve(strict=True)
    except (OSError, TypeError):
        return None
    if not target.is_relative_to(root) or not target.is_file() or target.suffix.lower() not in VIDEO_EXTENSIONS:
        return None
    return target


def _probe_episode_file(path):
    if not shutil.which("ffprobe"):
        raise RuntimeError("ffprobe kurulu değil; dosya teknik bilgileri okunamıyor.")
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height,bit_rate",
            "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=40,
    )
    if result.returncode != 0:
        details = result.stderr.strip().splitlines()
        raise ValueError(details[-1][:250] if details else "Video dosyası okunamadı.")
    payload = json.loads(result.stdout)
    streams = payload.get("streams", [])
    video = max(
        (item for item in streams if item.get("codec_type") == "video"),
        key=lambda item: (item.get("width") or 0) * (item.get("height") or 0),
        default={},
    )
    if not video:
        raise ValueError("Seçilen dosyada video akışı bulunamadı.")
    audio = next((item for item in streams if item.get("codec_type") == "audio"), {})
    def bitrate(stream):
        try:
            return int(stream["bit_rate"]) if stream.get("bit_rate") else None
        except (TypeError, ValueError):
            return None
    try:
        duration = float(payload.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    return {
        "duration_seconds": duration,
        "width": int(video["width"]) if video.get("width") else None,
        "height": int(video["height"]) if video.get("height") else None,
        "video_bitrate": bitrate(video),
        "audio_bitrate": bitrate(audio),
        "video_codec": (video.get("codec_name") or "")[:40],
        "audio_codec": (audio.get("codec_name") or "")[:40],
    }


def _bitrate_label(value):
    if not value:
        return "—"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f} Mbps"
    return f"{round(value / 1000)} Kbps"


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

    scan_status = _start_scan_if_due(_media_root(), current_app.config["DATABASE_PATH"])
    episodes = []
    for row in db.execute(
        "SELECT * FROM series_episode WHERE season_id = ? ORDER BY episode_number",
        (season_id,),
    ).fetchall():
        item = dict(row)
        item["size_label"] = _human_size(item["file_size"])
        item["duration_label"] = _human_duration(item["duration_seconds"])
        item["resolution_label"] = (
            f"{item['width']} × {item['height']}" if item["width"] and item["height"] else "—"
        )
        item["video_bitrate_label"] = _bitrate_label(item["video_bitrate"])
        item["audio_bitrate_label"] = _bitrate_label(item["audio_bitrate"])
        item["file_exists"] = _safe_media_file(item["relative_path"]) is not None
        episodes.append(item)

    media_files = db.execute(
        """SELECT m.id, m.title, m.relative_path, m.file_size, m.container
           FROM movie m
           WHERE m.present = 1
             AND NOT EXISTS (SELECT 1 FROM series_episode ep WHERE ep.relative_path = m.relative_path)
           ORDER BY m.title COLLATE NOCASE, m.relative_path"""
    ).fetchall()

    added_numbers = {item["episode_number"] for item in episodes}
    available_episodes = []
    episode_error = ""
    if get_tmdb_api_key() and season["tmdb_id"] > 0:
        try:
            payload = tmdb_request(
                f"tv/{season['tmdb_id']}/season/{season['season_number']}",
                {"language": "tr-TR"},
            )
            for episode in payload.get("episodes", []):
                number = int(episode.get("episode_number") or 0)
                if number in added_numbers:
                    continue
                available_episodes.append({
                    "number": number,
                    "id": episode.get("id"),
                    "name": episode.get("name") or "",
                    "air_date": episode.get("air_date") or "",
                    "still_path": episode.get("still_path") or "",
                })
        except (TMDBError, TypeError, ValueError) as error:
            episode_error = str(error) if isinstance(error, TMDBError) else "TMDB bölüm önerileri okunamadı."
    elif season["tmdb_id"] <= 0:
        episode_error = "Yerel dizi kaydı. Bölüm numarası ve adı elle girilebilir."
    else:
        episode_error = "TMDB önerileri için Ayarlar sayfasına API anahtarı ekleyin; numara ve ad elle girilebilir."

    files = []
    for media in media_files:
        item = dict(media)
        item["size_label"] = _human_size(item["file_size"])
        files.append(item)

    return render_template(
        "series_season.html",
        series=season,
        season=season,
        episodes=episodes,
        available_episodes=available_episodes,
        episode_error=episode_error,
        media_files=files,
        scan_status=scan_status,
    )


@bp.post("/<int:series_id>/seasons/<int:season_id>/episodes")
@login_required
def add_episode(series_id, season_id):
    db = get_db()
    season = db.execute(
        """SELECT se.*, s.tmdb_id, s.name AS series_name
           FROM series_season se
           JOIN tv_series s ON s.id = se.series_id
           WHERE se.id = ? AND se.series_id = ?""",
        (season_id, series_id),
    ).fetchone()
    if not season:
        flash("Bu diziye ait sezon bulunamadı.", "error")
        return redirect(url_for("series.detail", series_id=series_id))

    try:
        episode_number = int(request.form.get("episode_number", ""))
        media_id = int(request.form.get("media_id", ""))
    except ValueError:
        flash("Bölüm numarası ve medya dosyası seçilmelidir.", "error")
        return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))

    name = request.form.get("name", "").strip()
    air_date = request.form.get("air_date", "").strip()
    if episode_number < 1 or episode_number > 10000:
        flash("Bölüm numarası 1 ile 10000 arasında olmalıdır.", "error")
        return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))
    if not name or len(name) > 250:
        flash("Bölüm adı 1–250 karakter olmalıdır.", "error")
        return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))
    if air_date and (len(air_date) != 10 or air_date[4:5] != "-" or air_date[7:8] != "-"):
        flash("Yayın tarihi YYYY-AA-GG biçiminde olmalıdır.", "error")
        return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))

    media = db.execute(
        "SELECT id, relative_path FROM movie WHERE id = ? AND present = 1",
        (media_id,),
    ).fetchone()
    if not media:
        flash("Seçilen video medya kütüphanesinde bulunamadı.", "error")
        return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))
    path = _safe_media_file(media["relative_path"])
    if path is None:
        flash("Video dosyası bulunamadı veya medya klasörünün dışına çıkıyor.", "error")
        return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))

    try:
        technical = _probe_episode_file(path)
        stat = path.stat()
        tmdb_episode_id = request.form.get("tmdb_episode_id", "").strip()
        try:
            tmdb_episode_id = int(tmdb_episode_id) if tmdb_episode_id else None
        except ValueError:
            tmdb_episode_id = None
        still_path = request.form.get("still_path", "").strip()
        if not still_path.startswith("/") or still_path.startswith("//") or len(still_path) > 255:
            still_path = ""
        db.execute(
            """INSERT INTO series_episode
               (series_id, season_id, tmdb_episode_id, episode_number, name, air_date, still_path, relative_path,
                file_size, duration_seconds, width, height, video_bitrate, audio_bitrate,
                video_codec, audio_codec, container)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                series_id, season_id, tmdb_episode_id, episode_number, name, air_date, still_path,
                media["relative_path"], stat.st_size, technical["duration_seconds"],
                technical["width"], technical["height"], technical["video_bitrate"],
                technical["audio_bitrate"], technical["video_codec"], technical["audio_codec"],
                path.suffix.lower().lstrip("."),
            ),
        )
        db.commit()
        flash(f"“{name}” bölümü sezona eklendi.", "success")
    except sqlite3.IntegrityError:
        db.rollback()
        flash("Bu bölüm numarası veya video dosyası daha önce eklenmiş.", "error")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        db.rollback()
        flash(f"Bölüm eklenemedi: {str(error)[:250]}", "error")
    return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))


@bp.post("/<int:series_id>/seasons/<int:season_id>/episodes/<int:episode_id>/delete")
@login_required
def delete_episode(series_id, season_id, episode_id):
    db = get_db()
    episode = db.execute(
        """SELECT name FROM series_episode
           WHERE id = ? AND series_id = ? AND season_id = ?""",
        (episode_id, series_id, season_id),
    ).fetchone()
    if not episode:
        flash("Bölüm kaydı bulunamadı.", "error")
    else:
        db.execute("DELETE FROM series_episode WHERE id = ?", (episode_id,))
        db.commit()
        flash(f"“{episode['name']}” listeden kaldırıldı. Video dosyası korunuyor.", "success")
    return redirect(url_for("series.season_detail", series_id=series_id, season_id=season_id))


@bp.get("/episodes/<int:episode_id>/play")
@login_required
def play_episode(episode_id):
    episode = get_db().execute(
        "SELECT relative_path, name FROM series_episode WHERE id = ?",
        (episode_id,),
    ).fetchone()
    if not episode:
        flash("Bölüm kaydı bulunamadı.", "error")
        return redirect(url_for("series.categories"))
    path = _safe_media_file(episode["relative_path"])
    if path is None:
        flash("Bölümün video dosyası medya klasöründe bulunamadı.", "error")
        return redirect(request.referrer or url_for("series.categories"))
    return send_file(path, conditional=True, as_attachment=False, download_name=path.name)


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
    if category_id and request.form.get("return_to_category") == "1":
        return redirect(url_for("series.category", category_id=category_id))
    return redirect(url_for("series.detail", series_id=series_id))


@bp.post("/<int:series_id>/delete")
@login_required
def delete_series(series_id):
    db = get_db()
    show = db.execute(
        "SELECT id, name, category_id FROM tv_series WHERE id = ?", (series_id,)
    ).fetchone()
    library_return = request.form.get("return_to_library") == "1"
    if not show:
        flash("Dizi bulunamadı.", "error")
        return redirect(url_for("series.library" if library_return else "series.categories"))
    try:
        removed = delete_series_media(db, _media_root(), series_id)
    except (ValueError, OSError, sqlite3.Error) as error:
        flash(f"Silme tamamlanamadı: {error}", "error")
        return redirect(url_for("series.library" if library_return else "series.detail",
                                **({} if library_return else {"series_id": series_id})))
    flash(f"“{show['name']}” ve sunucudaki {removed} bölüm dosyası silindi.", "success")
    if library_return:
        return redirect(url_for("series.library"))
    if show["category_id"]:
        return redirect(url_for("series.category", category_id=show["category_id"]))
    return redirect(url_for("series.categories"))


@bp.get("/library")
@login_required
def library():
    import socket
    query = request.args.get("q", "").strip()[:100]
    series_id = request.args.get("series", type=int)
    server_filter = request.args.get("server", "all")
    if server_filter not in {"all", "local"}:
        server_filter = "all"
    status = request.args.get("status", "all")
    if status not in {"all", "ready", "missing"}:
        status = "all"
    size = request.args.get("size", 10, type=int)
    if size not in {10, 25, 50, 100}:
        size = 10
    page = max(1, request.args.get("page", 1, type=int) or 1)
    sort = request.args.get("sort", "id")
    direction = request.args.get("direction", "desc")
    db = get_db()
    entries, total = episode_table(db, _media_root(), query, series_id, status, page, size, sort, direction)
    for entry in entries:
        entry["duration_label"] = _human_duration(entry["duration_seconds"])
        entry["video_rate"] = _bitrate_label(entry["video_bitrate"])
        entry["audio_rate"] = _bitrate_label(entry["audio_bitrate"])
    shows = db.execute("SELECT id, name FROM tv_series ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("series_library.html", entries=entries, total=total, page=page, size=size,
                           query=query, selected_series=series_id, status=status, sort=sort,
                           direction=direction, shows=shows, server_filter=server_filter, server_name=socket.gethostname())


@bp.get("/library/add")
@login_required
def library_add():
    db = get_db()
    shows = db.execute("SELECT id, name FROM tv_series ORDER BY name COLLATE NOCASE").fetchall()
    series_id = request.args.get("series", type=int)
    seasons = db.execute(
        "SELECT id, name, season_number FROM series_season WHERE series_id=? ORDER BY season_number",
        (series_id,),
    ).fetchall() if series_id else []
    return render_template("series_library_add.html", shows=shows, selected_series=series_id, seasons=seasons)


@bp.route("/library/episodes/<int:episode_id>/edit", methods=["GET", "POST"])
@login_required
def library_edit_episode(episode_id):
    from datetime import date
    db = get_db()
    episode = db.execute(
        """SELECT ep.*, s.name AS series_name, se.season_number FROM series_episode ep
           JOIN tv_series s ON s.id=ep.series_id JOIN series_season se ON se.id=ep.season_id
           WHERE ep.id=?""", (episode_id,),
    ).fetchone()
    if not episode:
        flash("Bölüm bulunamadı.", "error")
        return redirect(url_for("series.library"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        air_date = request.form.get("air_date", "").strip()
        try:
            if not name or len(name) > 250:
                raise ValueError("Bölüm adı 1–250 karakter olmalıdır.")
            if air_date:
                date.fromisoformat(air_date)
        except ValueError as error:
            flash(f"Geçersiz bölüm bilgisi: {error}", "error")
        else:
            db.execute("UPDATE series_episode SET name=?, air_date=? WHERE id=?", (name, air_date, episode_id))
            db.commit()
            flash("Bölüm bilgileri güncellendi.", "success")
            return redirect(url_for("series.library"))
    return render_template("series_library_edit.html", episode=episode)


@bp.post("/library/episodes/<int:episode_id>/refresh")
@login_required
def library_refresh_episode(episode_id):
    db = get_db()
    episode = db.execute("SELECT relative_path FROM series_episode WHERE id=?", (episode_id,)).fetchone()
    try:
        if not episode:
            raise ValueError("Bölüm bulunamadı.")
        path = media_file(_media_root(), episode["relative_path"])
        if not path.is_file():
            raise ValueError("Video dosyası bulunamadı.")
        info = _probe_episode_file(path)
        stat = path.stat()
        db.execute(
            """UPDATE series_episode SET file_size=?, duration_seconds=?, width=?, height=?,
               video_bitrate=?, audio_bitrate=?, video_codec=?, audio_codec=?, container=? WHERE id=?""",
            (stat.st_size, info["duration_seconds"], info["width"], info["height"],
             info["video_bitrate"], info["audio_bitrate"], info["video_codec"], info["audio_codec"],
             path.suffix.lower().lstrip("."), episode_id),
        )
        db.commit()
        flash("Akış bilgileri yenilendi.", "success")
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        db.rollback()
        flash(f"Akış bilgileri yenilenemedi: {error}", "error")
    return redirect(url_for("series.library"))


@bp.post("/library/episodes/<int:episode_id>/delete")
@login_required
def library_delete_episode(episode_id):
    db = get_db()
    episode = db.execute("SELECT series_id FROM series_episode WHERE id=?", (episode_id,)).fetchone()
    try:
        if not episode:
            raise ValueError("Bölüm bulunamadı.")
        delete_series_media(db, _media_root(), episode["series_id"], episode_id)
        flash("Bölüm ve bağlı video dosyası silindi.", "success")
    except (ValueError, OSError, sqlite3.Error) as error:
        flash(f"Bölüm silinemedi: {error}", "error")
    return redirect(url_for("series.library"))


@bp.get("/library/<int:series_id>/player")
@login_required
def library_player(series_id):
    db = get_db()
    show = db.execute("SELECT id, name FROM tv_series WHERE id=?", (series_id,)).fetchone()
    if not show:
        flash("Dizi bulunamadı.", "error")
        return redirect(url_for("series.library"))
    rows = db.execute(
        """SELECT ep.id, ep.name, ep.episode_number, ep.relative_path, se.season_number
           FROM series_episode ep JOIN series_season se ON se.id=ep.season_id
           WHERE ep.series_id=? ORDER BY se.season_number, ep.episode_number""", (series_id,)
    ).fetchall()
    root = _media_root()
    episodes = []
    for row in rows:
        try:
            if media_file(root, row["relative_path"]).is_file():
                episodes.append(row)
        except (ValueError, OSError):
            continue
    chosen = request.args.get("episode", type=int)
    current = next((ep for ep in episodes if ep["id"] == chosen), None)
    if chosen is not None and current is None:
        flash("Bölüm dosyası bulunamadı.", "error")
    if current is None and episodes:
        current = episodes[0]
    return render_template("series_library_player.html", series=show, episodes=episodes, current=current)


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
        """SELECT se.*, COUNT(ep.id) AS added_episode_count
           FROM series_season se
           LEFT JOIN series_episode ep ON ep.season_id = se.id
           WHERE se.series_id = ?
           GROUP BY se.id
           ORDER BY se.season_number""",
        (series_id,),
    ).fetchall()
    categories = db.execute("SELECT id, name FROM series_category ORDER BY name COLLATE NOCASE").fetchall()
    return render_template(
        "series_detail.html",
        series=show,
        seasons=seasons,
        categories=categories,
        weekdays=WEEKDAYS,
        air_days=[str(row[0]) for row in db.execute("SELECT weekday FROM series_air_day WHERE series_id = ?", (series_id,))],
        poster_url=_image_url(show["poster_path"], "w500"),
    )


@bp.post("/<int:series_id>/schedule")
@login_required
def update_schedule(series_id):
    db = get_db()
    if not db.execute("SELECT 1 FROM tv_series WHERE id = ?", (series_id,)).fetchone():
        flash("Dizi bulunamadı.", "error")
        return redirect(url_for("series.categories"))
    try:
        channel, days = parse_schedule(request.form)
    except ValueError as error:
        flash(str(error), "error")
    else:
        save_schedule(db, series_id, channel, days)
        db.commit()
        flash("Yayın bilgileri kaydedildi.", "success")
    return redirect(url_for("series.detail", series_id=series_id))


@bp.get("/schedule")
@login_required
def schedule():
    today = today_weekday()
    selected = request.args.get("day", str(today))
    if selected == "all":
        day = None
    else:
        try:
            day = int(selected)
            if day not in range(7):
                raise ValueError
        except ValueError:
            day = today
    return render_template(
        "series_schedule.html", weekdays=WEEKDAYS, today=today, selected=day,
        entries=schedule_rows(get_db(), day),
    )
