"""TV stream supervision and authenticated HLS origins."""
import base64
import fcntl
import hashlib
import json
import re
import threading
import time
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, jsonify, request, send_from_directory, url_for
from flask_login import login_required

from . import csrf, get_db
from .tv_stream_worker import Supervisor

bp = Blueprint("tv_runtime", __name__, url_prefix="/tv-stream")
TV_ID_BASE = 2_000_000_000
_guard = threading.Lock()
_started = False
_origin_failures = {}
_origin_lock = threading.Lock()


def init_db(app):
    with app.app_context():
        db = get_db()
        columns = {r["name"] for r in db.execute("PRAGMA table_info(tv_channel)")}
        for name, spec in (("enabled", "INTEGER NOT NULL DEFAULT 0"),
                           ("revision", "INTEGER NOT NULL DEFAULT 0"),
                           ("runtime_json", "TEXT NOT NULL DEFAULT '{}'")):
            if name not in columns:
                db.execute(f"ALTER TABLE tv_channel ADD COLUMN {name} {spec}")
        db.execute("""CREATE TABLE IF NOT EXISTS tv_stream_state (
            channel_id INTEGER NOT NULL REFERENCES tv_channel(id) ON DELETE CASCADE,
            server_id INTEGER NOT NULL, revision INTEGER NOT NULL,
            state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(channel_id,server_id))""")
        state_columns = {r["name"] for r in db.execute("PRAGMA table_info(tv_stream_state)")}
        if "live_since" not in state_columns:
            db.execute("ALTER TABLE tv_stream_state ADD COLUMN live_since TEXT")
        if "info_json" not in state_columns:
            db.execute("ALTER TABLE tv_stream_state ADD COLUMN info_json TEXT NOT NULL DEFAULT '{}'")
        db.commit()


def _config(row):
    mode = row["mode"]
    config = {"source": row["source_url"], "backup": row["backup_url"], "mode": "copy"}
    if mode == "copy":
        return config
    if mode == "profile":
        profile = get_db().execute("SELECT settings_json,logo_path FROM transcode_profile WHERE id=?",
                                   (row["profile_id"],)).fetchone()
        if not profile:
            raise ValueError("Transcode profili bulunamadı.")
        values = json.loads(profile["settings_json"] or "{}")
        if profile["logo_path"] or values.get("overlay_title_enabled"):
            raise ValueError("Canlı TV için logo ve yazı bindirmeli profiller henüz desteklenmiyor.")
        if values.get("target_size_gb") or values.get("deinterlace") or values.get("aspect", "fit") != "fit":
            raise ValueError("Canlı TV için hedef dosya boyutu, deinterlace ve özel görüntü oranı desteklenmiyor.")
        if values.get("audio_codec", "aac") not in ("copy", "aac"):
            raise ValueError("Canlı TV için AAC veya ses kopyalama seçin.")
        codec = values.get("video_codec", "h264")
        backend = values.get("acceleration", "auto")
        height = values.get("height", 0)
        fps = values.get("fps", 0)
        bitrate = values.get("video_kbps", 0)
        audio = values.get("audio_codec", "aac")
    else:
        values = json.loads(row["manual_json"] or "{}")
        codec, backend = values.get("codec", "h264"), values.get("encoder", "cpu")
        height, fps = values.get("resolution", 0), values.get("fps", 0)
        bitrate, audio = values.get("bitrate_kbps", 0), values.get("audio", "aac")
    codec = "hevc" if codec == "h265" else codec
    backend = "qsv" if backend == "intel" else backend
    if codec not in ("h264", "hevc"):
        raise ValueError("Canlı TV için H.264 veya H.265 seçin.")
    encoders = {"cpu": ("libx264", "libx265"), "nvidia": ("h264_nvenc", "hevc_nvenc"),
                "qsv": ("h264_qsv", "hevc_qsv"), "auto": ("auto_h264", "auto_hevc"),
                "cuda": ("h264_nvenc", "hevc_nvenc")}
    if backend not in encoders:
        raise ValueError("Bu canlı yayın encoder seçimi desteklenmiyor.")
    def number(value):
        try:
            return int(value)
        except (ValueError, TypeError):
            return 0
    config.update(mode="encode", encoder=encoders[backend][codec == "hevc"],
                  height=number(height), fps=number(fps), bitrate=number(bitrate),
                  audio="copy" if audio == "copy" else "aac")
    return config


