"""Live viewer monitor for authenticated media sessions."""
import csv
import io
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, jsonify, render_template, request
from flask_login import login_required

from . import get_db
from .tv_runtime import TV_ID_BASE
from .viewer_distribution import register_ip_key, distribution

bp = Blueprint("viewer_monitor", __name__, url_prefix="/viewers")
LEASE_SECONDS = 120
PAGE_SIZE = 50
KINDS = {"vod": "VOD Kanal", "movie": "Film", "series": "Dizi", "radio": "Radyo", "tv": "TV"}


def _snapshot(kind="", content="", page=1, query="", server="", country=""):
    db = get_db()
    register_ip_key(db)
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=LEASE_SECONDS)).replace(microsecond=0).isoformat()
    source = f"""WITH sessions AS (
        SELECT s.id AS connection_id, s.media_id,
          CASE WHEN s.media_type='live' AND s.media_id >= {TV_ID_BASE} THEN 'tv'
               WHEN s.media_type='live' THEN 'vod'
               WHEN s.media_type='movie' THEN 'movie'
               WHEN s.media_type='episode' THEN 'series'
               WHEN s.media_type='radio' THEN 'radio' END AS kind,
          coalesce(nullif(s.media_title,''), ch.name, 'İçerik #' || s.media_id) AS title,
          u.username, s.ip_address, s.started_at, s.last_seen_at,
          coalesce(cast(s.server_id AS TEXT),'unknown') AS server_key,
          CASE WHEN s.server_id=0 THEN 'Ana sunucu' ELSE coalesce(b.name,'Bilinmeyen sunucu') END AS server_name,
          coalesce(nullif(g.country_code,''),'unknown') AS country_code,
          coalesce(nullif(g.country_name,''),'Bilinmeyen ülke') AS country_name
        FROM media_user_stream_session s JOIN media_user u ON u.id=s.user_id
        LEFT JOIN vod_live_channel ch ON s.media_type='live' AND s.media_id < {TV_ID_BASE} AND ch.id=s.media_id
        LEFT JOIN balance_server b ON b.id=s.server_id
        LEFT JOIN media_user_isp_cache g ON g.ip_address=viewer_ip_key(s.ip_address)
        WHERE s.last_seen_at >= ? AND s.media_id IS NOT NULL
          AND s.media_type IN ('live','movie','episode','radio')
    ) """
    contents = [dict(row) for row in db.execute(
        source + """SELECT kind,media_id,title,COUNT(*) AS connections FROM sessions
                    GROUP BY kind,media_id,title ORDER BY connections DESC,title COLLATE NOCASE""", (cutoff,)
    )]
    counts = {key: 0 for key in KINDS}
    for item in contents:
        counts[item["kind"]] += item["connections"]
    where, params = " WHERE 1=1", [cutoff]
    if kind in KINDS:
        where += " AND kind=?"
        params.append(kind)
    if content:
        where += " AND kind || ':' || media_id = ?"
        params.append(content)
    if server:
        where += " AND server_key=?"
        params.append(server)
    if country:
        where += " AND country_code=?"
        params.append(country)
    if query:
        where += " AND (instr(lower(title),lower(?))>0 OR instr(lower(username),lower(?))>0 OR instr(lower(coalesce(ip_address,'')),lower(?))>0)"
        params.extend([query, query, query])
    total = db.execute(source + "SELECT COUNT(*) FROM sessions" + where, params).fetchone()[0]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, pages))
    rows = db.execute(source + "SELECT * FROM sessions" + where +
                      " ORDER BY last_seen_at DESC,connection_id LIMIT ? OFFSET ?",
                      params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
    return {"contents": contents, "counts": counts, "kinds": KINDS,
            "connections": [dict(row) for row in rows], "total": total,
            "all_connections": sum(counts.values()), "page": page, "pages": pages}


@bp.get("")
@login_required
def index():
    return render_template("viewer_monitor.html")


@bp.get("/status")
@login_required
def status():
    kind = request.args.get("kind", "")
    content = request.args.get("content", "")[:80]
    page = request.args.get("page", 1, type=int) or 1
    query = request.args.get("q", "").strip()[:100]
    server = request.args.get("server", "")[:20]
    country = request.args.get("country", "")[:7]
    response = jsonify(_snapshot(kind if kind in KINDS else "", content, page, query, server, country))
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
               WHERE id=? AND media_type IN ('live','movie','episode','radio')""", (connection_id,)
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

def _analytics_period():
    period = request.args.get("period", "24h")
    if period not in {"24h", "7d"}:
        period = "24h"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    duration = timedelta(days=7) if period == "7d" else timedelta(hours=24)
    return period, now, now - duration


def _kind_label(media_type, media_id):
    kind = {"movie": "movie", "episode": "series", "radio": "radio"}.get(media_type)
    if media_type == "live":
        kind = "tv" if media_id >= TV_ID_BASE else "vod"
    return KINDS.get(kind, "Diğer")


def _analytics_items(db, since, until, limit=None):
    sql = """SELECT media_type,media_id,title,COUNT(*) AS starts
             FROM viewer_activity WHERE started_at >= ? AND started_at <= ?
             GROUP BY media_type,media_id,title ORDER BY starts DESC,title COLLATE NOCASE"""
    args = [since.isoformat(), until.isoformat()]
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    return [{"title": row["title"], "kind": _kind_label(row["media_type"], row["media_id"]),
             "starts": row["starts"]} for row in db.execute(sql, args)]


@bp.get("/analytics")
@login_required
def analytics():
    db = get_db()
    period, now, since = _analytics_period()
    count = 7 if period == "7d" else 24
    step = timedelta(days=1) if period == "7d" else timedelta(hours=1)
    buckets = []
    for i in range(count):
        start = since + step * i
        end = start + step
        sessions = db.execute(
            """SELECT COUNT(*) FROM viewer_activity
               WHERE started_at < ? AND last_seen_at >= ?""",
            (end.isoformat(), start.isoformat()),
        ).fetchone()[0]
        buckets.append({"hour": start.isoformat(), "sessions": sessions})
    groups = db.execute(
        """SELECT media_type,media_id,COUNT(*) AS starts FROM viewer_activity
           WHERE started_at >= ? AND started_at <= ? GROUP BY media_type,media_id""",
        (since.isoformat(), now.isoformat()),
    ).fetchall()
    counts = {label: 0 for label in KINDS.values()}
    for row in groups:
        label = _kind_label(row["media_type"], row["media_id"])
        counts[label] = counts.get(label, 0) + row["starts"]
    peak = db.execute(
        """SELECT substr(started_at,1,13) AS hour,COUNT(*) AS starts FROM viewer_activity
           WHERE started_at >= ? AND started_at <= ?
           GROUP BY substr(started_at,1,13) ORDER BY starts DESC,hour LIMIT 1""",
        (since.isoformat(), now.isoformat()),
    ).fetchone()
    first_seen = db.execute("SELECT MIN(started_at) FROM viewer_activity").fetchone()[0]
    response = jsonify(hours=buckets, top=_analytics_items(db, since, now, 10),
                       first_seen=first_seen, period=period, counts=counts,
                       peak={"hour": peak["hour"] + ":00:00+00:00", "starts": peak["starts"]} if peak else None)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _csv_safe(value):
    text = str(value)
    unsafe = ("=", "+", "-", "@", chr(9), chr(13))
    return "'" + text if text.startswith(unsafe) or text.lstrip().startswith(unsafe) else text


@bp.get("/analytics.csv")
@login_required
def analytics_csv():
    period, now, since = _analytics_period()
    items = _analytics_items(get_db(), since, now)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Tür", "İçerik", "Başlatılan oturum"])
    for item in items:
        writer.writerow([_csv_safe(item["kind"]), _csv_safe(item["title"]), item["starts"]])
    response = Response(chr(0xfeff) + output.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = f'attachment; filename="izleyici-analizi-{period}.csv"'
    response.headers["Cache-Control"] = "private, no-store"
    return response

@bp.get("/distribution")
@login_required
def live_distribution():
    response = jsonify(distribution())
    response.headers["Cache-Control"] = "private, no-store"
    return response
