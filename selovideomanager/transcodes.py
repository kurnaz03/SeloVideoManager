import json
from collections import deque
import mimetypes
import math
import os
import re
import sqlite3
import shutil
import subprocess
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import login_required
from werkzeug.utils import secure_filename

from . import csrf, get_db
from .movies import VIDEO_EXTENSIONS, _human_size, _media_root, _probe_file

bp = Blueprint("transcodes", __name__, url_prefix="/transcodes")
PROFILES = {
    "1080p-balanced": {"label": "1080p Dengeli · yaklaşık 5 GB / 2 saat", "height": 1080, "video_kbps": 5300, "audio_kbps": 160},
    "720p-balanced": {"label": "720p Dengeli · yaklaşık 3 GB / 2 saat", "height": 720, "video_kbps": 3000, "audio_kbps": 128},
    "480p-balanced": {"label": "480p Dengeli · yaklaşık 1.5 GB / 2 saat", "height": 480, "video_kbps": 1450, "audio_kbps": 96},
}
PROFILE_CHOICES = {
    "height": {360, 480, 576, 720, 1080, 1440, 2160},
    "width": {640, 854, 1024, 1280, 1920, 2560, 3840},
    "video_codec": {"h264", "h265", "av1"},
    "acceleration": {"auto", "cpu", "nvidia", "intel", "amd"},
    "speed": {"fast", "balanced", "quality"},
    "audio_codec": {"aac", "ac3", "mp3", "opus", "copy"},
    "container": {"mp4", "mkv"},
    "fps": {"source", "24", "25", "30", "50", "60"},
    "aspect": {"fit", "crop"},
    "subtitle_mode": {"drop", "copy"},
    "logo_position": {"top_left", "top_right", "bottom_left", "bottom_right", "center"},
}
OVERLAY_POSITIONS = {
    "top_left": "Sol üst", "top_center": "Üst orta", "top_right": "Sağ üst",
    "middle_left": "Orta sol", "center": "Tam orta", "middle_right": "Orta sağ",
    "bottom_left": "Sol alt", "bottom_center": "Alt orta", "bottom_right": "Sağ alt",
}

_worker_lock = threading.Lock()
_worker_running = False
_active_local_processes = {}
_active_local_processes_lock = threading.Lock()


