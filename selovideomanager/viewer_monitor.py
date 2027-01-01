"""Read-only live viewer monitor for authenticated VOD channel sessions."""
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, render_template, request
from flask_login import login_required

from . import get_db

bp = Blueprint("viewer_monitor", __name__, url_prefix="/viewers")
LEASE_SECONDS = 120
PAGE_SIZE = 50


def _snapshot(channel_id=None, page=1, query=""):
    db = get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=LEASE_SECONDS)).replace(microsecond=0).isoformat()
    channels = [dict(row) for row in db.execute(
        """SELECT ch.id,ch.name,ch.is_enabled,COUNT(s.id) AS connections
           FROM vod_live_channel ch LEFT JOIN media_user_stream_session s
           ON s.media_type='live' AND s.media_id=ch.id AND s.last_seen_at>=?
           GROUP BY ch.id ORDER BY connections DESC,ch.name COLLATE NOCASE""", (cutoff,))]
    where = " WHERE s.media_type='live' AND s.last_seen_at>=?"
    params = [cutoff]
    if channel_id is not None:
        where += " AND s.media_id=?"
        params.append(channel_id)
    if query:
        where += " AND (instr(lower(ch.name), lower(?)) > 0 OR instr(lower(u.username), lower(?)) > 0 OR instr(lower(coalesce(s.ip_address,'')), lower(?)) > 0)"
        params.extend([query, query, query])
    source = (" FROM media_user_stream_session s JOIN vod_live_channel ch ON ch.id=s.media_id"
              " JOIN media_user u ON u.id=s.user_id")
    total = db.execute("SELECT COUNT(*)" + source + where, params).fetchone()[0]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, pages))
    rows = db.execute(
        "SELECT s.id AS connection_id,ch.id AS channel_id,ch.name AS channel_name,u.username,s.ip_address,"
        "s.started_at,s.last_seen_at" + source + where +
        " ORDER BY s.last_seen_at DESC,s.id LIMIT ? OFFSET ?",
        params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
    return {"channels": channels, "connections": [dict(row) for row in rows],
            "total": total, "all_connections": sum(ch["connections"] for ch in channels),
            "page": page, "pages": pages, "lease_seconds": LEASE_SECONDS}


@bp.get("")
@login_required
def index():
    return render_template("viewer_monitor.html")


@bp.get("/status")
@login_required
def status():
    channel_id = request.args.get("channel_id", type=int)
    page = request.args.get("page", 1, type=int) or 1
    query = request.args.get("q", "").strip()[:100]
    response = jsonify(_snapshot(channel_id, page, query))
    response.headers["Cache-Control"] = "private, no-store"
    return response

@bp.post("/disconnect")
@login_required
def disconnect():
    data = request.get_json(silent=True) or {}
    connection_id = data.get("connection_id")
    if not isinstance(connection_id, str) or not connection_id or len(connection_id) > 128:
        return jsonify(error="Bağlantı kimliği geçersiz."), 400
    db = get_db()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT user_id, client_key, media_type, media_id FROM media_user_stream_session
               WHERE id=? AND media_type='live'""", (connection_id,)
        ).fetchone()
        if not row or not row["client_key"] or row["media_id"] is None:
            db.rollback()
            return jsonify(error="Bağlantı artık mevcut değil."), 404
        db.execute(
            """INSERT OR REPLACE INTO stream_disconnect
               (user_id,client_key,media_type,media_id,until_at) VALUES (?,?,?,?,?)""",
            (row["user_id"], row["client_key"], row["media_type"], row["media_id"],
             (now + timedelta(seconds=LEASE_SECONDS)).isoformat()),
        )
        db.execute("DELETE FROM media_user_stream_session WHERE id=?", (connection_id,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    response = jsonify(ok=True, retry_after=LEASE_SECONDS)
    response.headers["Cache-Control"] = "private, no-store"
    return response
