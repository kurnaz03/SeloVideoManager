"""On-demand, bounded media checks. No external URL or customer credentials are stored."""
import json
import logging
import re
import subprocess
import threading
import time
from pathlib import Path

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from . import get_db

bp = Blueprint("stream_checks", __name__, url_prefix="/stream-checks")
KINDS = {"movie": "Film", "episode": "Dizi bölümü", "tv": "TV", "radio": "Radyo", "vod": "VOD kanal"}
_lock = threading.Lock()
_started = False

INVENTORY = """
SELECT 'movie' kind, id, title AS name FROM movie WHERE present=1
UNION ALL
SELECT 'episode', e.id, s.name || ' · ' || e.name FROM series_episode e
JOIN tv_series s ON s.id=e.series_id WHERE e.relative_path IS NOT NULL AND trim(e.relative_path)!=''
UNION ALL
SELECT 'tv', id, name FROM tv_channel
UNION ALL
SELECT 'radio', id, name FROM radio_live_channel
UNION ALL
SELECT 'vod', id, name FROM vod_live_channel
"""


def init_db(app):
    with app.app_context():
        db = get_db()
        db.execute("""CREATE TABLE IF NOT EXISTS stream_check (
            kind TEXT NOT NULL, item_id INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', detail TEXT NOT NULL DEFAULT '',
            elapsed_ms INTEGER, checked_at TEXT, started_at TEXT,
            PRIMARY KEY(kind,item_id))""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_stream_check_state ON stream_check(state,started_at)")
        db.commit()


def _root(db):
    row = db.execute("SELECT value FROM app_setting WHERE key='media_root'").fetchone()
    return Path(row["value"] if row and row["value"] else
                Path(current_app.config["DATABASE_PATH"]).parent / "media").resolve()


def _inside(root, relative):
    if not relative:
        raise ValueError("Dosya yolu boş.")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Dosya bulunamadı.")
    return path


def _probe_file(path, audio_only=False):
    # Input must be an existing local file under a validated application directory.
    command = ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
               "-format_whitelist", "mov,matroska,webm,mpegts,avi,flv,mpeg,asf,ogg,mp3,aac",
               "-analyzeduration", "3000000", "-probesize", "2000000",
               "-show_entries", "stream=codec_type,codec_name", "-of", "json", str(path)]
    result = subprocess.run(command, capture_output=True, timeout=15, check=False)
    if result.returncode or len(result.stdout) > 65536:
        return "error", "Medya bilgileri okunamadı."
    streams = json.loads(result.stdout).get("streams", [])
    types = {s.get("codec_type") for s in streams if s.get("codec_name")}
    if audio_only and "audio" not in types:
        return "error", "Ses akışı bulunamadı."
    if not audio_only and not types.intersection({"video", "audio"}):
        return "error", "Ses veya video akışı bulunamadı."
    return "healthy", "Yerel medya akışı okunabildi."


def _probe_hls(directory, audio_only=False):
    playlist = _inside(directory.resolve(), "index.m3u8")
    if time.time() - playlist.stat().st_mtime > 45:
        return "error", "HLS listesi güncel değil."
    if playlist.stat().st_size > 1024 * 1024:
        return "error", "HLS listesi beklenenden büyük."
    lines = playlist.read_text(encoding="utf-8").splitlines()
    segments = [line.strip() for line in lines if re.fullmatch(r"seg_\d+\.ts", line.strip())]
    if not lines or lines[0].strip() != "#EXTM3U" or not segments:
        return "error", "HLS segmenti bulunamadı."
    return _probe_file(_inside(directory.resolve(), segments[-1]), audio_only)


def check(kind, item_id):
    db = get_db()
    if kind in ("movie", "episode"):
        table = "movie" if kind == "movie" else "series_episode"
        row = db.execute(f"SELECT relative_path FROM {table} WHERE id=?", (item_id,)).fetchone()
        if not row:
            return "unknown", "Kayıt artık mevcut değil."
        return _probe_file(_inside(_root(db), row["relative_path"]))
    data_dir = Path(current_app.config["DATABASE_PATH"]).resolve().parent
    if kind == "tv":
        row = db.execute("SELECT enabled,revision,use_main FROM tv_channel WHERE id=?", (item_id,)).fetchone()
        if not row or not row["enabled"]:
            return "unknown", "Kanal kapalı veya bulunamadı."
        if not row["use_main"]:
            return "unknown", "Uzak sunucu çıktısı yerelde doğrulanamıyor."
        return _probe_hls(data_dir / "tv-hls" / f"{item_id}_{row['revision']}")
    if kind == "radio":
        row = db.execute("SELECT enabled,stream_server_id FROM radio_live_channel WHERE id=?", (item_id,)).fetchone()
        if not row or not row["enabled"]:
            return "unknown", "Radyo kapalı veya bulunamadı."
        if row["stream_server_id"] is not None:
            return "unknown", "Uzak sunucu çıktısı yerelde doğrulanamıyor."
        return _probe_hls(data_dir / "radio-hls" / str(item_id), True)
    if kind == "vod":
        row = db.execute("SELECT is_enabled,stream_server_id,stream_revision FROM vod_live_channel WHERE id=?", (item_id,)).fetchone()
        if not row or not row["is_enabled"]:
            return "unknown", "Kanal kapalı veya bulunamadı."
        if row["stream_server_id"] is not None:
            return "unknown", "Uzak sunucu çıktısı yerelde doğrulanamıyor."
        from . import vod_hls
        output = (_root(db) / "_vod_channels" / str(item_id)).resolve()
        if not output.is_relative_to(_root(db)):
            return "error", "Geçersiz çıktı yolu."
        schedule = vod_hls.load_schedule(output, row["stream_revision"])
        if not schedule:
            return "error", "VOD HLS planı bulunamadı."
        _, filename = vod_hls.playlist_for_schedule(schedule)
        directory = vod_hls.available_segment_directory(output, filename, row["stream_revision"])
        if directory is None:
            return "error", "VOD HLS segmenti bulunamadı."
        return _probe_file(_inside(directory.resolve(), vod_hls.segment_file(filename)))
    return "unknown", "Desteklenmeyen tür."


def run_one(app):
    with app.app_context():
        db = get_db()
        row = db.execute("""UPDATE stream_check SET state='running',started_at=CURRENT_TIMESTAMP
            WHERE (kind,item_id)=(SELECT kind,item_id FROM stream_check
                WHERE state='pending' ORDER BY started_at,kind,item_id LIMIT 1)
            RETURNING kind,item_id""").fetchone()
        db.commit()
        if not row:
            return False
        started = time.monotonic()
        try:
            state, detail = check(row["kind"], row["item_id"])
        except subprocess.TimeoutExpired:
            state, detail = "error", "Medya kontrolü zaman aşımına uğradı."
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            state, detail = "error", "Yerel medya veya HLS çıktısı okunamadı."
        except Exception:
            state, detail = "unknown", "Kontrol tamamlanamadı."
        elapsed = round((time.monotonic() - started) * 1000)
        db.execute("""UPDATE stream_check SET state=?,detail=?,elapsed_ms=?,checked_at=CURRENT_TIMESTAMP,
            started_at=NULL WHERE kind=? AND item_id=?""", (state, detail, elapsed, row["kind"], row["item_id"]))
        db.commit()
        return True


def ensure_worker(app):
    global _started
    if app.testing:
        return
    with _lock:
        if _started:
            return
        _started = True

    def loop():
        # A host-wide lock prevents one ffprobe per Gunicorn worker.
        import fcntl
        lock_path = Path(app.config["DATABASE_PATH"]).resolve().parent / ".stream-check.lock"
        while True:
            try:
                with lock_path.open("a") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with app.app_context():
                        db = get_db()
                        db.execute("UPDATE stream_check SET state='pending',started_at=NULL WHERE state='running'")
                        db.commit()
                    while True:
                        if not run_one(app):
                            time.sleep(2)
            except BlockingIOError:
                time.sleep(10)
            except Exception:
                logging.getLogger(__name__).exception("Stream check worker failed")
                time.sleep(10)

    threading.Thread(target=loop, name="stream-check", daemon=True).start()


@bp.get("")
@login_required
def index():
    return render_template("stream_checks.html", kinds=KINDS)


@bp.get("/status")
@login_required
def status():
    db = get_db()
    kind = request.args.get("kind", "")
    if kind and kind not in KINDS:
        return jsonify(error="Geçersiz tür."), 400
    query = request.args.get("q", "").strip()[:100]
    page = max(1, request.args.get("page", 1, type=int))
    conditions, args = [], []
    if kind:
        conditions.append("i.kind=?")
        args.append(kind)
    if query:
        conditions.append("instr(lower(i.name),lower(?))>0")
        args.append(query)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    base = " FROM inventory i LEFT JOIN stream_check c ON c.kind=i.kind AND c.item_id=i.id" + where
    total = db.execute("WITH inventory AS (" + INVENTORY + ") SELECT count(*)" + base, args).fetchone()[0]
    rows = db.execute("WITH inventory AS (" + INVENTORY + ") SELECT i.*,coalesce(c.state,'unchecked') state,"
        "coalesce(c.detail,'') detail,c.elapsed_ms,c.checked_at" + base +
        " ORDER BY i.name COLLATE NOCASE,i.kind,i.id LIMIT 100 OFFSET ?", [*args, (page-1)*100]).fetchall()
    counts = dict(db.execute("SELECT state,count(*) FROM stream_check GROUP BY state").fetchall())
    response = jsonify(items=[dict(r) for r in rows], total=total, page=page, counts=counts)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/queue")
@login_required
def queue():
    db = get_db()
    kind = request.form.get("kind", "")
    item_id = request.form.get("item_id", type=int)
    if kind and kind not in KINDS or item_id is not None and (not kind or item_id < 1):
        return jsonify(error="Geçersiz seçim."), 400
    where, args = [], []
    if kind:
        where.append("kind=?")
        args.append(kind)
    if item_id is not None:
        where.append("id=?")
        args.append(item_id)
    sql = "WITH inventory AS (" + INVENTORY + ") INSERT INTO stream_check(kind,item_id,state) SELECT kind,id,'pending' FROM inventory"
    # WHERE also disambiguates SQLite's INSERT SELECT UPSERT syntax.
    sql += " WHERE " + (" AND ".join(where) if where else "1")
    sql += """ ON CONFLICT(kind,item_id) DO UPDATE SET state='pending',detail='',elapsed_ms=NULL,
        started_at=NULL WHERE stream_check.state NOT IN ('pending','running')"""
    db.execute(sql, args)
    db.commit()
    return redirect(url_for("stream_checks.index", kind=kind))