def init_db(app):
    database = Path(app.config["DATABASE_PATH"])
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS transcode_job (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                movie_id INTEGER NOT NULL,
                source_path TEXT NOT NULL,
                output_path TEXT NOT NULL DEFAULT '',
                preset TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                progress REAL NOT NULL DEFAULT 0,
                duration_seconds REAL,
                output_size INTEGER,
                worker_server_id INTEGER,
                pause_requested INTEGER NOT NULL DEFAULT 0,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                error_report TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                started_at TEXT NOT NULL DEFAULT '',
                completed_at TEXT NOT NULL DEFAULT ''
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_transcode_queue ON transcode_job(status, worker_server_id, id)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS transcode_profile (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                settings_json TEXT NOT NULL DEFAULT '{}',
                logo_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS vod_channel_category (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                is_hidden INTEGER NOT NULL DEFAULT 1,
                transcode_profile_id INTEGER UNIQUE REFERENCES transcode_profile(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS vod_channel_category_video (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL REFERENCES vod_channel_category(id) ON DELETE CASCADE,
                movie_id INTEGER NOT NULL REFERENCES movie(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(category_id, movie_id)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_vod_category_video_category ON vod_channel_category_video(category_id, movie_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_vod_category_video_movie ON vod_channel_category_video(movie_id)")
        job_columns = {row[1] for row in connection.execute("PRAGMA table_info(transcode_job)").fetchall()}
        if "profile_json" not in job_columns:
            connection.execute("ALTER TABLE transcode_job ADD COLUMN profile_json TEXT NOT NULL DEFAULT '{}'")
        if "source_size" not in job_columns:
            connection.execute("ALTER TABLE transcode_job ADD COLUMN source_size INTEGER")
        if "telemetry_json" not in job_columns:
            connection.execute("ALTER TABLE transcode_job ADD COLUMN telemetry_json TEXT NOT NULL DEFAULT '{}'")
        if "comparison_source_path" not in job_columns:
            connection.execute("ALTER TABLE transcode_job ADD COLUMN comparison_source_path TEXT")
        if "queue_position" not in job_columns:
            connection.execute("ALTER TABLE transcode_job ADD COLUMN queue_position INTEGER")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_transcode_queue_position ON transcode_job(status, queue_position, id)")
        connection.execute("CREATE TABLE IF NOT EXISTS transcode_seed (name TEXT PRIMARY KEY)")
        seed_key = "1080p-2gb-target-v1"
        if not connection.execute("SELECT 1 FROM transcode_seed WHERE name=?", (seed_key,)).fetchone():
            name = "1080p · 2 GB hedef"
            existing = connection.execute("SELECT 1 FROM transcode_profile WHERE name=?", (name,)).fetchone()
            category = connection.execute("SELECT 1 FROM vod_channel_category WHERE name=?", (name,)).fetchone()
            if not existing and not category:
                settings = _default_profile("1080p-balanced")
                settings.update(name=name, video_kbps=2100, target_size_gb=2.0)
                cursor = connection.execute(
                    "INSERT INTO transcode_profile(name, settings_json) VALUES(?, ?)",
                    (name, json.dumps(settings, ensure_ascii=False)),
                )
                connection.execute(
                    "INSERT INTO vod_channel_category(name,is_hidden,transcode_profile_id) VALUES(?,1,?)",
                    (name, cursor.lastrowid),
                )
            connection.execute("INSERT INTO transcode_seed(name) VALUES(?)", (seed_key,))
        seed_key = "1080p-half-size-v1"
        if not connection.execute("SELECT 1 FROM transcode_seed WHERE name=?", (seed_key,)).fetchone():
            name = "1080p · Kaynak boyutunun %50'si"
            existing = connection.execute("SELECT 1 FROM transcode_profile WHERE name=?", (name,)).fetchone()
            category = connection.execute("SELECT 1 FROM vod_channel_category WHERE name=?", (name,)).fetchone()
            if not existing and not category:
                settings = _default_profile("1080p-balanced")
                settings.update(name=name, target_size_gb=0, target_size_percent=50, video_kbps=0)
                cursor = connection.execute(
                    "INSERT INTO transcode_profile(name, settings_json) VALUES(?, ?)",
                    (name, json.dumps(settings, ensure_ascii=False)),
                )
                connection.execute(
                    "INSERT INTO vod_channel_category(name,is_hidden,transcode_profile_id) VALUES(?,1,?)",
                    (name, cursor.lastrowid),
                )
            connection.execute("INSERT INTO transcode_seed(name) VALUES(?)", (seed_key,))


def _default_profile(preset):
    base = PROFILES[preset]
    return {
        "name": base["label"],
        "width": 1920,
        "height": base["height"],
        "video_codec": "h264",
        "acceleration": "auto",
        "quality": 23 if base["height"] >= 1080 else 24,
        "video_kbps": base["video_kbps"],
        "speed": "balanced",
        "audio_codec": "aac",
        "audio_kbps": base["audio_kbps"],
        "container": "mp4",
        "fps": "source",
        "aspect": "fit",
        "deinterlace": 0,
        "subtitle_mode": "drop",
        "logo_position": "top_left",
        "logo_width": 18,
        "logo_width_px": 320,
        "logo_height_px": 210,
        "logo_opacity": 85,
        "logo_margin": 24,
        "logo_path": "",
        "overlay_title_font_size": 36,
        "overlay_title_color": "#ffffff",
        "overlay_title_background_enabled": 1,
        "overlay_title_background_color": "#000000",
        "overlay_title_background_opacity": 65,
    }


def _profile_from_row(row):
    profile = json.loads(row["settings_json"] or "{}")
    profile["name"] = row["name"]
    profile["logo_path"] = row["logo_path"] or ""
    return profile


def _snapshot_for_preset(db, preset):
    if preset in PROFILES:
        raise ValueError("Hazır transcode profilleri kaldırıldı. Önce kendi profilinizi oluşturun.")
    if not preset.startswith("profile:"):
        raise ValueError("Dönüştürme profili geçersiz.")
    try:
        profile_id = int(preset.split(":", 1)[1])
    except ValueError:
        raise ValueError("Dönüştürme profili geçersiz.")
    row = db.execute(
        "SELECT id, name, settings_json, logo_path FROM transcode_profile WHERE id=?",
        (profile_id,),
    ).fetchone()
    if not row:
        raise ValueError("Seçilen transcode profili bulunamadı.")
    profile = _profile_from_row(row)
    profile["profile_id"] = profile_id
    return profile


def _job_profile(row):
    try:
        saved = json.loads(row["profile_json"] or "{}")
    except (TypeError, ValueError):
        saved = {}
    if saved:
        return saved
    preset = row["preset"]
    if preset in PROFILES:
        return _default_profile(preset)
    return {"name": preset, "width": 1920, "height": 1080, "video_codec": "h264",
            "acceleration": "auto", "quality": 23, "video_kbps": 0, "speed": "balanced",
            "audio_codec": "aac", "audio_kbps": 160, "container": "mp4", "fps": "source",
            "aspect": "fit", "deinterlace": 0, "subtitle_mode": "drop", "logo_path": ""}


def _target_duration(profile, known_duration, source):
    if not (profile.get("target_size_gb") or profile.get("target_size_percent")):
        return known_duration
    def positive(value):
        try:
            number = float(value)
            return number if math.isfinite(number) and number > 0 else None
        except (TypeError, ValueError):
            return None
    duration = positive(known_duration)
    if duration:
        return duration
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,duration",
             "-of", "json", str(source)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        data = json.loads(result.stdout)
        duration = positive((data.get("format") or {}).get("duration"))
        if not duration:
            durations = [positive(stream.get("duration")) for stream in data.get("streams", [])
                         if stream.get("codec_type") == "video"]
            duration = max((value for value in durations if value), default=None)
        if duration:
            return duration
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass
    raise ValueError("Kaynak videonun süresi FFprobe ile okunamadı. Dosyanın erişilebilir ve tamamlanmış olduğunu kontrol edin.")


def _apply_target_size(profile, duration, audio_count, source=None):
    target = float(profile.get("target_size_gb") or 0)
    percent = float(profile.get("target_size_percent") or 0)
    if percent:
        if source is None:
            raise ValueError("Kaynak dosya boyutu bilinmeli.")
        try:
            target = Path(source).stat().st_size * percent / 100 / 1_000_000_000
        except OSError:
            raise ValueError("Kaynak dosya boyutu okunamadı.") from None
        if target <= 0:
            raise ValueError("Kaynak dosya boş.")
    if not target:
        return
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Hedef boyut için video süresi bilinmeli. Medya bilgilerini yenileyin.")
    if profile.get("audio_codec") == "copy":
        raise ValueError("Hedef boyut için sesi yeniden kodlayan bir codec seçin.")
    # Reserve 2% for container overhead and bitrate variation. Audio bitrate is per track.
    total_kbps = target * 1_000_000_000 * 8 * 0.98 / duration / 1000
    video_kbps = int(total_kbps - max(0, audio_count) * int(profile.get("audio_kbps", 160)))
    if not 100 <= video_kbps <= 100000:
        raise ValueError("Bu süre ve ses sayısı için hedef boyut desteklenen bitrate aralığının dışında.")
    profile["video_kbps"] = video_kbps


def _validate_profile(form):
    def choice(key, default):
        value = form.get(key, default)
        if value not in PROFILE_CHOICES[key]:
            raise ValueError("Profil seçeneklerinden biri geçersiz.")
        return value

    name = form.get("name", "").strip()
    if not name or len(name) > 80:
        raise ValueError("Profil adı 1–80 karakter arasında olmalı.")
    try:
        width = int(form.get("width", "1920"))
        height = int(form.get("height", "1080"))
        quality = int(form.get("quality", "23"))
        video_kbps = int(form.get("video_kbps", "0") or 0)
        target_size_gb = float(form.get("target_size_gb", "0") or 0)
        target_size_percent = float(form.get("target_size_percent", "0") or 0)
        audio_kbps = int(form.get("audio_kbps", "160"))
        logo_width = int(form.get("logo_width_px", "320"))
        logo_height = int(form.get("logo_height_px", "210"))
        logo_opacity = int(form.get("logo_opacity", "85"))
        logo_margin = int(form.get("logo_margin", "24"))
        title_font_size = int(form.get("overlay_title_font_size", "36"))
        title_background_opacity = int(form.get("overlay_title_background_opacity", "65"))
    except (TypeError, ValueError):
        raise ValueError("Sayısal profil ayarlarından biri geçersiz.")
    if width not in PROFILE_CHOICES["width"] or height not in PROFILE_CHOICES["height"]:
        raise ValueError("Çözünürlük listeden seçilmeli.")
    if not 0 <= quality <= 51 or not 0 <= video_kbps <= 100000:
        raise ValueError("Video kalite değeri 0–51, bitrate değeri 0–100000 kbps olmalı.")
    if not math.isfinite(target_size_gb) or not (target_size_gb == 0 or 0.1 <= target_size_gb <= 1000):
        raise ValueError("Hedef boyut 0 veya 0,1–1000 GB arasında olmalı.")
    if not math.isfinite(target_size_percent) or not (target_size_percent == 0 or 1 <= target_size_percent <= 99):
        raise ValueError("Kaynak boyutu yüzdesi 0 veya 1–99 arasında olmalı.")
    if target_size_gb and target_size_percent:
        raise ValueError("Sabit boyut ve yüzde hedefinden yalnızca birini seçin.")
    if audio_kbps not in {64, 96, 128, 160, 192, 224, 256, 320, 384, 512}:
        raise ValueError("Ses bitrate değeri geçersiz.")
    if not 1 <= logo_width <= width or not 0 <= logo_height <= height or not 10 <= logo_opacity <= 100 or not 0 <= logo_margin <= 300:
        raise ValueError("Logo boyutu, saydamlığı veya kenar boşluğu sınır dışında.")
    if not 16 <= title_font_size <= 96 or not 0 <= title_background_opacity <= 100:
        raise ValueError("Yazı boyutu 16–96 px, arka plan saydamlığı 0–100 arasında olmalı.")
    def color_value(key, default):
        value = str(form.get(key, default) or default).strip().lower()
        if len(value) != 7 or value[0] != "#" or any(char not in "0123456789abcdef" for char in value[1:]):
            raise ValueError("Yazı ve arka plan rengi geçerli bir HEX renk olmalı.")
        return value
    title_color = color_value("overlay_title_color", "#ffffff")
    title_background_color = color_value("overlay_title_background_color", "#000000")
    values = {
        "width": width, "height": height, "video_codec": choice("video_codec", "h264"),
        "acceleration": choice("acceleration", "auto"), "quality": quality,
        "video_kbps": video_kbps, "target_size_gb": target_size_gb, "target_size_percent": target_size_percent, "speed": choice("speed", "balanced"),
        "audio_codec": choice("audio_codec", "aac"), "audio_kbps": audio_kbps,
        "container": choice("container", "mp4"), "fps": choice("fps", "source"),
        "aspect": choice("aspect", "fit"), "deinterlace": 1 if form.get("deinterlace") == "yes" else 0,
        "subtitle_mode": choice("subtitle_mode", "drop"),
        "logo_position": choice("logo_position", "top_left"),
        "logo_width_px": logo_width, "logo_height_px": logo_height, "logo_opacity": logo_opacity, "logo_margin": logo_margin,
        "overlay_title_font_size": title_font_size,
        "overlay_title_color": title_color,
        "overlay_title_background_enabled": 1 if form.get("overlay_title_background_enabled") == "yes" else 0,
        "overlay_title_background_color": title_background_color,
        "overlay_title_background_opacity": title_background_opacity,
    }
    if (target_size_gb or target_size_percent) and values["audio_codec"] == "copy":
        raise ValueError("Hedef boyut için sesi yeniden kodlayan bir codec seçin.")
    if values["subtitle_mode"] == "copy" and values["container"] != "mkv":
        raise ValueError("Altyazıyı kopyalamak için MKV kapsayıcısını seçin.")
    if values["audio_codec"] == "opus" and values["container"] != "mkv":
        raise ValueError("Opus ses için MKV kapsayıcısını seçin.")
    return name, values


def _store_profile_logo(upload):
    if not upload or not upload.filename:
        return ""
    filename = secure_filename(upload.filename)
    suffix = Path(filename).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise ValueError("Logo PNG, JPG veya WebP biçiminde olmalı.")
    data = upload.stream.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise ValueError("Logo dosyası en fazla 5 MiB olabilir.")
    valid = (
        (suffix == ".png" and data.startswith(bytes.fromhex("89504e470d0a1a0a")))
        or (suffix in {".jpg", ".jpeg"} and data.startswith(bytes.fromhex("ffd8ff")))
        or (suffix == ".webp" and len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )
    if not valid:
        raise ValueError("Logo dosyasının içeriği uzantısıyla eşleşmiyor.")
    root, _ = _media_paths("_transcode_logos/logo.png")
    directory = root / "_transcode_logos"
    directory.mkdir(parents=True, exist_ok=True)
    stored_name = secrets.token_hex(16) + suffix
    target = directory / stored_name
    target.write_bytes(data)
    return (Path("_transcode_logos") / stored_name).as_posix()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _media_paths(relative_path):
    root = _media_root().resolve()
    source = (root / relative_path).resolve()
    if not source.is_relative_to(root):
        raise ValueError("Medya yolu kök klasörün dışına çıkamaz.")
    return root, source


def _probe_stream_tracks(path):
    if not shutil.which("ffprobe"):
        raise ValueError("Ses ve altyazı bilgisi için ffprobe kurulu olmalı.")
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=index,codec_type,codec_name,channels:stream_tags=language,title",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    payload = json.loads(result.stdout or "{}")
    tracks = []
    for stream in payload.get("streams", []):
        kind = stream.get("codec_type")
        if kind not in {"audio", "subtitle"}:
            continue
        tags = stream.get("tags") or {}
        language = str(tags.get("language") or "und")[:16]
        title = str(tags.get("title") or "")[:120]
        codec = str(stream.get("codec_name") or "bilinmiyor")[:32]
        channels = stream.get("channels")
        details = [language.upper(), codec]
        if kind == "audio" and channels:
            details.append(f"{channels} kanal")
        if title:
            details.append(title)
        tracks.append({
            "index": int(stream["index"]), "kind": kind, "language": language,
            "codec": codec, "channels": channels, "title": title,
            "label": " · ".join(details),
        })
    return tracks


def _selected_stream_maps(profile, key, fallback):
    selected = profile.get(key)
    if not isinstance(selected, list):
        return ["-map", f"0:{fallback}"]
    result, seen = [], set()
    for value in selected:
        try:
            index = int(value)
        except (TypeError, ValueError):
            continue
        if index < 0 or index in seen:
            continue
        seen.add(index)
        result.extend(["-map", f"0:{index}"])
    return result


def _compatible_servers(db, acceleration="auto", min_agent_version=2):
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.execute(
        """SELECT s.id, s.name, s.last_version, s.gpu_status, s.gpu_name, s.active_jobs,
                  s.load_1m, s.cpu_cores, s.ram_total_gib, s.ram_used_percent,
                  (SELECT COUNT(*) FROM download_job d
                   WHERE d.worker_server_id=s.id AND d.status IN ('queued','downloading','paused')) +
                  (SELECT COUNT(*) FROM transcode_job t
                   WHERE t.worker_server_id=s.id AND t.status IN ('queued','processing','paused')) AS work_count
           FROM balance_server s
           WHERE s.agent_enabled=1 AND s.agent_token_hash!=''
             AND CAST(s.last_version AS INTEGER)>=?
             AND s.last_seen_at>=?""",
        (min_agent_version, cutoff),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        gpu_name = str(item.get("gpu_name") or "").lower()
        item["gpu_vendor"] = next((vendor for vendor in ("nvidia", "intel", "amd") if vendor in gpu_name), "")
        if acceleration in {"nvidia", "intel", "amd"}:
            if item["gpu_status"] != "ready" or item["gpu_vendor"] != acceleration:
                continue
        result.append(item)
    return result


def _choose_server(db, acceleration="auto", min_agent_version=2):
    rows = _compatible_servers(db, acceleration, min_agent_version)
    if not rows:
        return None
    ranked = sorted(
        rows,
        key=lambda row: (
            0 if row["gpu_status"] == "ready" and row["gpu_name"] else 1,
            row["work_count"] or 0,
            row["active_jobs"] or 0,
            row["id"],
        ),
    )
    return ranked[0]["id"]


def _required_agent_version(profile):
    return 14 if profile.get("logo_path") and profile.get("logo_width_px") else 9


def _visible_servers(db):
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.execute(
        """SELECT id, name, last_version, last_seen_at, agent_enabled, agent_token_hash,
                  gpu_status, gpu_name, active_jobs FROM balance_server ORDER BY name COLLATE NOCASE"""
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        name = str(item.get("gpu_name") or "").lower()
        item["gpu_vendor"] = next((vendor for vendor in ("nvidia", "intel", "amd") if vendor in name), "")
        item["online"] = bool(item["agent_enabled"] and item.pop("agent_token_hash", "") and (item["last_seen_at"] or "") >= cutoff)
        item.pop("agent_token_hash", None)
        item["work_count"] = item["active_jobs"] or 0
        result.append(item)
    return result


def _select_server(db, requested, profile):
    choice = str(requested or "auto").strip().lower()
    acceleration = profile.get("acceleration", "auto")
    min_agent_version = _required_agent_version(profile)
    if choice == "auto":
        server_id = _choose_server(db, acceleration, min_agent_version)
        if acceleration in {"nvidia", "intel", "amd"} and server_id is None:
            raise ValueError(f"{acceleration.upper()} için çevrimiçi ve uyumlu bir denge sunucusu bulunamadı.")
        return "auto", server_id
    if choice == "main":
        if acceleration in {"nvidia", "intel", "amd"}:
            raise ValueError("GPU hızlandırmalı profiller için uyumlu bir denge sunucusu seçin.")
        return "main", None
    try:
        server_id = int(choice)
    except ValueError:
        raise ValueError("Dönüştürme sunucusu seçimi geçersiz.")
    compatible = _compatible_servers(db, acceleration, min_agent_version)
    if not any(row["id"] == server_id for row in compatible):
        raise ValueError("Seçilen sunucu çevrimdışı veya bu profil için uyumlu değil. Sunucuyu yeniden seçin.")
    return str(server_id), server_id




def _job_dict(row):
    result = dict(row)
    try:
        snapshot = json.loads(result.get("profile_json") or "{}")
    except (TypeError, ValueError):
        snapshot = {}
    result["profile_label"] = snapshot.get("name") or PROFILES.get(result.get("preset"), {}).get("label", result.get("preset", ""))
    result["profile_settings"] = snapshot
    choice = str(snapshot.get("server_choice") or "")
    if result.get("worker_name"):
        result["server_label"] = result["worker_name"]
    elif choice == "main" or (result.get("status") != "draft" and result.get("worker_server_id") is None):
        result["server_label"] = "Ana sunucu"
    elif choice == "auto":
        result["server_label"] = "Otomatik sunucu seçimi"
    elif choice.isdigit():
        result["server_label"] = f"Sunucu #{choice}"
    else:
        result["server_label"] = "Sunucu henüz seçilmedi"
    return result


@bp.get("/profiles")
@login_required
def profile_list():
    rows = get_db().execute(
        """SELECT p.id, p.name, p.settings_json, p.logo_path, p.created_at,
                  c.id AS category_id, c.is_hidden,
                  (SELECT COUNT(*) FROM vod_channel_category_video v
                   WHERE v.category_id=c.id) AS video_count
           FROM transcode_profile p
           LEFT JOIN vod_channel_category c ON c.transcode_profile_id=p.id
           ORDER BY p.name COLLATE NOCASE"""
    ).fetchall()
    profiles = []
    for row in rows:
        item = dict(row)
        try:
            item["settings"] = json.loads(item["settings_json"] or "{}")
        except (TypeError, ValueError):
            item["settings"] = {}
        profiles.append(item)
    return render_template("transcode_profiles.html", profiles=profiles)


@bp.get("/profiles/<int:profile_id>/videos")
@login_required
def profile_videos(profile_id):
    db = get_db()
    profile = db.execute(
        """SELECT p.id, p.name, c.id AS category_id
           FROM transcode_profile p
           LEFT JOIN vod_channel_category c ON c.transcode_profile_id=p.id
           WHERE p.id=?""", (profile_id,)
    ).fetchone()
    if not profile:
        flash("Transcode profili bulunamadı.", "error")
        return redirect(url_for("transcodes.profile_list"))
    if not profile["category_id"]:
        flash("Bu profilin gizli kategorisi bulunamadı.", "error")
        return redirect(url_for("transcodes.profile_list"))
    rows = db.execute(
        """SELECT m.id, m.title, m.relative_path, m.file_size, m.width, m.height,
                  m.container, m.duration_seconds
           FROM vod_channel_category_video v
           JOIN movie m ON m.id=v.movie_id
           WHERE v.category_id=? AND m.present=1
           ORDER BY m.title COLLATE NOCASE, m.relative_path""",
        (profile["category_id"],),
    ).fetchall()
    videos = []
    for row in rows:
        item = dict(row)
        item["size_label"] = _human_size(item.get("file_size"))
        item["resolution_label"] = (
            f"{item['width']} × {item['height']}"
            if item.get("width") and item.get("height") else "—"
        )
        seconds = int(item.get("duration_seconds") or 0)
        item["duration_label"] = (
            f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"
            if seconds else "—"
        )
        videos.append(item)
    return render_template("transcode_profile_videos.html", profile=profile, videos=videos)


@bp.post("/profiles/<int:profile_id>/videos/<int:movie_id>/remove")
@login_required
def remove_profile_video(profile_id, movie_id):
    db = get_db()
    category = db.execute(
        """SELECT c.id FROM transcode_profile p
           JOIN vod_channel_category c ON c.transcode_profile_id=p.id
           WHERE p.id=?""", (profile_id,)
    ).fetchone()
    if not category:
        flash("Profilin gizli kategorisi bulunamadı.", "error")
        return redirect(url_for("transcodes.profile_list"))
    removed = db.execute(
        "DELETE FROM vod_channel_category_video WHERE category_id=? AND movie_id=?",
        (category["id"], movie_id),
    ).rowcount
    db.commit()
    if removed:
        flash("Video gizli kategoriden çıkarıldı; medya dosyası korundu.", "success")
    else:
        flash("Video bu gizli kategoride bulunamadı.", "error")
    return redirect(url_for("transcodes.profile_videos", profile_id=profile_id))


@bp.get("/profiles/new")
@login_required
def profile_new():
    return render_template("transcode_profile_form.html", profile=None)


@bp.get("/profiles/<int:profile_id>/edit")
@login_required
def profile_edit(profile_id):
    row = get_db().execute(
        "SELECT * FROM transcode_profile WHERE id=?", (profile_id,)
    ).fetchone()
    if not row:
        flash("Transcode profili bulunamadı.", "error")
        return redirect(url_for("transcodes.profile_list"))
    profile = dict(row)
    profile["settings"] = json.loads(profile["settings_json"] or "{}")
    return render_template("transcode_profile_form.html", profile=profile)


@bp.post("/profiles/save")
@login_required
def profile_save():
    db = get_db()
    raw_id = request.form.get("profile_id", "").strip()
    try:
        profile_id = int(raw_id) if raw_id else None
        name, settings = _validate_profile(request.form)
    except (TypeError, ValueError) as error:
        flash(str(error) or "Profil bilgileri geçersiz.", "error")
        return redirect(url_for("transcodes.profile_edit", profile_id=raw_id) if raw_id.isdigit() else url_for("transcodes.profile_new"))
    duplicate = db.execute(
        "SELECT id FROM transcode_profile WHERE name=? COLLATE NOCASE AND id IS NOT ?",
        (name, profile_id),
    ).fetchone()
    if duplicate:
        flash("Bu profil adı zaten kullanılıyor.", "error")
        return redirect(url_for("transcodes.profile_edit", profile_id=profile_id) if profile_id else url_for("transcodes.profile_new"))
    current = db.execute("SELECT id, name, logo_path FROM transcode_profile WHERE id=?", (profile_id,)).fetchone() if profile_id else None
    if profile_id and not current:
        flash("Düzenlenecek profil bulunamadı.", "error")
        return redirect(url_for("transcodes.profile_list"))
    upload = request.files.get("logo")
    try:
        logo_path = _store_profile_logo(upload) if upload and upload.filename else (current["logo_path"] if current else "")
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("transcodes.profile_edit", profile_id=profile_id) if profile_id else url_for("transcodes.profile_new"))
    if request.form.get("remove_logo") == "yes":
        logo_path = ""
    if profile_id:
        old_name = current["name"]
        db.execute(
            """UPDATE transcode_profile SET name=?, settings_json=?, logo_path=?,
               updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (name, json.dumps(settings, ensure_ascii=False), logo_path, profile_id),
        )
        category = db.execute(
            "SELECT id FROM vod_channel_category WHERE transcode_profile_id=?", (profile_id,)
        ).fetchone()
        if category:
            conflict = db.execute(
                "SELECT id FROM vod_channel_category WHERE name=? COLLATE NOCASE AND id!=?",
                (name, category["id"]),
            ).fetchone()
            if conflict:
                db.rollback()
                flash("Aynı adda başka gizli Vod Channels kategorisi bulundu.", "error")
                return redirect(url_for("transcodes.profile_edit", profile_id=profile_id))
            db.execute("UPDATE vod_channel_category SET name=?, is_hidden=1 WHERE id=?", (name, category["id"]))
        else:
            db.execute(
                "INSERT OR IGNORE INTO vod_channel_category(name,is_hidden,transcode_profile_id) VALUES(?,1,?)",
                (name, profile_id),
            )
        db.commit()
        flash("Transcode profili ve gizli kategorisi güncellendi.", "success")
    else:
        conflict = db.execute("SELECT id FROM vod_channel_category WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        if conflict:
            flash("Bu adda bir Vod Channels kategorisi zaten mevcut.", "error")
            return redirect(url_for("transcodes.profile_new"))
        cursor = db.execute(
            "INSERT INTO transcode_profile(name,settings_json,logo_path) VALUES(?,?,?)",
            (name, json.dumps(settings, ensure_ascii=False), logo_path),
        )
        db.execute(
            "INSERT INTO vod_channel_category(name,is_hidden,transcode_profile_id) VALUES(?,1,?)",
            (name, cursor.lastrowid),
        )
        db.commit()
        flash("Profil oluşturuldu; aynı adda gizli Vod Channels kategorisi hazırlandı.", "success")
    return redirect(url_for("transcodes.profile_list"))


@bp.post("/profiles/<int:profile_id>/delete")
@login_required
def profile_delete(profile_id):
    db = get_db()
    row = db.execute("SELECT id, name FROM transcode_profile WHERE id=?", (profile_id,)).fetchone()
    if not row:
        flash("Silinecek profil bulunamadı.", "error")
        return redirect(url_for("transcodes.profile_list"))
    active = db.execute(
        """SELECT COUNT(*) FROM transcode_job WHERE preset=? AND status IN ('queued','processing','paused')""",
        (f"profile:{profile_id}",),
    ).fetchone()[0]
    if active:
        flash("Bu profile bağlı transcode işi sürüyor. İşler bitince profili silebilirsin.", "error")
        return redirect(url_for("transcodes.profile_list"))
    db.execute(
        "UPDATE vod_channel_category SET transcode_profile_id=NULL, is_hidden=1 WHERE transcode_profile_id=?",
        (profile_id,),
    )
    db.execute("DELETE FROM transcode_profile WHERE id=?", (profile_id,))
    db.commit()
    flash("Profil silindi; gizli kategori gelecekteki Vod Channels bağlantısı için korundu.", "success")
    return redirect(url_for("transcodes.profile_list"))


@bp.get("/profiles/<int:profile_id>/logo")
@login_required
def profile_logo(profile_id):
    row = get_db().execute("SELECT logo_path FROM transcode_profile WHERE id=?", (profile_id,)).fetchone()
    if not row or not row["logo_path"]:
        return jsonify(error="Profil logosu bulunamadı."), 404
    root, path = _media_paths(row["logo_path"])
    if not path.is_file():
        return jsonify(error="Profil logosu bulunamadı."), 404
    return send_file(path, conditional=True)


@bp.get("/api/agent/transcodes/<int:job_id>/logo")
@csrf.exempt
def agent_transcode_logo(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT profile_json FROM transcode_job
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(error="Logo bu ajana ait etkin işe bağlı değil."), 404
    try:
        profile = json.loads(row["profile_json"] or "{}")
    except (TypeError, ValueError):
        profile = {}
    relative = profile.get("logo_path") if isinstance(profile, dict) else ""
    if not relative:
        return jsonify(error="Bu profil için logo tanımlı değil."), 404
    try:
        _root, path = _media_paths(relative)
    except ValueError:
        return jsonify(error="Logo yolu geçersiz."), 400
    if not path.is_file() or path.stat().st_size > 5 * 1024 * 1024:
        return jsonify(error="Profil logosu bulunamadı veya boyutu geçersiz."), 404
    return send_file(path, conditional=True, as_attachment=False)


def _load_jobs(db, limit=40):
    return [
        _job_dict(row)
        for row in db.execute(
            """SELECT t.*, m.title AS source_title,
                      CASE WHEN ep.id IS NULL THEN m.title
                           ELSE COALESCE(ts.name, 'Dizi') || ' · S' || printf('%02d', ss.season_number)
                                || 'E' || printf('%02d', ep.episode_number) || ' · ' || COALESCE(ep.name, m.title)
                      END AS media_title,
                      s.name AS worker_name
               FROM transcode_job t
               LEFT JOIN movie m ON m.id=t.movie_id
               LEFT JOIN series_episode ep ON ep.relative_path=m.relative_path
               LEFT JOIN tv_series ts ON ts.id=ep.series_id
               LEFT JOIN series_season ss ON ss.id=ep.season_id
               LEFT JOIN balance_server s ON s.id=t.worker_server_id
               ORDER BY CASE t.status WHEN 'processing' THEN 0 WHEN 'queued' THEN 1 WHEN 'draft' THEN 2 ELSE 3 END,
                        CASE WHEN t.status='queued' THEN t.queue_position IS NULL END,
                        CASE WHEN t.status='queued' THEN t.queue_position END,
                        CASE WHEN t.status='queued' THEN t.id END,
                        t.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    ]

def _available_encoders():
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg kurulu değil.")
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
        text=True, timeout=15, check=True,
    )
    return result.stdout


def _select_encoder(profile):
    codec = profile.get("video_codec", "h264")
    acceleration = profile.get("acceleration", "auto")
    mapping = {
        "h264": {"cpu": "libx264", "nvidia": "h264_nvenc", "intel": "h264_qsv", "amd": "h264_vaapi"},
        "h265": {"cpu": "libx265", "nvidia": "hevc_nvenc", "intel": "hevc_qsv", "amd": "hevc_vaapi"},
        "av1": {"cpu": "libsvtav1", "nvidia": "av1_nvenc", "intel": "av1_qsv", "amd": "av1_vaapi"},
    }
    encoders = _available_encoders()
    choices = mapping.get(codec)
    if not choices:
        raise ValueError("Video codec seçeneği geçersiz.")
    order = ["nvidia", "intel", "amd", "cpu"] if acceleration == "auto" else [acceleration]
    for backend in order:
        encoder = choices.get(backend)
        if backend == "cpu" and codec == "av1":
            encoder = next((name for name in ("libsvtav1", "libaom-av1") if name in encoders), None)
        if not encoder or encoder not in encoders:
            continue
        if backend == "nvidia":
            try:
                subprocess.run(["nvidia-smi", "-L"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5, check=True)
                if codec == "av1":
                    names = subprocess.run(
                        ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                        capture_output=True, text=True, timeout=5, check=True,
                    ).stdout.lower()
                    if not any(token in names for token in ("rtx 40", "rtx 50", "l40", "l4", "rtx pro 6000")):
                        continue
            except (OSError, subprocess.SubprocessError):
                continue
        if backend in {"intel", "amd"} and not Path("/dev/dri/renderD128").exists():
            continue
        return backend, encoder
    if acceleration == "auto":
        raise RuntimeError("FFmpeg bu video codec için uyumlu CPU veya GPU kodlayıcısı sunmuyor.")
    raise RuntimeError(f"Seçilen {acceleration} kodlayıcısı bu sunucuda hazır değil. Otomatik veya CPU seçin.")


def _logo_scale(profile):
    if profile.get("logo_width_px"):
        width = max(1, min(3840, int(profile["logo_width_px"])))
        height = max(0, min(2160, int(profile.get("logo_height_px") or 0)))
        return str(width), str(height or -1)
    ratio = max(5, min(50, int(profile.get("logo_width", 18)))) / 100
    return f"main_w*{ratio:.2f}", "-1"


def _title_overlay_filter(profile, output):
    title = str(profile.get("overlay_title_text") or "").replace("\r", " ").replace("\n", " ").strip()[:240]
    if not profile.get("overlay_title_enabled") or not title:
        return ""
    overlay_file = Path(str(output) + ".title.txt")
    overlay_file.write_text(title, encoding="utf-8")
    path = str(overlay_file.resolve())
    path = path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace(",", "\\,")
    positions = {
        "top_left": ("24", "24"),
        "top_center": ("(w-text_w)/2", "24"),
        "top_right": ("w-text_w-24", "24"),
        "middle_left": ("24", "(h-text_h)/2"),
        "center": ("(w-text_w)/2", "(h-text_h)/2"),
        "middle_right": ("w-text_w-24", "(h-text_h)/2"),
        "bottom_left": ("24", "h-text_h-24"),
        "bottom_center": ("(w-text_w)/2", "h-text_h-24"),
        "bottom_right": ("w-text_w-24", "h-text_h-24"),
    }
    x, y = positions.get(profile.get("overlay_title_position"), positions["bottom_right"])
    font_size = max(16, min(96, int(profile.get("overlay_title_font_size", 36))))
    def safe_color(value, fallback):
        value = str(value or fallback).lower()
        if len(value) == 7 and value.startswith("#") and all(char in "0123456789abcdef" for char in value[1:]):
            return value
        return fallback
    font_color = safe_color(profile.get("overlay_title_color"), "#ffffff")
    background_color = safe_color(profile.get("overlay_title_background_color"), "#000000")
    background_enabled = bool(profile.get("overlay_title_background_enabled", 1))
    background_opacity = max(0, min(100, int(profile.get("overlay_title_background_opacity", 65)))) / 100
    box = (f"box=1:boxcolor={background_color}@{background_opacity:.2f}:boxborderw=12" if background_enabled else "box=0")
    return f"drawtext=textfile='{path}':expansion=none:fontcolor={font_color}:fontsize={font_size}:x={x}:y={y}:{box}"


def _aac_layout_options(source, profile):
    """Specify a standard layout only when the source has a channel count but no layout."""
    if profile.get("audio_codec", "aac") != "aac":
        return []
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=index,channels,channel_layout", "-of", "json", str(source)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        streams = json.loads(result.stdout).get("streams", [])
        selected = profile.get("_selected_audio_streams")
        if isinstance(selected, list):
            by_index = {int(stream["index"]): stream for stream in streams}
            indexes = list(dict.fromkeys(int(index) for index in selected))
            streams = [by_index[index] for index in indexes if index in by_index]
        layouts = {1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}
        options = []
        for output_index, stream in enumerate(streams):
            layout = str(stream.get("channel_layout") or "").strip().lower()
            channels = int(stream.get("channels") or 0)
            if layout in {"", "unknown", "unspecified"} and channels in layouts:
                options += [f"-ch_layout:a:{output_index}", layouts[channels]]
        return options
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return []


def _ffmpeg_command(source, output, profile):
    backend, encoder = _select_encoder(profile)
    width, height = int(profile["width"]), int(profile["height"])
    aspect = profile.get("aspect", "fit")
    if aspect == "crop":
        scale = f"scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2"
    else:
        scale = f"scale=w='min({width},iw)':h='min({height},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    filters = []
    if profile.get("deinterlace"):
        filters.append("yadif=mode=send_frame")
    if profile.get("fps") not in {None, "", "source"}:
        filters.append(f"fps={int(profile['fps'])}")
    filters.append(scale)
    if aspect == "crop":
        filters.append(f"crop={width}:{height}")
    if backend in {"intel", "amd"}:
        filters.append("format=nv12")
    else:
        filters.append("format=yuv420p")

    logo = str(profile.get("logo_path") or "")
    title_filter = _title_overlay_filter(profile, output)
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if backend == "intel":
        command += ["-init_hw_device", "qsv=hw:/dev/dri/renderD128", "-filter_hw_device", "hw"]
    elif backend == "amd":
        command += ["-vaapi_device", "/dev/dri/renderD128"]
    command += ["-i", str(source)]
    audio_maps = _selected_stream_maps(profile, "_selected_audio_streams", "a?")
    if logo:
        logo_path = Path(logo)
        if not logo_path.is_file():
            raise FileNotFoundError("Profildeki kanal logosu bu transcode işi için bulunamadı.")
        command += ["-i", str(logo_path)]
        position = profile.get("logo_position", "top_left")
        margin = int(profile.get("logo_margin", 24))
        x = {"top_left": str(margin), "bottom_left": str(margin), "top_right": "W-w-" + str(margin),
             "bottom_right": "W-w-" + str(margin), "center": "(W-w)/2"}.get(position, str(margin))
        y = {"top_left": str(margin), "top_right": str(margin), "bottom_left": "H-h-" + str(margin),
             "bottom_right": "H-h-" + str(margin), "center": "(H-h)/2"}.get(position, str(margin))
        logo_scale = _logo_scale(profile)
        opacity = max(10, min(100, int(profile.get("logo_opacity", 85)))) / 100
        base_filter = ",".join(filters)
        filter_complex = (
            f"[0:v]{base_filter}[base];"
            f"[1:v]format=rgba,colorchannelmixer=aa={opacity:.2f}[logo0];"
            f"[logo0][base]scale2ref=w={logo_scale[0]}:h={logo_scale[1]}[logo][base2];"
            f"[base2][logo]overlay=x={x}:y={y}:eof_action=repeat:repeatlast=1:shortest=0"
        )
        if title_filter:
            filter_complex += "," + title_filter
        if backend == "amd":
            filter_complex += ",format=nv12,hwupload"
        else:
            filter_complex += ",format=nv12" if backend == "intel" else ",format=yuv420p"
        filter_complex += "[vout]"
        command += ["-filter_complex", filter_complex, "-map", "[vout]", *audio_maps]
    else:
        if title_filter:
            filters.append(title_filter)
        command += ["-map", "0:v:0", *audio_maps, "-vf", ",".join(filters)]

    command += ["-c:v", encoder]
    speed = profile.get("speed", "balanced")
    quality = max(0, min(51, int(profile.get("quality", 23))))
    preset = {"fast": "fast", "balanced": "medium", "quality": "slow"}[speed]
    if backend == "nvidia":
        hw_preset = {"fast": "p2", "balanced": "p4", "quality": "p7"}[speed]
        command += ["-preset", hw_preset, "-rc", "vbr", "-cq", str(quality)]
        if int(profile.get("video_kbps", 0)):
            command += ["-b:v", f"{int(profile['video_kbps'])}k"]
        else:
            command += ["-b:v", "0"]
    elif backend == "intel":
        command += ["-preset", {"fast": "faster", "balanced": "medium", "quality": "slower"}[speed]]
        if int(profile.get("video_kbps", 0)):
            command += ["-b:v", f"{int(profile['video_kbps'])}k"]
        else:
            command += ["-global_quality", str(quality)]
    elif backend == "amd":
        if int(profile.get("video_kbps", 0)):
            command += ["-b:v", f"{int(profile['video_kbps'])}k"]
        else:
            command += ["-qp", str(quality)]
    else:
        command += ["-preset", {"fast": "veryfast", "balanced": "medium", "quality": "slow"}[speed]]
        if int(profile.get("video_kbps", 0)):
            command += ["-b:v", f"{int(profile['video_kbps'])}k"]
        else:
            command += ["-crf", str(quality)]

    audio_codec = profile.get("audio_codec", "aac")
    if audio_codec == "copy":
        command += ["-c:a", "copy"]
    else:
        command += ["-c:a", audio_codec, "-b:a", f"{int(profile.get('audio_kbps', 160))}k"]
        command += _aac_layout_options(source, profile)
    selected_subtitles = profile.get("_selected_subtitle_streams")
    if isinstance(selected_subtitles, list):
        subtitle_maps = _selected_stream_maps(profile, "_selected_subtitle_streams", "s?")
        if subtitle_maps:
            command += [*subtitle_maps, "-c:s", "copy"]
        else:
            command += ["-sn"]
    elif profile.get("subtitle_mode") == "copy":
        command += ["-map", "0:s?", "-c:s", "copy"]
    else:
        command += ["-sn"]
    if profile.get("container") == "mp4":
        command += ["-movflags", "+faststart"]
    container = profile.get("container", "mp4")
    muxer = {"mkv": "matroska"}.get(container, container)
    command += ["-progress", "pipe:1", "-nostats", "-stats_period", "1",
                "-f", muxer, str(output)]
    return command


def _ffmpeg_hls_command(source, output, profile, segment_pattern, progress_path):
    profile = dict(profile)
    profile.update(video_codec="h264", audio_codec="aac", container="mp4", speed="fast")
    command = _ffmpeg_command(source, output, profile)
    progress_index = command.index("-progress")
    command = command[:progress_index]
    if "-movflags" in command:
        index = command.index("-movflags")
        del command[index:index + 2]
    command[1:1] = ["-filter_threads", "1", "-filter_complex_threads", "2"]
    command += ["-force_key_frames", "expr:gte(t,n_forced*2)", "-f", "hls",
                "-hls_time", "6", "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_flags", "independent_segments+temp_file",
                "-hls_segment_filename", str(segment_pattern), "-progress", str(progress_path),
                "-nostats", "-stats_period", "1", str(output)]
    return command


def _source_size(relative_path):
    try:
        _root, source = _media_paths(relative_path)
        return source.stat().st_size if source.is_file() else None
    except (OSError, ValueError):
        return None


def _metric_number(value, maximum):
    try:
        number = float(str(value).strip().rstrip("x"))
        return number if math.isfinite(number) and 0 <= number <= maximum else None
    except (TypeError, ValueError):
        return None


def _ffmpeg_metrics(values, duration):
    speed = _metric_number(values.get("speed"), 10000)
    elapsed = _metric_number(values.get("out_time_ms"), 10**16)
    eta = max(0, (float(duration) - elapsed / 1_000_000) / speed) if duration and elapsed is not None and speed else None
    encoder = str(values.get("encoder") or "")[:64]
    if not all(c.isalnum() or c in "_-" for c in encoder):
        encoder = ""
    return {"encoder": encoder, "fps": _metric_number(values.get("fps"), 100000),
            "speed": speed, "eta_seconds": round(eta) if eta is not None else None,
            "current_size": _metric_number(values.get("total_size"), 10**16)}


def _update_progress(db, job_id, progress, metrics=None):
    if metrics is None:
        db.execute("""UPDATE transcode_job SET progress=?, updated_at=CURRENT_TIMESTAMP
                      WHERE id=? AND status='processing'""", (max(0.0, min(99.0, float(progress))), job_id))
    else:
        db.execute("""UPDATE transcode_job SET progress=?, telemetry_json=?, updated_at=CURRENT_TIMESTAMP
                      WHERE id=? AND status='processing'""",
                   (max(0.0, min(99.0, float(progress))), json.dumps(metrics), job_id))
    db.commit()

def _video_coverage(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,duration,nb_frames,start_time", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    streams = json.loads(result.stdout).get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    def duration(stream):
        try:
            return float(stream.get("duration") or 0)
        except (ValueError, TypeError):
            return 0
    return {"video": duration(video), "audio": duration(audio), "frames": video.get("nb_frames")}


def _short_video_message(coverage):
    video, audio = coverage["video"], coverage["audio"]
    if audio > 10 and video > 0 and audio - video > 10 and video < audio * 0.9:
        return ("Video süresi " + format(video, ".1f") + " sn, ses süresi " +
                format(audio, ".1f") + " sn. Video izi erken bitiyor.")
    return ""


def _validate_video_length(source, output):
    original = _video_coverage(source)["video"]
    coverage = _video_coverage(output)
    if original > 10 and coverage["video"] < original - max(5, original * 0.02):
        raise ValueError("Dönüştürülen videonun görüntü süresi kaynaktan kısa.")
    problem = _short_video_message(coverage)
    if problem:
        raise ValueError(problem)


def _finalize_repaired_output(db, job, root, target, staged_output, technical):
    # Keep both the original source and the previous output available for recovery.
    backup_dir = root / "_transcoded" / "originals"
    backup_dir.mkdir(parents=True, exist_ok=True)
    previous = backup_dir / (str(job["id"]) + "_previous_" + secure_filename(target.name) + ".original")
    if previous.exists():
        raise ValueError("Önceki çıktı yedeği zaten mevcut.")
    moved, installed = False, False
    try:
        if target.exists():
            target.replace(previous)
            moved = True
        staged_output.replace(target)
        installed = True
        stat = target.stat()
        db.execute("""UPDATE movie SET file_size=?, file_mtime_ns=?, duration_seconds=?,
                      width=?, height=?, container=?, present=1, metadata_error='',
                      scanned_at=CURRENT_TIMESTAMP WHERE id=?""",
                   (stat.st_size, stat.st_mtime_ns, technical["duration_seconds"],
                    technical["width"], technical["height"], target.suffix.lstrip(".").lower(), job["movie_id"]))
        db.execute("""UPDATE series_episode SET file_size=?, duration_seconds=?, width=?, container=?
                      WHERE relative_path=?""",
                   (stat.st_size, technical["duration_seconds"], technical["width"],
                    target.suffix.lstrip(".").lower(), job["output_path"]))
        db.execute("""UPDATE transcode_job SET status='completed', progress=100, output_size=?,
                      error='', error_report='', completed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
                      WHERE id=? AND status='processing'""", (stat.st_size, job["id"]))
        db.execute("""UPDATE vod_live_channel SET stream_revision=stream_revision+1, last_error=''
                      WHERE id IN (SELECT channel_id FROM vod_live_channel_item WHERE movie_id=?)""",
                   (job["movie_id"],))
        db.commit()
    except Exception:
        db.rollback()
        if installed:
            target.unlink(missing_ok=True)
        if moved:
            previous.replace(target)
        raise


def _finalize_output(app, job_id, staged_output, worker_server_id=None):
    with app.app_context():
        db = get_db()
        job = db.execute(
            """SELECT * FROM transcode_job WHERE id=? AND status='processing'
               AND (worker_server_id IS ? OR worker_server_id=?)""",
            (job_id, worker_server_id, worker_server_id),
        ).fetchone()
        if not job:
            raise RuntimeError("Dönüştürme işi artık etkin değil.")
        root, source = _media_paths(job["source_path"])
        target = (root / job["output_path"]).resolve()
        if not target.is_relative_to(root):
            raise ValueError("Çıktı yolu medya kök klasörünün dışına çıkamaz.")
        if not source.is_file() or not staged_output.is_file():
            raise FileNotFoundError("Kaynak veya dönüştürülmüş dosya bulunamadı.")
        target.parent.mkdir(parents=True, exist_ok=True)
        profile_snapshot = _job_profile(job)
        replace_original = bool(profile_snapshot.get("replace_original"))
        if replace_original:
            if target != source:
                raise ValueError("Orijinal değiştirme için çıktı yolu kaynakla eşleşmiyor.")
            stat = source.stat()
            if profile_snapshot.get("source_signature") != [stat.st_size, stat.st_mtime_ns]:
                raise ValueError("Kaynak video kuyruğa eklenmesinden sonra değişmiş. İş yeniden oluşturulmalı.")
            backup = source.with_name(f".selo-backup-{job_id}-{secrets.token_hex(8)}.bak")
        else:
            backup_dir = root / "_transcoded" / "originals"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / f"{job_id}_{secure_filename(source.name)}.original"
            if backup.exists():
                backup = backup_dir / f"{job_id}_{int(time.time())}_{secure_filename(source.name)}.original"
        technical = {"duration_seconds": None, "width": None, "height": None}
        try:
            probed = _probe_file(staged_output)
            technical = {
                "duration_seconds": probed[0],
                "width": probed[1],
                "height": probed[2],
            }
        except Exception:
            pass
        if replace_original and (not technical["width"] or not technical["height"] or not technical["duration_seconds"]):
            raise ValueError("Dönüştürülen videonun teknik bilgileri doğrulanamadı.")
        _validate_video_length(source, staged_output)
        try:
            repair = bool(json.loads(job["profile_json"] or "{}").get("_repair_of_job"))
        except (TypeError, ValueError):
            repair = False
        if repair:
            _finalize_repaired_output(db, job, root, target, staged_output, technical)
            return
        source.replace(backup)
        try:
            staged_output.replace(target)
            stat = target.stat()
            relative = target.relative_to(root).as_posix()
            try:
                db.execute(
                    """UPDATE movie SET relative_path=?, file_size=?, file_mtime_ns=?,
                       duration_seconds=?, width=?, height=?, container=?,
                       present=1, metadata_error='', scanned_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (relative, stat.st_size, stat.st_mtime_ns,
                     technical["duration_seconds"], technical["width"], technical["height"],
                     target.suffix.lstrip(".").lower(), job["movie_id"]),
                )
                db.execute(
                    """UPDATE series_episode SET relative_path=?, file_size=?,
                       duration_seconds=?, width=?, container=?
                       WHERE relative_path=?""",
                    (relative, stat.st_size, technical["duration_seconds"], technical["width"],
                     target.suffix.lstrip(".").lower(), job["source_path"]),
                )
                db.execute(
                    """UPDATE transcode_job SET status='completed', progress=100,
                       output_size=?, comparison_source_path=?, error='', error_report='', completed_at=CURRENT_TIMESTAMP,
                       updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND status='processing'""",
                    (stat.st_size, None if replace_original else backup.relative_to(root).as_posix(), job_id),
                )
                try:
                    profile_snapshot = json.loads(job["profile_json"] or "{}")
                except (TypeError, ValueError):
                    profile_snapshot = {}
                try:
                    profile_id = int(profile_snapshot.get("profile_id") or 0)
                except (TypeError, ValueError):
                    profile_id = 0
                db.execute("DELETE FROM vod_channel_category_video WHERE movie_id=?", (job["movie_id"],))
                if profile_id:
                    category = db.execute(
                        "SELECT id FROM vod_channel_category WHERE transcode_profile_id=?",
                        (profile_id,),
                    ).fetchone()
                    if category:
                        db.execute(
                            "INSERT OR IGNORE INTO vod_channel_category_video(category_id,movie_id) VALUES(?,?)",
                            (category["id"], job["movie_id"]),
                        )
                db.commit()
            except Exception:
                db.rollback()
                target.unlink(missing_ok=True)
                backup.replace(source)
                raise
        except Exception:
            if backup.exists() and not source.exists():
                backup.replace(source)
            raise
        if replace_original:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                current_app.logger.warning("Geçici transcode yedeği silinemedi: %s", backup)


@bp.get("")
@login_required
def index():
    db = get_db()
    movie_categories = [dict(row) for row in db.execute(
        """SELECT DISTINCT c.id, c.name FROM movie_category c
           JOIN movie m ON m.category_id=c.id AND m.present=1
           WHERE NOT EXISTS (SELECT 1 FROM series_episode ep WHERE ep.relative_path=m.relative_path)
           ORDER BY c.name COLLATE NOCASE"""
    ).fetchall()]
    series_categories = [dict(row) for row in db.execute(
        """SELECT c.id, c.name FROM series_category c
           WHERE EXISTS (SELECT 1 FROM tv_series s WHERE s.category_id=c.id)
           ORDER BY c.name COLLATE NOCASE"""
    ).fetchall()]
    profiles = {}
    for row in db.execute("SELECT id, name, settings_json, logo_path FROM transcode_profile ORDER BY name COLLATE NOCASE").fetchall():
        try:
            settings = json.loads(row["settings_json"] or "{}")
        except (TypeError, ValueError):
            settings = {}
        profiles[f"profile:{row['id']}"] = {
            "label": row["name"],
            "acceleration": settings.get("acceleration", "auto"),
            "min_agent_version": _required_agent_version({**settings, "logo_path": row["logo_path"]}),
            "container": settings.get("container", "mp4"),
            "target_size_percent": settings.get("target_size_percent", 0),
            "target_size_gb": settings.get("target_size_gb", 0),
            "video_kbps": settings.get("video_kbps", 0),
            "audio_kbps": settings.get("audio_kbps", 160),
        }
    all_balance_servers = _compatible_servers(db, "auto", 2)
    outdated_server_options = [
        server for server in all_balance_servers
        if int(server.get("last_version") or 0) < 9
    ]
    server_options = _visible_servers(db)
    all_jobs = _load_jobs(db, limit=500)
    draft_queue = list(reversed([item for item in all_jobs if item["status"] == "draft"]))
    jobs = [item for item in all_jobs if item["status"] != "draft"][:40]
    return render_template(
        "transcodes.html", movie_categories=movie_categories, series_categories=series_categories,
        profiles=profiles, draft_queue=draft_queue, jobs=jobs, overlay_positions=OVERLAY_POSITIONS,
        server_options=server_options, outdated_server_options=outdated_server_options,
    )


@bp.get("/api/media-streams/<int:movie_id>")
@login_required
def media_streams(movie_id):
    row = get_db().execute(
        "SELECT relative_path FROM movie WHERE id=? AND present=1", (movie_id,)
    ).fetchone()
    if not row:
        return jsonify(error="Video bulunamadı."), 404
    try:
        _root, source = _media_paths(row["relative_path"])
        if not source.is_file() or source.suffix.lower() not in VIDEO_EXTENSIONS:
            return jsonify(error="Video dosyası açılamıyor."), 404
        tracks = _probe_stream_tracks(source)
    except subprocess.TimeoutExpired:
        return jsonify(error="Ses ve altyazı taraması zaman aşımına uğradı."), 504
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        return jsonify(error=str(error) or "Video kanalları okunamadı."), 400
    return jsonify(streams=tracks)


@bp.get("/api/media-options")
@login_required
def media_options():
    kind = request.args.get("kind", "")
    try:
        category_id = int(request.args.get("category_id", ""))
    except (TypeError, ValueError):
        return jsonify(error="Kategori seçin."), 400
    profile_id = None
    selected_profile = request.args.get("preset", "").strip()
    replace_original = request.args.get("replace_original") == "yes"
    if not replace_original and selected_profile.startswith("profile:"):
        try:
            profile_id = int(selected_profile.split(":", 1)[1])
        except ValueError:
            return jsonify(error="Transcode profili geçersiz."), 400
        if not get_db().execute(
            "SELECT 1 FROM transcode_profile WHERE id=?", (profile_id,)
        ).fetchone():
            return jsonify(error="Transcode profili bulunamadı."), 404

    db = get_db()
    hidden_count = 0
    if kind == "movie":
        query = """SELECT m.id, m.title, m.width, m.height, m.file_size, m.duration_seconds, m.relative_path
                   FROM movie m
                   WHERE m.present=1 AND m.category_id=?
                     AND NOT EXISTS (SELECT 1 FROM series_episode ep WHERE ep.relative_path=m.relative_path)"""
        params = [category_id]
        if profile_id:
            query += """ AND NOT EXISTS (
                SELECT 1 FROM vod_channel_category_video v
                JOIN vod_channel_category c ON c.id=v.category_id
                WHERE v.movie_id=m.id AND c.transcode_profile_id=?
            )"""
            params.append(profile_id)
            hidden_count = db.execute(
                """SELECT COUNT(*) FROM movie m
                   WHERE m.present=1 AND m.category_id=?
                     AND NOT EXISTS (SELECT 1 FROM series_episode ep WHERE ep.relative_path=m.relative_path)
                     AND EXISTS (
                         SELECT 1 FROM vod_channel_category_video v
                         JOIN vod_channel_category c ON c.id=v.category_id
                         WHERE v.movie_id=m.id AND c.transcode_profile_id=?
                     )""",
                (category_id, profile_id),
            ).fetchone()[0]
        rows = db.execute(query + " ORDER BY m.title COLLATE NOCASE LIMIT 2000", params).fetchall()
        items = [dict(row) for row in rows]
    elif kind == "series":
        query = """SELECT m.id, m.title, m.width, m.height, m.file_size, m.relative_path,
                          COALESCE(m.duration_seconds, ep.duration_seconds) AS duration_seconds,
                          ts.name AS series_name, ss.season_number, ep.episode_number, ep.name AS episode_name
                   FROM movie m
                   JOIN series_episode ep ON ep.relative_path=m.relative_path
                   JOIN tv_series ts ON ts.id=ep.series_id
                   JOIN series_season ss ON ss.id=ep.season_id
                   WHERE m.present=1 AND ts.category_id=?"""
        params = [category_id]
        if profile_id:
            query += """ AND NOT EXISTS (
                SELECT 1 FROM vod_channel_category_video v
                JOIN vod_channel_category c ON c.id=v.category_id
                WHERE v.movie_id=m.id AND c.transcode_profile_id=?
            )"""
            params.append(profile_id)
            hidden_count = db.execute(
                """SELECT COUNT(*) FROM movie m
                   JOIN series_episode ep ON ep.relative_path=m.relative_path
                   JOIN tv_series ts ON ts.id=ep.series_id
                   WHERE m.present=1 AND ts.category_id=?
                     AND EXISTS (
                         SELECT 1 FROM vod_channel_category_video v
                         JOIN vod_channel_category c ON c.id=v.category_id
                         WHERE v.movie_id=m.id AND c.transcode_profile_id=?
                     )""",
                (category_id, profile_id),
            ).fetchone()[0]
        rows = db.execute(
            query + " ORDER BY ts.name COLLATE NOCASE, ss.season_number, ep.episode_number LIMIT 3000",
            params,
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["label"] = f"{item['series_name']} · S{int(item['season_number'] or 0):02d}E{int(item['episode_number'] or 0):02d} · {item['episode_name'] or item['title']}"
            items.append(item)
    else:
        return jsonify(error="İçerik türü geçersiz."), 400
    for item in items:
        source_path = item.pop("relative_path", "")
        item["container"] = Path(source_path).suffix.lower().lstrip(".")
    return jsonify(items=items, profile_hidden_count=hidden_count)

@bp.post("/jobs/draft")
@login_required
def create_draft():
    db = get_db()
    try:
        movie_id = int(request.form.get("movie_id", ""))
        category_id = int(request.form.get("category_id", ""))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Kategori ve video seçin."), 400
    kind = request.form.get("kind", "")
    preset = request.form.get("preset", "")
    title_position = request.form.get("overlay_position", "bottom_right")
    if title_position not in OVERLAY_POSITIONS:
        return jsonify(ok=False, error="Yazı konumu geçersiz."), 400
    title_enabled = request.form.get("overlay_title_enabled") == "yes"
    custom_title = " ".join(request.form.get("overlay_title_text", "").split())[:240]
    try:
        profile = _snapshot_for_preset(db, preset)
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    if kind == "movie":
        media = db.execute(
            """SELECT m.id, m.title, m.relative_path, m.duration_seconds
               FROM movie m WHERE m.id=? AND m.category_id=? AND m.present=1
                 AND NOT EXISTS (SELECT 1 FROM series_episode ep WHERE ep.relative_path=m.relative_path)""",
            (movie_id, category_id),
        ).fetchone()
        display_title = media["title"] if media else ""
    elif kind == "series":
        media = db.execute(
            """SELECT m.id, m.title, m.relative_path,
                      COALESCE(m.duration_seconds, ep.duration_seconds) AS duration_seconds,
                      ts.name AS series_name, ss.season_number, ep.episode_number, ep.name AS episode_name
               FROM movie m JOIN series_episode ep ON ep.relative_path=m.relative_path
               JOIN tv_series ts ON ts.id=ep.series_id JOIN series_season ss ON ss.id=ep.season_id
               WHERE m.id=? AND ts.category_id=? AND m.present=1""", (movie_id, category_id),
        ).fetchone()
        display_title = (f"{media['series_name']} · S{int(media['season_number'] or 0):02d}E{int(media['episode_number'] or 0):02d} · {media['episode_name'] or media['title']}" if media else "")
    else:
        return jsonify(ok=False, error="İçerik türü geçersiz."), 400
    if not media:
        return jsonify(ok=False, error="Seçilen video bu kategoride bulunamadı."), 404
    duplicate = db.execute(
        "SELECT id FROM transcode_job WHERE movie_id=? AND status IN ('draft','queued','processing')",
        (movie_id,),
    ).fetchone()
    if duplicate:
        return jsonify(ok=False, error="Bu video zaten taslakta veya transcode kuyruğunda."), 409
    try:
        root, source = _media_paths(media["relative_path"])
        if not source.is_file() or source.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("Kaynak video açılamıyor veya biçimi desteklenmiyor.")
        if shutil.disk_usage(root).free < 1024 * 1024 * 1024:
            raise ValueError("Çıktı için ana sunucuda en az 1 GiB boş alan gerekli.")
    except (OSError, ValueError) as error:
        return jsonify(ok=False, error=str(error)), 400
    replace_original = request.form.get("replace_original") == "yes"
    if replace_original:
        if source.suffix.lower() not in {".mp4", ".mkv"}:
            return jsonify(ok=False, error="Orijinali değiştirmek için kaynak MP4 veya MKV olmalı."), 400
        try:
            source_stat = source.stat()
        except OSError as error:
            return jsonify(ok=False, error=str(error)), 400
        profile["container"] = source.suffix.lower().lstrip(".")
        profile["replace_original"] = True
        profile["source_signature"] = [source_stat.st_size, source_stat.st_mtime_ns]
    try:
        track_selection = json.loads(request.form.get("stream_selection") or "{}")
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Ses ve altyazı seçimi okunamadı."), 400
    if not isinstance(track_selection, dict):
        return jsonify(ok=False, error="Ses ve altyazı seçimi geçersiz."), 400
    try:
        available_tracks = _probe_stream_tracks(source)
    except subprocess.TimeoutExpired:
        return jsonify(ok=False, error="Ses ve altyazı taraması zaman aşımına uğradı."), 504
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        return jsonify(ok=False, error=str(error) or "Video kanalları okunamadı."), 400
    by_kind = {
        "audio": {track["index"] for track in available_tracks if track["kind"] == "audio"},
        "subtitle": {track["index"] for track in available_tracks if track["kind"] == "subtitle"},
    }
    selected = {}
    for field, kind in (("audio", "audio"), ("subtitle", "subtitle")):
        values = track_selection.get(field)
        if values is None:
            values = [index for index in by_kind[kind]
                      if kind == "audio" or profile.get("subtitle_mode") == "copy"]
        if not isinstance(values, list):
            return jsonify(ok=False, error="Ses veya altyazı seçimi geçersiz."), 400
        try:
            indices = list(dict.fromkeys(int(value) for value in values))
        except (TypeError, ValueError):
            return jsonify(ok=False, error="Ses veya altyazı numarası geçersiz."), 400
        if any(index not in by_kind[kind] for index in indices):
            return jsonify(ok=False, error="Seçilen ses veya altyazı kanalı bu videoda yok."), 400
        selected[kind] = indices
    if selected["subtitle"] and profile.get("container", "mp4") != "mkv":
        return jsonify(ok=False, error="Seçilen altyazıları korumak için MKV profili seçin."), 400
    try:
        duration = _target_duration(profile, media["duration_seconds"], source)
        _apply_target_size(profile, duration, len(selected["audio"]), source)
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    profile["_selected_audio_streams"] = selected["audio"]
    profile["_selected_subtitle_streams"] = selected["subtitle"]
    profile["_selected_audio_labels"] = [
        track["label"] for track in available_tracks
        if track["kind"] == "audio" and track["index"] in selected["audio"]
    ]
    profile["_selected_subtitle_labels"] = [
        track["label"] for track in available_tracks
        if track["kind"] == "subtitle" and track["index"] in selected["subtitle"]
    ]
    profile["overlay_title_enabled"] = title_enabled
    profile["overlay_title_text"] = (custom_title or display_title) if title_enabled else ""
    profile["overlay_title_position"] = title_position
    requested_server = request.form.get("server_choice", "").strip()
    if not requested_server or requested_server == "auto":
        return jsonify(ok=False, error="Lütfen dönüştürme sunucusunu manuel seçin."), 400
    try:
        server_choice, server_id = _select_server(db, requested_server, profile)
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    profile["server_choice"] = server_choice
    if server_id and profile.get("acceleration", "auto") == "auto":
        server = next((item for item in _compatible_servers(db, "auto", _required_agent_version(profile))
                       if item["id"] == server_id), None)
        if server and server["gpu_status"] == "ready" and server["gpu_vendor"]:
            profile["acceleration"] = server["gpu_vendor"]
    profile["content_kind"] = kind
    profile["category_id"] = category_id
    cursor = db.execute(
        """INSERT INTO transcode_job
           (movie_id, source_path, preset, status, duration_seconds, worker_server_id, profile_json)
           VALUES (?, ?, ?, 'draft', ?, ?, ?)""",
        (media["id"], media["relative_path"], preset, duration, server_id,
         json.dumps(profile, ensure_ascii=False)),
    )
    job_id = cursor.lastrowid
    extension = profile.get("container", "mp4")
    output_name = f"{job_id}_{secure_filename(Path(media['relative_path']).stem)}_{preset.replace(':', '-')}.{extension}"
    output_path = media["relative_path"] if replace_original else (Path("_transcoded") / output_name).as_posix()
    db.execute("UPDATE transcode_job SET output_path=? WHERE id=?", (output_path, job_id))
    db.commit()
    return jsonify(ok=True, draft={
        "id": job_id, "movie_id": media["id"], "title": display_title,
        "profile": profile.get("name") or PROFILES.get(preset, {}).get("label", preset),
        "replace_original": replace_original,
        "audio_tracks": profile["_selected_audio_labels"],
        "subtitle_tracks": profile["_selected_subtitle_labels"],
        "preview_url": url_for("transcodes.media_preview", movie_id=media["id"]),
        "overlay_title_enabled": title_enabled, "overlay_position": title_position,
        "overlay_title_text": profile["overlay_title_text"],
        "logo_url": url_for("transcodes.profile_logo", profile_id=profile["profile_id"]) if profile.get("profile_id") and profile.get("logo_path") else "",
        "logo_position": profile.get("logo_position", "top_left"),
        "logo_width": profile.get("logo_width", 18), "logo_width_px": profile.get("logo_width_px"),
        "logo_height_px": profile.get("logo_height_px"), "output_height": profile.get("height", 1080),
        "logo_opacity": profile.get("logo_opacity", 85),
        "logo_margin": profile.get("logo_margin", 24), "output_width": profile.get("width", 1920),
        "title_font_size": profile.get("overlay_title_font_size", 36),
        "title_color": profile.get("overlay_title_color", "#ffffff"),
        "title_background_enabled": bool(profile.get("overlay_title_background_enabled", 1)),
        "title_background_color": profile.get("overlay_title_background_color", "#000000"),
        "title_background_opacity": profile.get("overlay_title_background_opacity", 65),
        "server_choice": server_choice,
        "server": ("Ana sunucu" if server_choice == "main" else
                   next((item["name"] for item in _compatible_servers(db, profile.get("acceleration", "auto"), _required_agent_version(profile)) if item["id"] == server_id), "Otomatik seçim") if server_id else "Ana sunucu"),
    })


@bp.post("/jobs/drafts/<int:job_id>/remove")
@login_required
def remove_draft(job_id):
    db = get_db()
    changed = db.execute(
        """UPDATE transcode_job SET status='cancelled', cancel_requested=1,
           error='Taslak kuyruktan kaldırıldı.', updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND status='draft'""", (job_id,),
    ).rowcount
    db.commit()
    if not changed:
        return jsonify(ok=False, error="Taslak bulunamadı veya artık değiştirilemiyor."), 404
    return jsonify(ok=True)


@bp.post("/jobs/approve")
@login_required
def approve_queue():
    return _approve_drafts()


@bp.post("/jobs/drafts/<int:job_id>/approve")
@login_required
def approve_draft(job_id):
    return _approve_drafts(job_id)


def _approve_drafts(job_id=None):
    db = get_db()
    query = "SELECT id, preset, profile_json FROM transcode_job WHERE status='draft'"
    params = ()
    if job_id is not None:
        query += " AND id=?"
        params = (job_id,)
    drafts = db.execute(query + " ORDER BY id", params).fetchall()
    if not drafts:
        return jsonify(ok=False, error="Onaylanacak taslak bulunamadı."), 400
    assignments = []
    for row in drafts:
        try:
            profile = json.loads(row["profile_json"] or "{}")
        except (TypeError, ValueError):
            profile = {}
        try:
            _choice, server_id = _select_server(db, profile.get("server_choice", "auto"), profile)
        except ValueError as error:
            return jsonify(ok=False, error=f"{profile.get('name', row['preset'])}: {error}"), 400
        assignments.append((server_id, row["id"]))
    count = 0
    for server_id, selected_id in assignments:
        count += db.execute("UPDATE transcode_job SET status='queued', worker_server_id=?, queue_position=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='draft'", (server_id, selected_id)).rowcount
    db.commit()
    if not count:
        return jsonify(ok=False, error="Taslak artık onay beklemiyor."), 409
    ensure_worker(current_app._get_current_object())
    return jsonify(ok=True, count=count)


@bp.get("/jobs/<int:job_id>/report")
@login_required
def job_report(job_id):
    row = get_db().execute(
        "SELECT id, preset, status, progress, error, error_report, created_at FROM transcode_job WHERE id=?",
        (job_id,),
    ).fetchone()
    if not row:
        return current_app.response_class("İş kaydı bulunamadı.", status=404, mimetype="text/plain")
    report = "\n".join((
        f"İş ID: {row['id']}", f"Profil: {row['preset']}", f"Durum: {row['status']}",
        f"İlerleme: %{row['progress'] or 0:.1f}", f"Eklendi: {row['created_at']}",
        f"Hata: {row['error'] or '-'}", "", row["error_report"] or "",
    ))
    return current_app.response_class(report, mimetype="text/plain")


def _comparison_files(job_id):
    job = get_db().execute("SELECT * FROM transcode_job WHERE id=?", (job_id,)).fetchone()
    if not job or job["status"] != "completed":
        raise ValueError("Tamamlanmış iş bulunamadı.")
    if _job_profile(job).get("replace_original"):
        raise ValueError("Orijinal dosya değiştirildiği için önceki sürüm saklanmadı.")
    root, output = _media_paths(job["output_path"])
    original_name = Path(job["source_path"]).name
    saved = job["comparison_source_path"]
    if saved:
        _, original = _media_paths(saved)
    else:
        original = (root / "_transcoded" / "originals" / f"{job_id}_{secure_filename(original_name)}.original").resolve()
    if not original.is_relative_to(root) or original == output or not original.is_file() or not output.is_file():
        raise ValueError("Karşılaştırma için kaynak veya çıktı dosyası bulunamadı.")
    if job["output_size"] and output.stat().st_size != job["output_size"]:
        raise ValueError("Çıktı dosyası bu işlemden sonra değişmiş.")
    return original, output, original_name


@bp.get("/jobs/<int:job_id>/comparison")
@login_required
def job_comparison(job_id):
    try:
        _comparison_files(job_id)
    except (ValueError, OSError) as error:
        return jsonify(available=False, reason=str(error))
    return jsonify(available=True,
                   original=url_for("transcodes.comparison_video", job_id=job_id, side="original"),
                   output=url_for("transcodes.comparison_video", job_id=job_id, side="output"))


@bp.get("/jobs/<int:job_id>/comparison/<string:side>")
@login_required
def comparison_video(job_id, side):
    if side not in {"original", "output"}:
        return jsonify(error="Geçersiz video seçimi."), 404
    try:
        original, output, original_name = _comparison_files(job_id)
        path = original if side == "original" else output
        name = original_name if side == "original" else output.name
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return send_file(path, mimetype=mime, conditional=True, as_attachment=False, download_name=name)
    except (ValueError, OSError) as error:
        return jsonify(error=str(error)), 404


@bp.get("/preview/<int:movie_id>")
@login_required
def media_preview(movie_id):
    row = get_db().execute("SELECT relative_path FROM movie WHERE id=? AND present=1", (movie_id,)).fetchone()
    if not row:
        return jsonify(error="Önizlenecek video bulunamadı."), 404
    try:
        _root, source = _media_paths(row["relative_path"])
        if not source.is_file() or source.suffix.lower() not in VIDEO_EXTENSIONS:
            return jsonify(error="Video dosyası açılamıyor."), 404
        return send_file(source, conditional=True, as_attachment=False)
    except (OSError, ValueError) as error:
        return jsonify(error=str(error)), 400


@bp.post("/jobs")
@login_required
def create_job():
    db = get_db()
    try:
        movie_id = int(request.form.get("movie_id", ""))
    except (TypeError, ValueError):
        flash("Dönüştürülecek video seçin.", "error")
        return redirect(url_for("transcodes.index"))
    preset = request.form.get("preset", "")
    try:
        profile = _snapshot_for_preset(db, preset)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("transcodes.index"))
    movie = db.execute(
        "SELECT id, title, relative_path, duration_seconds FROM movie WHERE id=? AND present=1",
        (movie_id,),
    ).fetchone()
    if not movie:
        flash("Video kütüphanede bulunamadı.", "error")
        return redirect(url_for("transcodes.index"))
    try:
        root, source = _media_paths(movie["relative_path"])
        if not source.is_file() or source.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("Kaynak video açılamıyor veya biçimi desteklenmiyor.")
        available = shutil.disk_usage(root).free
        if available < 1024 * 1024 * 1024:
            raise ValueError("Dönüştürme çıktısı için ana sunucuda en az 1 GiB boş alan gerekli.")
    except (OSError, ValueError) as error:
        flash(str(error), "error")
        return redirect(url_for("transcodes.index"))

    try:
        duration = _target_duration(profile, movie["duration_seconds"], source)
        if profile.get("target_size_gb") or profile.get("target_size_percent"):
            audio_count = sum(track["kind"] == "audio" for track in _probe_stream_tracks(source))
            _apply_target_size(profile, duration, audio_count, source)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        flash(str(error), "error")
        return redirect(url_for("transcodes.index"))
    min_agent_version = _required_agent_version(profile)
    server_id = _choose_server(db, profile.get("acceleration", "auto"), min_agent_version)
    if profile.get("acceleration") in {"nvidia", "intel", "amd"} and not server_id:
        flash("Bu profil için uyumlu GPU'ya ve güncel denge ajanına sahip çevrimiçi sunucu bulunamadı.", "error")
        return redirect(url_for("transcodes.index"))
    cursor = db.execute(
        """INSERT INTO transcode_job
           (movie_id, source_path, preset, status, duration_seconds, worker_server_id, profile_json)
           VALUES (?, ?, ?, 'queued', ?, ?, ?)""",
        (movie["id"], movie["relative_path"], preset, duration, server_id,
         json.dumps(profile, ensure_ascii=False)),
    )
    job_id = cursor.lastrowid
    extension = profile.get("container", "mp4")
    preset_slug = preset.replace(":", "-")
    output_name = f"{job_id}_{secure_filename(Path(movie['relative_path']).stem)}_{preset_slug}.{extension}"
    output_path = (Path("_transcoded") / output_name).as_posix()
    db.execute("UPDATE transcode_job SET output_path=? WHERE id=?", (output_path, job_id))
    db.commit()
    if server_id:
        flash("Dönüştürme işi çevrimiçi denge sunucusuna atandı.", "success")
    else:
        flash("Dönüştürme işi ana sunucu kuyruğuna eklendi.", "success")
        ensure_worker(current_app._get_current_object())
    return redirect(url_for("transcodes.index"))


@bp.post("/jobs/<int:job_id>/cancel")
@login_required
def cancel_job(job_id):
    db = get_db()
    row = db.execute("SELECT status FROM transcode_job WHERE id=?", (job_id,)).fetchone()
    if not row:
        flash("Dönüştürme işi bulunamadı.", "error")
    elif row["status"] in {"draft", "queued"}:
        db.execute(
            """UPDATE transcode_job SET status='cancelled', cancel_requested=1,
               error='Kullanıcı tarafından iptal edildi.', updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND status IN ('draft','queued')""",
            (job_id,),
        )
        db.commit()
        flash("İş kuyruktan kaldırıldı.", "info")
    elif row["status"] == "processing":
        db.execute(
            "UPDATE transcode_job SET cancel_requested=1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (job_id,),
        )
        db.commit()
        flash("İptal isteği gönderildi.", "info")
    return redirect(url_for("transcodes.index"))

@bp.get("/api/agent/transcodes/claim")
@csrf.exempt
def agent_claim():
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        """SELECT * FROM transcode_job
           WHERE status='queued' AND worker_server_id=?
             AND id=(SELECT id FROM transcode_job WHERE status='queued' ORDER BY queue_position IS NULL, queue_position, id LIMIT 1)
             AND NOT EXISTS (SELECT 1 FROM transcode_job WHERE status='processing')
           ORDER BY id LIMIT 1""",
        (server["id"],),
    ).fetchone()
    if not row:
        db.commit()
        return jsonify(job=None)
    source_size = _source_size(row["source_path"])
    changed = db.execute(
        """UPDATE transcode_job SET status='processing', attempts=attempts+1,
           source_size=COALESCE(source_size, ?), telemetry_json='{}',
           started_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND status='queued' AND worker_server_id=?
             AND NOT EXISTS (SELECT 1 FROM transcode_job WHERE status='processing')
             AND id=(SELECT id FROM transcode_job WHERE status='queued' ORDER BY queue_position IS NULL, queue_position, id LIMIT 1)""",
        (source_size, row["id"], server["id"]),
    ).rowcount
    db.commit()
    if not changed:
        return jsonify(job=None)
    result = dict(row)
    result["status"] = "processing"
    return jsonify(job=result)

@bp.get("/api/agent/transcodes/<int:job_id>/input")
@csrf.exempt
def agent_input(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT source_path FROM transcode_job
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(error="Dönüştürme işi bu ajana ait değil."), 404
    try:
        _root, source = _media_paths(row["source_path"])
        if not source.is_file():
            return jsonify(error="Kaynak video bulunamadı."), 404
        return send_file(source, conditional=True, as_attachment=False)
    except (OSError, ValueError) as error:
        return jsonify(error=str(error)[:300]), 400


@bp.get("/api/agent/transcodes/<int:job_id>/control")
@csrf.exempt
def agent_control(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT status, cancel_requested, pause_requested FROM transcode_job
           WHERE id=? AND worker_server_id=?""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(active=False, status="reassigned")
    return jsonify(
        active=row["status"] == "processing",
        status=row["status"],
        cancel_requested=bool(row["cancel_requested"]),
        pause_requested=bool(row["pause_requested"]),
    )


@bp.post("/api/agent/transcodes/<int:job_id>/progress")
@csrf.exempt
def agent_progress(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    payload = request.get_json(silent=True) or {}
    try:
        progress = max(0.0, min(99.0, float(payload.get("progress", 0))))
    except (TypeError, ValueError):
        return jsonify(error="İlerleme değeri geçersiz."), 400
    db = get_db()
    metrics = payload.get("metrics")
    if isinstance(metrics, dict):
        encoder = str(metrics.get("encoder") or "")[:64]
        if not all(c.isalnum() or c in "_-" for c in encoder):
            encoder = ""
        clean = {"encoder": encoder, "fps": _metric_number(metrics.get("fps"), 100000),
                 "speed": _metric_number(metrics.get("speed"), 10000),
                 "eta_seconds": _metric_number(metrics.get("eta_seconds"), 10**9),
                 "current_size": _metric_number(metrics.get("current_size"), 10**16)}
        changed = db.execute(
            """UPDATE transcode_job SET progress=?, telemetry_json=?, updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND worker_server_id=? AND status='processing'""",
            (progress, json.dumps(clean), job_id, server["id"]),
        ).rowcount
    else:
        changed = db.execute(
            """UPDATE transcode_job SET progress=?, updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND worker_server_id=? AND status='processing'""",
            (progress, job_id, server["id"]),
        ).rowcount
    db.commit()
    return (jsonify(ok=True) if changed else (jsonify(error="İş etkin değil."), 409))


@bp.post("/api/agent/transcodes/<int:job_id>/chunks")
@csrf.exempt
def agent_chunk(job_id):
    from .balance import _agent_from_request
    from .balance import MAX_CHUNK_BYTES
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT output_path FROM transcode_job
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(error="İş bu ajana ait değil."), 409
    if request.content_length is None or request.content_length > MAX_CHUNK_BYTES:
        return jsonify(error="Dosya parçası boyutu geçersiz."), 413
    try:
        offset = int(request.headers.get("X-Chunk-Offset", ""))
        total = int(request.headers.get("X-Chunk-Total", ""))
    except (TypeError, ValueError):
        return jsonify(error="Dosya aktarım bilgisi eksik."), 400
    if offset < 0 or total <= 0 or total > 100 * 1024**3 or offset >= total:
        return jsonify(error="Dosya aktarım bilgisi geçersiz."), 400
    data = request.get_data(cache=False)
    if not data or len(data) > MAX_CHUNK_BYTES or offset + len(data) > total:
        return jsonify(error="Dosya parçası geçersiz."), 400
    root, _source = _media_paths(row["output_path"])
    target_dir = (root / row["output_path"]).parent
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f".selo-transcode-{job_id}.part"
    if offset == 0:
        mode = "wb"
    else:
        try:
            current_size = target.stat().st_size
            if current_size >= offset + len(data):
                with target.open("rb") as existing:
                    existing.seek(offset)
                    if existing.read(len(data)) == data:
                        return jsonify(ok=True, received=offset + len(data), total=total)
                return jsonify(error="Tekrarlanan dosya parçası uyuşmuyor."), 409
            if current_size != offset:
                return jsonify(error="Dosya parçası sırası tutmuyor."), 409
        except OSError:
            return jsonify(error="Önceki dosya parçası bulunamadı."), 409
        mode = "ab"
    with target.open(mode) as output:
        output.write(data)
        output.flush()
    return jsonify(ok=True, received=offset + len(data), total=total)


@bp.post("/api/agent/transcodes/<int:job_id>/finish")
@csrf.exempt
def agent_finish(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    payload = request.get_json(silent=True) or {}
    try:
        size = int(payload.get("size", 0))
    except (TypeError, ValueError):
        return jsonify(error="Dosya boyutu geçersiz."), 400
    row = get_db().execute(
        """SELECT output_path, status, output_size FROM transcode_job
           WHERE id=? AND worker_server_id=? AND status IN ('processing','completed')""",
        (job_id, server["id"]),
    ).fetchone()
    if not row or size <= 0:
        return jsonify(error="İş veya dosya boyutu geçersiz."), 409
    if row["status"] == "completed":
        if row["output_size"] == size:
            return jsonify(ok=True, status="completed")
        return jsonify(error="Tamamlanan çıktı boyutu uyuşmuyor."), 409
    root, _source = _media_paths(row["output_path"])
    staged = (root / row["output_path"]).parent / f".selo-transcode-{job_id}.part"
    if not staged.is_file() or staged.stat().st_size != size:
        return jsonify(error="Aktarılan dosyanın boyutu uyuşmuyor."), 409
    try:
        _finalize_output(current_app._get_current_object(), job_id, staged, server["id"])
    except Exception as error:
        current_app.logger.exception("Transcode job %s finalization failed.", job_id)
        return jsonify(error=str(error)[:400]), 500
    return jsonify(ok=True, status="completed")




@bp.post("/api/agent/transcodes/<int:job_id>/cancelled")
@csrf.exempt
def agent_cancelled(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    db = get_db()
    changed = db.execute(
        """UPDATE transcode_job SET status='cancelled', cancel_requested=1,
           error='Kullanıcı tarafından iptal edildi.', updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (job_id, server["id"]),
    ).rowcount
    db.commit()
    return jsonify(ok=True) if changed else (jsonify(error="İş etkin değil."), 409)

@bp.post("/api/agent/transcodes/<int:job_id>/fail")
@csrf.exempt
def agent_fail(job_id):
    from .balance import _agent_from_request
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    payload = request.get_json(silent=True) or {}
    error = str(payload.get("error") or "Dönüştürme ajanında hata oluştu.")[:8000]
    db = get_db()
    changed = db.execute(
        """UPDATE transcode_job SET status='failed', progress=0,
           error='Denge sunucusunda dönüştürme başarısız oldu. Aynı sunucuda tekrar başlatabilirsiniz.',
           error_report=?, completed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND worker_server_id=? AND status='processing'""",
        (error, job_id, server["id"]),
    ).rowcount
    db.commit()
    if changed:
        from .error_center import safe_record
        safe_record(db, "transcodes", error, server["name"])
    return jsonify(ok=True, status="failed") if changed else (jsonify(error="İş etkin değil."), 409)


def _local_process(app, row):
    job_id = row["id"]
    db = get_db()
    root, source = _media_paths(row["source_path"])
    output = root / row["output_path"]
    output.parent.mkdir(parents=True, exist_ok=True)
    staged = output.parent / f".selo-transcode-{job_id}.work{output.suffix}"
    process = None
    try:
        profile = _job_profile(row)
        if profile.get("logo_path"):
            profile["logo_path"] = str((root / profile["logo_path"]).resolve())
        command = _ffmpeg_command(source, staged, profile)
        encoder = command[command.index("-c:v") + 1]
        db.execute("UPDATE transcode_job SET source_size=COALESCE(source_size, ?), telemetry_json='{}' WHERE id=?",
                   (source.stat().st_size, job_id))
        db.commit()
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        with _active_local_processes_lock:
            _active_local_processes[job_id] = process
        progress_value = None
        last_update = 0.0
        metrics = {"encoder": encoder}
        error_lines = deque(maxlen=64)
        for line in iter(process.stdout.readline, ""):
            key, separator, value = line.strip().partition("=")
            if line.strip() and not (separator and (
                key in {"frame", "fps", "bitrate", "total_size", "out_time_us", "out_time_ms",
                        "out_time", "dup_frames", "drop_frames", "speed", "progress"} or
                re.fullmatch(r"stream_\d+_\d+_q", key)
            )):
                error_lines.append(line.rstrip()[:500])
            if separator and key in {"fps", "speed", "out_time_ms", "total_size"}:
                metrics[key] = value
            if key == "out_time_ms" and row["duration_seconds"]:
                try:
                    progress_value = float(value) / 1_000_000 / row["duration_seconds"] * 100
                except ValueError:
                    pass
            if key == "progress" and progress_value is not None and time.monotonic() - last_update > 3:
                _update_progress(db, job_id, progress_value, _ffmpeg_metrics(metrics, row["duration_seconds"]))
                last_update = time.monotonic()
            control = db.execute(
                "SELECT cancel_requested FROM transcode_job WHERE id=?", (job_id,)
            ).fetchone()
            if not control or control["cancel_requested"]:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)
                db.execute(
                    """UPDATE transcode_job SET status='cancelled', error='Kullanıcı tarafından iptal edildi.',
                       updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (job_id,),
                )
                db.commit()
                staged.unlink(missing_ok=True)
                return
        exit_code = process.wait()
        if exit_code or not staged.is_file():
            details = "\n".join(error_lines)[-7000:]
            raise RuntimeError(f"FFmpeg yerel dönüştürme işlemini tamamlayamadı (çıkış kodu {exit_code}).\n" +
                               (details or "FFmpeg hata metni alınamadı."))
        _finalize_output(app, job_id, staged, None)
    except Exception as error:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        staged.unlink(missing_ok=True)
        db.execute(
            """UPDATE transcode_job SET status='failed', error=?, error_report=?,
               completed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (str(error)[:500], str(error)[:8000], job_id),
        )
        db.commit()
        from .error_center import safe_record
        safe_record(db, "transcodes", str(error), "Ana sunucu")
    finally:
        with _active_local_processes_lock:
            _active_local_processes.pop(job_id, None)
        Path(str(staged) + ".title.txt").unlink(missing_ok=True)


def _worker_loop(app):
    global _worker_running
    try:
        while True:
            claimed = None
            wait_for_next = False
            with app.app_context():
                db = get_db()
                active = db.execute(
                    "SELECT 1 FROM transcode_job WHERE status='processing' LIMIT 1"
                ).fetchone()
                if active:
                    wait_for_next = True
                else:
                    row = db.execute(
                        "SELECT * FROM transcode_job WHERE status='queued' ORDER BY queue_position IS NULL, queue_position, id LIMIT 1"
                    ).fetchone()
                    if not row:
                        return
                    if row["worker_server_id"] is not None:
                        wait_for_next = True
                    else:
                        changed = db.execute(
                            """UPDATE transcode_job SET status='processing', attempts=attempts+1,
                               started_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
                               WHERE id=? AND status='queued' AND worker_server_id IS NULL
                                 AND NOT EXISTS (SELECT 1 FROM transcode_job WHERE status='processing')
                                 AND id=(SELECT id FROM transcode_job WHERE status='queued' ORDER BY queue_position IS NULL, queue_position, id LIMIT 1)""",
                            (row["id"],),
                        ).rowcount
                        db.commit()
                        if changed:
                            claimed = row
                        else:
                            wait_for_next = True
            if claimed:
                _local_process(app, claimed)
            elif wait_for_next:
                time.sleep(1)
    finally:
        with _worker_lock:
            _worker_running = False




def ensure_worker(app):
    global _worker_running
    with _worker_lock:
        if _worker_running:
            return
        _worker_running = True
        threading.Thread(target=_worker_loop, args=(app,), daemon=True, name="selo-transcode-worker").start()

@bp.get("/api/jobs/status")
@login_required
def jobs_status():
    rows = get_db().execute(
        """SELECT id, status, progress, error, error_report, updated_at, cancel_requested,
                  source_size, output_size, telemetry_json
           FROM transcode_job WHERE status!='draft'
           ORDER BY CASE status WHEN 'processing' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
                    CASE WHEN status='queued' THEN queue_position IS NULL END,
                    CASE WHEN status='queued' THEN queue_position END,
                    CASE WHEN status='queued' THEN id END, id DESC LIMIT 100"""
    ).fetchall()
    jobs = []
    for row in rows:
        item = dict(row)
        try:
            item["metrics"] = json.loads(item.pop("telemetry_json") or "{}")
        except (TypeError, ValueError):
            item["metrics"] = {}
        jobs.append(item)
    return jsonify(jobs=jobs)


@bp.post("/jobs/<int:job_id>/reorder")
@login_required
def reorder_job(job_id):
    try:
        target_id = int(request.form.get("target_id", ""))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Hedef iş geçersiz."), 400
    position = request.form.get("position")
    if position not in {"before", "after"} or target_id == job_id:
        return jsonify(ok=False, error="Sıralama isteği geçersiz."), 400
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    ids = [row["id"] for row in db.execute(
        "SELECT id FROM transcode_job WHERE status='queued' ORDER BY queue_position IS NULL, queue_position, id"
    ).fetchall()]
    if job_id not in ids or target_id not in ids:
        db.rollback()
        return jsonify(ok=False, error="İşlerden biri artık kuyrukta beklemiyor."), 409
    ids.remove(job_id)
    index = ids.index(target_id) + (1 if position == "after" else 0)
    ids.insert(index, job_id)
    db.executemany("UPDATE transcode_job SET queue_position=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='queued'",
                   [(i, queued_id) for i, queued_id in enumerate(ids)])
    db.commit()
    return jsonify(ok=True, order=ids)


@bp.post("/jobs/<int:job_id>/start")
@login_required
def start_job(job_id):
    db = get_db()
    row = db.execute("SELECT status, worker_server_id FROM transcode_job WHERE id=?", (job_id,)).fetchone()
    if not row:
        return jsonify(ok=False, error="Dönüştürme işi bulunamadı."), 404
    if row["status"] in {"draft", "failed"}:
        db.execute(
            """UPDATE transcode_job SET status='queued', cancel_requested=0,
               pause_requested=0, progress=0, error='', error_report='', completed_at='', queue_position=NULL,
               updated_at=CURRENT_TIMESTAMP WHERE id=? AND status IN ('draft','failed')""",
            (job_id,),
        )
        db.commit()
    elif row["status"] != "queued":
        return jsonify(ok=False, error="Yalnızca bekleyen işler başlatılabilir."), 409
    if row["worker_server_id"] is None:
        ensure_worker(current_app._get_current_object())
    return jsonify(ok=True)


@bp.post("/jobs/<int:job_id>/stop")
@login_required
def stop_job(job_id):
    db = get_db()
    row = db.execute("SELECT status FROM transcode_job WHERE id=?", (job_id,)).fetchone()
    if not row:
        return jsonify(ok=False, error="Dönüştürme işi bulunamadı."), 404
    if row["status"] in {"draft", "queued"}:
        db.execute(
            """UPDATE transcode_job SET status='cancelled', cancel_requested=1,
               error='Kullanıcı tarafından durduruldu.', updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND status IN ('draft','queued')""",
            (job_id,),
        )
    elif row["status"] == "processing":
        db.execute("UPDATE transcode_job SET cancel_requested=1, updated_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
    else:
        return jsonify(ok=False, error="Bu iş zaten çalışmıyor."), 409
    db.commit()
    return jsonify(ok=True)


@bp.post("/jobs/<int:job_id>/delete")
@login_required
def delete_job(job_id):
    db = get_db()
    row = db.execute(
        "SELECT status, cancel_requested, worker_server_id FROM transcode_job WHERE id=?", (job_id,)
    ).fetchone()
    if not row:
        return jsonify(ok=False, error="Dönüştürme işi bulunamadı."), 404
    terminal = row["status"] in {"completed", "failed", "cancelled"}
    force_local_cancel = (
        row["status"] == "processing" and row["cancel_requested"] and row["worker_server_id"] is None
    )
    if force_local_cancel:
        with _active_local_processes_lock:
            process = _active_local_processes.get(job_id)
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        db.execute(
            "UPDATE transcode_job SET status='cancelled', error='Kullanıcı tarafından zorla temizlendi.', updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='processing' AND cancel_requested=1",
            (job_id,),
        )
    if not terminal and not force_local_cancel:
        return jsonify(ok=False, error="Aktif işi önce durdurun. Yalnızca durdurma isteği alınmış ana sunucu işi zorla temizlenebilir."), 409
    changed = db.execute("DELETE FROM transcode_job WHERE id=?", (job_id,)).rowcount
    db.commit()
    return jsonify(ok=True) if changed else (jsonify(ok=False, error="İş kaydı temizlenemedi."), 409)


@bp.post("/jobs/history/clear")
@login_required
def clear_job_history():
    db = get_db()
    changed = db.execute("DELETE FROM transcode_job WHERE status IN ('completed','failed','cancelled')").rowcount
    db.commit()
    return jsonify(ok=True, count=changed)