def _rows(server_id):
    db = get_db()
    if server_id == 0:
        rows = db.execute("SELECT * FROM tv_channel WHERE use_main=1 AND enabled=1").fetchall()
    else:
        rows = db.execute("""SELECT c.* FROM tv_channel c JOIN tv_channel_server s ON s.channel_id=c.id
            WHERE s.server_id=? AND c.enabled=1""", (server_id,)).fetchall()
    return [{"id": r["id"], "revision": r["revision"], "enabled": bool(r["enabled"]),
             "config": json.loads(r["runtime_json"]) if r["enabled"] else {}} for r in rows]


def _report(server_id, cid, revision, state, error, info=None):
    db = get_db()
    if state not in ("starting", "live", "error", "stopped"):
        return False
    assigned = db.execute("""SELECT 1 FROM tv_channel c WHERE c.id=? AND c.revision=?
        AND ((?=0 AND c.use_main=1) OR EXISTS
        (SELECT 1 FROM tv_channel_server s WHERE s.channel_id=c.id AND s.server_id=?))""",
        (cid, revision, server_id, server_id)).fetchone()
    if not assigned:
        return False
    enabled = db.execute("SELECT enabled FROM tv_channel WHERE id=?", (cid,)).fetchone()["enabled"]
    if not enabled:
        state, error = "stopped", ""
    info = info if isinstance(info, dict) and state == "live" else {}
    clean = {}
    if info.get("source_role") in ("primary", "backup"):
        clean["source_role"] = info["source_role"]
    for key in ("video", "audio"):
        value = str(info.get(key, ""))[:24]
        if re.fullmatch(r"[a-zA-Z0-9_]*", value):
            clean[key] = value
    for key, maximum in (("width", 16384), ("height", 8640), ("fps", 240), ("kbps", 1000000)):
        try:
            value = float(info.get(key, 0))
            if 0 < value <= maximum:
                clean[key] = round(value, 2) if key == "fps" else int(value)
        except (ValueError, TypeError, OverflowError):
            pass
    db.execute("""INSERT INTO tv_stream_state(channel_id,server_id,revision,state,error,live_since,info_json)
        VALUES(?,?,?,?,?,CASE WHEN ?='live' THEN CURRENT_TIMESTAMP END,?)
        ON CONFLICT(channel_id,server_id) DO UPDATE SET
        live_since=CASE WHEN excluded.state!='live' THEN NULL
          WHEN tv_stream_state.state='live' AND tv_stream_state.revision=excluded.revision
          THEN COALESCE(tv_stream_state.live_since,CURRENT_TIMESTAMP) ELSE CURRENT_TIMESTAMP END,
        revision=excluded.revision,state=excluded.state,error=excluded.error,
        info_json=excluded.info_json,seen_at=CURRENT_TIMESTAMP""",
        (cid, server_id, revision, state, str(error)[:300], state, json.dumps(clean)))
    db.commit()
    return True


def _monitor(app):
    root = Path(app.config["DATABASE_PATH"]).parent / "tv-hls"
    lock = root.parent / ".tv-stream.lock"
    while True:
        try:
            with lock.open("a") as lease:
                try:
                    fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(3)
                    continue
                supervisor = Supervisor(root, Path(__file__).with_name("tv_stream_worker.py"))
                try:
                    while True:
                        try:
                            with app.app_context():
                                supervisor.sync(_rows(0), lambda *args: _report(0, *args))
                        except Exception:
                            app.logger.exception("TV monitor error")
                        time.sleep(3)
                finally:
                    for cid in list(supervisor.processes):
                        supervisor.stop(cid)
        except OSError:
            app.logger.exception("TV monitor lock error")
            time.sleep(5)


