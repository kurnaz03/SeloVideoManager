"""Radio health history and asynchronous source-probe queue."""
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

_pool = None
_pending = {}


def init_db(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS radio_health_state (
        channel_id INTEGER PRIMARY KEY REFERENCES radio_live_channel(id) ON DELETE CASCADE,
        live_since TEXT, restart_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS radio_health_event (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_id INTEGER NOT NULL REFERENCES radio_live_channel(id) ON DELETE CASCADE,
        state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', log_tail TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_radio_health_event_channel ON radio_health_event(channel_id,id);
    CREATE TABLE IF NOT EXISTS radio_probe_job (
        id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, audio_url TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        result TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        claimed_at TEXT, completed_at TEXT
    );
    """)
    # Existing live channels have no historical start time at upgrade.
    db.execute("""INSERT OR IGNORE INTO radio_health_state(channel_id,live_since)
        SELECT id,CASE WHEN state='live' THEN CURRENT_TIMESTAMP ELSE NULL END FROM radio_live_channel""")


def clean_log(value):
    text = re.sub(r"https?://[^\s\"'<>]+", "[adres gizlendi]", str(value or ""), flags=re.I)
    text = re.sub(r"(?i)(authorization|bearer|password|token|key)=\S+", r"\1=[gizlendi]", text)
    return text[-4000:]


def record(db, cid, old, state, error="", log_tail=""):
    """Call inside the same transaction as the channel state update."""
    if old == state:
        return
    db.execute("""INSERT INTO radio_health_state(channel_id,live_since,restart_count)
        VALUES(?,CASE WHEN ?='live' THEN CURRENT_TIMESTAMP ELSE NULL END,0)
        ON CONFLICT(channel_id) DO UPDATE SET
          live_since=CASE WHEN excluded.live_since IS NOT NULL THEN excluded.live_since ELSE NULL END,
          restart_count=radio_health_state.restart_count + CASE WHEN ?='error' AND ? IN ('starting','live') THEN 1 ELSE 0 END,
          updated_at=CURRENT_TIMESTAMP""", (cid, state, old, state))
    db.execute("INSERT INTO radio_health_event(channel_id,state,detail,log_tail) VALUES(?,?,?,?)",
               (cid, state, clean_log(error)[:500] or state, clean_log(log_tail)))
    db.execute("""DELETE FROM radio_health_event WHERE channel_id=? AND id NOT IN
        (SELECT id FROM radio_health_event WHERE channel_id=? ORDER BY id DESC LIMIT 100)""", (cid, cid))


def set_state(db, cid, state, error="", log_tail=""):
    row = db.execute("SELECT state FROM radio_live_channel WHERE id=?", (cid,)).fetchone()
    if not row:
        return
    error = clean_log(error)[:500]
    db.execute("UPDATE radio_live_channel SET state=?,last_error=? WHERE id=? AND (state!=? OR last_error!=?)",
               (state, error, cid, state, error))
    record(db, cid, row["state"], state, error, log_tail)
    db.commit()


def begin(db, cid):
    db.execute("""INSERT INTO radio_health_state(channel_id,live_since,restart_count) VALUES(?,NULL,0)
        ON CONFLICT(channel_id) DO UPDATE SET live_since=NULL,restart_count=0,updated_at=CURRENT_TIMESTAMP""", (cid,))


def claim(db, server_id):
    # One atomic claim, including a bounded retry for an interrupted agent.
    db.execute("""UPDATE radio_probe_job SET state=CASE WHEN attempts<2 THEN 'pending' ELSE 'error' END,
        result=CASE WHEN attempts<2 THEN '' ELSE 'Test zaman aşımına uğradı.' END,
        audio_url=CASE WHEN attempts<2 THEN audio_url ELSE '' END
        WHERE state='running' AND datetime(claimed_at)<datetime('now','-120 seconds')""")
    row = db.execute("""UPDATE radio_probe_job SET state='running',attempts=attempts+1,claimed_at=CURRENT_TIMESTAMP
        WHERE id=(SELECT id FROM radio_probe_job WHERE state='pending' AND server_id IS ?
                  ORDER BY id LIMIT 1) RETURNING id,audio_url""", (server_id,)).fetchone()
    db.commit()
    return dict(row) if row else None


def complete(db, job_id, server_id, result):
    ok = bool(result.get("ok"))
    safe = {"ok": ok, "kind": str(result.get("kind", ""))[:20],
            "codec": str(result.get("codec", ""))[:40],
            "latency_ms": max(0, min(120000, int(result.get("latency_ms") or 0))),
            "message": clean_log(result.get("message", ""))[:300]}
    db.execute("""UPDATE radio_probe_job SET state=?,result=?,audio_url='',completed_at=CURRENT_TIMESTAMP
        WHERE id=? AND server_id IS ? AND state='running'""",
        ("success" if ok else "error", json.dumps(safe, ensure_ascii=False), job_id, server_id))
    db.commit()


def _probe(url):
    try:
        proc = subprocess.run([sys.executable, "-m", "selovideomanager.radio_stream_worker", "--probe"],
            input=json.dumps({"audio_url": url}), text=True, capture_output=True, timeout=50, check=True)
        return json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"ok": False, "message": "Ses testi zaman aşımına uğradı veya çalıştırılamadı."}


def tick(db):
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="radio-probe")
    db.execute("""UPDATE radio_probe_job SET state='error',audio_url='',
        result='Sunucu ajanından yanıt alınamadı.',completed_at=CURRENT_TIMESTAMP
        WHERE state='pending' AND datetime(created_at)<datetime('now','-5 minutes')""")
    for job_id, future in list(_pending.items()):
        if future.done():
            try:
                result = future.result()
            except Exception:
                result = {"ok": False, "message": "Ses testi başarısız."}
            complete(db, job_id, None, result)
            del _pending[job_id]
    while len(_pending) < 2:
        job = claim(db, None)
        if not job:
            break
        _pending[job["id"]] = _pool.submit(_probe, job["audio_url"])
    db.execute("""DELETE FROM radio_probe_job WHERE state IN ('success','error')
        AND datetime(created_at)<datetime('now','-1 day')""")
    db.commit()


def overview(db):
    rows = db.execute("""SELECT c.id,c.name,c.enabled,c.state,c.last_error,c.stream_server_id,
        b.name AS server_name,h.live_since,COALESCE(h.restart_count,0) AS restart_count,
        CASE WHEN c.state='live' AND h.live_since IS NOT NULL
             THEN MAX(0,CAST(strftime('%s','now') AS INTEGER)-CAST(strftime('%s',h.live_since) AS INTEGER))
             ELSE 0 END AS uptime_seconds
        FROM radio_live_channel c LEFT JOIN radio_health_state h ON h.channel_id=c.id
        LEFT JOIN balance_server b ON b.id=c.stream_server_id ORDER BY c.name COLLATE NOCASE""").fetchall()
    return [dict(row) for row in rows]


def events(db, channel_id=None):
    where = " WHERE e.channel_id=?" if channel_id is not None else ""
    params = [channel_id] if channel_id is not None else []
    return [dict(row) for row in db.execute("""SELECT e.*,c.name AS channel_name
        FROM radio_health_event e JOIN radio_live_channel c ON c.id=e.channel_id""" + where +
        " ORDER BY e.id DESC LIMIT 100", params)]
