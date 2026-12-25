"""Periodic VOD health checks. Only the elected monitor writes health state."""
import concurrent.futures
import json
import time
from pathlib import Path

from . import vod_hls

INTERVAL = 60
_pool = None
_pending = {}
_due = {}
_failures = {}


def init_db(db):
    db.execute("""CREATE TABLE IF NOT EXISTS vod_health_state (
        channel_id INTEGER PRIMARY KEY REFERENCES vod_live_channel(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL,
        checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_ok_at TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS vod_health_event (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_id INTEGER NOT NULL REFERENCES vod_live_channel(id) ON DELETE CASCADE,
        state TEXT NOT NULL, detail TEXT NOT NULL, log_tail TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_vod_health_event_channel ON vod_health_event(channel_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_vod_health_event_date ON vod_health_event(created_at)")


def _check(output, revision, remote, origin_request, channel_id):
    try:
        schedule = vod_hls.load_schedule(output, revision)
        if not schedule:
            return "preparing", "HLS listesi henüz hazır değil.", False
        _playlist, filename = vod_hls.playlist_for_schedule(schedule)
        directory = vod_hls.available_segment_directory(output, filename, revision)
        if directory is None or (directory / vod_hls.segment_file(filename)).stat().st_size == 0:
            return "error", "Yayındaki HLS segmenti eksik veya boş.", True
        if remote:
            host, digest = remote
            with origin_request(host, digest, f"/vod/{channel_id}/{revision}/health", timeout=5) as response:
                if response.status != 200:
                    return "error", "Balance yayın kaynağı hazır değil.", False
        return "healthy", "HLS segmenti ve yayın kaynağı hazır.", False
    except (OSError, ValueError, TypeError, KeyError) as exc:
        # Avoid storing signed requests or credentials in logs.
        return "error", "Yayın kaynağı kontrol edilemedi (" + type(exc).__name__ + ").", False


def _event(db, channel_id, state, detail, output):
    tail = ""
    if state == "error":
        try:
            with (output / "ffmpeg.log").open("rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - 2048))
                tail = handle.read().decode("utf-8", errors="replace")
        except OSError:
            pass
    db.execute("INSERT INTO vod_health_event(channel_id,state,detail,log_tail) VALUES(?,?,?,?)",
               (channel_id, state, detail, tail))
    db.execute("""DELETE FROM vod_health_event WHERE channel_id=? AND id NOT IN
        (SELECT id FROM vod_health_event WHERE channel_id=? ORDER BY id DESC LIMIT 100)""",
               (channel_id, channel_id))


def tick(db, channels, output_for, origin_request, building):
    global _pool
    if _pool is None:
        _pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="vod-health")
    active = {int(row["id"]): row for row in channels}
    for cid in list(_due):
        if cid not in active:
            _due.pop(cid, None)
            _failures.pop(cid, None)
    for cid, (revision, server_id, output, future) in list(_pending.items()):
        if not future.done():
            continue
        del _pending[cid]
        row = db.execute("""SELECT stream_revision,stream_server_id FROM vod_live_channel
            WHERE id=? AND is_enabled=1""", (cid,)).fetchone()
        if not row or row["stream_revision"] != revision or row["stream_server_id"] != server_id:
            _due.pop(cid, None)
            continue
        try:
            state, detail, missing = future.result()
        except Exception:
            state, detail, missing = "error", "Sağlık kontrolü tamamlanamadı.", False
        old = db.execute("SELECT state,revision FROM vod_health_state WHERE channel_id=?", (cid,)).fetchone()
        if not old or old["state"] != state or old["revision"] != revision:
            _event(db, cid, state, detail, output)
        db.execute("""INSERT INTO vod_health_state(channel_id,revision,state,detail,last_ok_at)
            VALUES(?,?,?,?,CASE WHEN ?='healthy' THEN CURRENT_TIMESTAMP ELSE NULL END)
            ON CONFLICT(channel_id) DO UPDATE SET revision=excluded.revision,state=excluded.state,
            detail=excluded.detail,checked_at=CURRENT_TIMESTAMP,
            last_ok_at=CASE WHEN excluded.state='healthy' THEN CURRENT_TIMESTAMP
                            WHEN vod_health_state.revision=excluded.revision THEN vod_health_state.last_ok_at
                            ELSE NULL END""", (cid, revision, state, detail, state))
        if missing:
            _failures[cid] = _failures.get(cid, 0) + 1
        else:
            _failures.pop(cid, None)
        if missing and _failures.get(cid, 0) >= 2 and cid not in building:
            ready = vod_hls.ready_dir(output, revision)
            try:
                if ready.is_dir():
                    backup = output / (".unhealthy_" + str(revision) + "_" + str(time.time_ns()))
                    ready.rename(backup)
                    _event(db, cid, "recovery", "Eksik segmentler için HLS yeniden hazırlanıyor.", output)
                    _failures.pop(cid, None)
            except OSError:
                pass
        db.commit()
        _due[cid] = time.monotonic() + INTERVAL
    now = time.monotonic()
    for cid, row in active.items():
        if cid in _pending or now < _due.get(cid, 0):
            continue
        try:
            _root, output = output_for(cid)
        except (OSError, ValueError):
            continue
        remote = None
        if row["stream_server_id"]:
            server = db.execute("SELECT ssh_host,agent_token_hash,agent_enabled FROM balance_server WHERE id=?",
                                (row["stream_server_id"],)).fetchone()
            if not server or not server["agent_enabled"]:
                # An unavailable agent must not trigger local rebuilds.
                remote = ("", "")
            else:
                remote = (server["ssh_host"], server["agent_token_hash"])
        future = _pool.submit(_check, output, row["stream_revision"], remote, origin_request, cid)
        _pending[cid] = (row["stream_revision"], row["stream_server_id"], output, future)


def status(db, channel_id):
    row = db.execute("""SELECT state,detail,checked_at,last_ok_at FROM vod_health_state
        WHERE channel_id=?""", (channel_id,)).fetchone()
    events = db.execute("""SELECT state,detail,log_tail,created_at FROM vod_health_event
        WHERE channel_id=? ORDER BY id DESC LIMIT 10""", (channel_id,)).fetchall()
    return {"current": dict(row) if row else None, "events": [dict(e) for e in events]}


def summaries(db):
    """Return one health summary per channel without probing from web requests."""
    rows = db.execute("""SELECT ch.id,ch.is_enabled,ch.stream_revision,ch.last_error,ch.origin_error,
        hs.revision,hs.state,hs.detail,hs.checked_at,
        CAST(strftime('%s','now') AS INTEGER)-CAST(strftime('%s',hs.checked_at) AS INTEGER) AS age
        FROM vod_live_channel ch LEFT JOIN vod_health_state hs ON hs.channel_id=ch.id""").fetchall()
    result = {}
    for row in rows:
        error = row["origin_error"] or row["last_error"]
        if not row["is_enabled"]:
            state, detail = "stopped", "Yayın durduruldu."
        elif error:
            state, detail = "error", error
        elif row["revision"] != row["stream_revision"] or row["state"] is None:
            state, detail = "preparing", "İlk sağlık kontrolü bekleniyor."
        elif row["age"] is None or row["age"] > INTERVAL * 3:
            state, detail = "stale", "Sağlık kontrolü gecikti. VOD izleyicisini kontrol edin."
        else:
            state, detail = row["state"], row["detail"]
        result[row["id"]] = {"state": state, "detail": detail, "checked_at": row["checked_at"]}
    return result