def ensure_worker(app):
    global _started
    with _guard:
        if not _started:
            _started = True
            threading.Thread(target=_monitor, args=(app,), daemon=True, name="tv-stream-monitor").start()


def _agent():
    from .balance import _agent_from_request
    return _agent_from_request()


@bp.get("/api/agent/assignments")
def assignments():
    server = _agent()
    if not server:
        return jsonify(error="Unauthorized"), 401
    worker = Path(__file__).with_name("tv_stream_worker.py").read_bytes()
    response = jsonify(channels=_rows(server["id"]), worker_sha256=hashlib.sha256(worker).hexdigest())
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/agent/worker")
def worker():
    if not _agent():
        return jsonify(error="Unauthorized"), 401
    data = Path(__file__).with_name("tv_stream_worker.py").read_bytes()
    response = jsonify(source=base64.b64encode(data).decode("ascii"), sha256=hashlib.sha256(data).hexdigest())
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/api/agent/<int:cid>/<int:revision>/status")
@csrf.exempt
def status(cid, revision):
    server = _agent()
    if not server:
        return jsonify(error="Unauthorized"), 401
    payload = request.get_json(silent=True) or {}
    ok = _report(server["id"], cid, revision, payload.get("state"), payload.get("error", ""), payload.get("info"))
    return jsonify(ok=ok)


def _servers(cid):
    return get_db().execute("""SELECT t.server_id,s.ssh_host,s.agent_token_hash,s.agent_enabled
        FROM tv_stream_state t JOIN tv_channel c ON c.id=t.channel_id
        LEFT JOIN balance_server s ON s.id=t.server_id
        WHERE t.channel_id=? AND c.enabled=1 AND t.revision=c.revision AND t.state='live'
        AND t.seen_at>datetime('now','-90 seconds')
        AND (t.server_id=0 OR s.agent_enabled=1) ORDER BY t.server_id""", (cid,)).fetchall()


def stream_response(cid, filename, server_id=None, affinity=""):
    if not re.fullmatch(r"index\.m3u8|seg_\d+\.ts", filename):
        abort(404)
    servers = _servers(cid)
    if server_id is not None:
        servers = [s for s in servers if s["server_id"] == server_id]
    else:
        # Stable per viewer so successive playlists stay on the same origin.
        key = f"{cid}:{request.remote_addr}:{affinity}:"
        servers = sorted(servers, key=lambda s: hashlib.sha256(
            (key + str(s["server_id"])).encode()).digest(), reverse=True)
    revision = get_db().execute("SELECT revision FROM tv_channel WHERE id=?", (cid,)).fetchone()
    if not revision:
        abort(404)
    for server in servers:
        sid = server["server_id"]
        origin_key = (cid, revision["revision"], sid)
        with _origin_lock:
            if _origin_failures.get(origin_key, 0) > time.monotonic():
                continue
        try:
            if sid == 0:
                directory = Path(current_app.config["DATABASE_PATH"]).parent / "tv-hls" / f"{cid}_{revision['revision']}"
                path = directory / filename
                if not path.is_file():
                    continue
                handle = path.open("rb")
            else:
                from .vod_channels import _origin_request
                handle = _origin_request(server["ssh_host"], server["agent_token_hash"],
                    f"/tv/{cid}/{revision['revision']}/{filename}", timeout=5)
            if filename == "index.m3u8":
                try:
                    raw = handle.read(1024 * 1024 + 1)
                    if len(raw) > 1024 * 1024:
                        continue
                    playlist = raw.decode("utf-8")
                    if not playlist.startswith("#EXTM3U") or not re.search(r"(?m)^seg_\d+\.ts$", playlist):
                        raise ValueError("Invalid HLS playlist")
                finally:
                    handle.close()
                return playlist, sid
            def chunks(handle=handle):
                try:
                    while chunk := handle.read(65536):
                        yield chunk
                finally:
                    handle.close()
            response = Response(chunks(), mimetype="video/mp2t")
            response.call_on_close(handle.close)
            response.headers["Cache-Control"] = "private, no-store"
            return response, sid
        except (OSError, ValueError, UnicodeError):
            if filename == "index.m3u8":
                with _origin_lock:
                    _origin_failures[origin_key] = time.monotonic() + 10
                    if len(_origin_failures) > 1024:
                        now = time.monotonic()
                        for key in list(_origin_failures):
                            if _origin_failures[key] <= now:
                                _origin_failures.pop(key, None)
            continue
    abort(503)


@bp.get("/<int:cid>/<int:server_id>/<filename>")
@login_required
def admin_stream(cid, server_id, filename):
    result, sid = stream_response(cid, filename, server_id)
    if isinstance(result, str):
        result = Response(re.sub(r"(?m)^seg_\d+\.ts$",
            lambda m: url_for("tv_runtime.admin_stream", cid=cid, server_id=sid, filename=m.group()), result),
            mimetype="application/vnd.apple.mpegurl")
    result.headers["Cache-Control"] = "private, no-store"
    return result


@bp.get("/<int:cid>/index.m3u8")
@login_required
def balanced_stream(cid):
    playlist, sid = stream_response(cid, "index.m3u8")
    response = Response(re.sub(r"(?m)^seg_\d+\.ts$",
        lambda m: url_for("tv_runtime.admin_stream", cid=cid, server_id=sid, filename=m.group()),
        playlist), mimetype="application/vnd.apple.mpegurl")
    response.headers["Cache-Control"] = "private, no-store"
    return response


def allowed_tv_categories(user):
    rows = get_db().execute("""SELECT x.category_id FROM media_user_bouquet b
        JOIN bouquet_tv_category x ON x.bouquet_id=b.bouquet_id WHERE b.user_id=?
        UNION SELECT x.category_id FROM service_package_bouquet b
        JOIN bouquet_tv_category x ON x.bouquet_id=b.bouquet_id WHERE b.package_id=?""",
        (user["id"], user["package_id"]))
    return {r["category_id"] for r in rows}


def customer_stream(user, cid, filename, server_id=None, segment_url=None):
    from .customers import _reserve_stream_slot, _finish_live_request
    row = get_db().execute("SELECT id,name,category_id,enabled FROM tv_channel WHERE id=?", (cid,)).fetchone()
    if not row or not row["enabled"] or row["category_id"] not in allowed_tv_categories(user):
        abort(404)
    result, sid = stream_response(cid, filename, server_id, affinity=str(user["id"]))
    if isinstance(result, str):
        result = Response(re.sub(r"(?m)^seg_\d+\.ts$",
            lambda m: segment_url(sid, m.group()), result), mimetype="application/vnd.apple.mpegurl")
    try:
        session_id = _reserve_stream_slot(user, "live", TV_ID_BASE + cid, row["name"], sid)
    except Exception:
        result.close()
        raise
    app = current_app._get_current_object()
    result.direct_passthrough = False
    result.call_on_close(lambda: _finish_live_request(app, session_id))
    result.headers["Cache-Control"] = "private, no-store"
    return result


@bp.get("/playlist/<token>/<int:cid>/<filename>")
def token_stream(token, cid, filename):
    from .customers import _active_user
    user = _active_user(token)
    if not user:
        abort(404)
    sid = request.args.get("server", type=int)
    return customer_stream(user, cid, filename, sid, lambda server, name:
        url_for("tv_runtime.token_stream", token=token, cid=cid, filename=name, server=server, _external=True))


@bp.get("/xtream/<username>/<password>/<int:cid>/<filename>")
def xtream_stream(username, password, cid, filename):
    from .customers import _active_xtream_user
    user = _active_xtream_user(username, password)
    if not user:
        abort(404)
    sid = request.args.get("server", type=int)
    return customer_stream(user, cid, filename, sid, lambda server, name:
        url_for("tv_runtime.xtream_stream", username=username, password=password,
                cid=cid, filename=name, server=server, _external=True))

